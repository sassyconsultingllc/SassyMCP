# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Start a Chromium-family browser and drive it over a private pipe.

``--remote-debugging-port`` opens a localhost port through which any local
process can take over the browser and every account signed in to it. The pipe
transport used here has no address: only this process holds the two ends.
It also means the browser closes when this process dies, however it dies.

Standard library only, so it works in the frozen binaries, which do not ship
Playwright. Messages are NUL-terminated JSON.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger("sassymcp.cdp")

IS_WINDOWS = os.name == "nt"


class CDPError(RuntimeError):
    """The browser refused a command, timed out, or went away."""


def find_browser(configured: str = "") -> str | None:
    if configured:
        return configured if os.path.isfile(configured) else shutil.which(configured)
    if IS_WINDOWS:
        roots = [os.environ.get(v, "") for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        tails = [r"Google\Chrome\Application\chrome.exe",
                 r"Chromium\Application\chrome.exe",
                 r"BraveSoftware\Brave-Browser\Application\brave.exe",
                 r"Microsoft\Edge\Application\msedge.exe"]
        for tail in tails:
            for root in roots:
                if root and os.path.isfile(os.path.join(root, tail)):
                    return os.path.join(root, tail)
        return None
    if sys.platform == "darwin":
        for app in ("Google Chrome", "Chromium", "Brave Browser", "Microsoft Edge"):
            path = f"/Applications/{app}.app/Contents/MacOS/{app}"
            if os.path.isfile(path):
                return path
        return None
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser",
                 "brave-browser", "microsoft-edge-stable", "microsoft-edge"):
        path = shutil.which(name)
        if path:
            return path
    return None


def base_args(profile_dir: Path) -> list[str]:
    """Flags shared by the automated browser and the sign-in window. Both
    must agree on the password store, or one cannot read the other's cookies."""
    args = [f"--user-data-dir={profile_dir}", "--no-first-run", "--no-default-browser-check"]
    if sys.platform.startswith("linux"):
        # A keyring would prompt, and the isolated desktop has none. The
        # profile is protected by its directory permissions instead.
        args.append("--password-store=basic")
    return args


def _popen_with_pipes(argv: list[str], log, env: dict[str, str] | None):
    """Start the browser with its command pipe. Returns (proc, read_fd, write_fd)."""
    cmd_r, cmd_w = os.pipe()  # we write commands, the browser reads
    evt_r, evt_w = os.pipe()  # the browser writes events, we read
    try:
        if IS_WINDOWS:
            import msvcrt
            handles = [msvcrt.get_osfhandle(cmd_r), msvcrt.get_osfhandle(evt_w)]
            for h in handles:
                os.set_handle_inheritable(h, True)
            si = subprocess.STARTUPINFO()
            si.lpAttributeList = {"handle_list": list(handles)}
            proc = subprocess.Popen(
                [*argv, f"--remote-debugging-io-pipes={handles[0]},{handles[1]}"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
                startupinfo=si, close_fds=True)
        else:
            import fcntl
            # The browser expects fds 3 and 4. Move ours above that range
            # first so neither dup2 can overwrite the other's source. The
            # four pipe ends stay open until Popen returns, so 3 and 4 are
            # taken and its own error pipe cannot land there.
            hi_r = fcntl.fcntl(cmd_r, fcntl.F_DUPFD_CLOEXEC, 10)
            hi_w = fcntl.fcntl(evt_w, fcntl.F_DUPFD_CLOEXEC, 10)

            def wire() -> None:
                os.dup2(hi_r, 3)
                os.dup2(hi_w, 4)
            try:
                proc = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
                    pass_fds=(3, 4), preexec_fn=wire, start_new_session=True)
            finally:
                os.close(hi_r)
                os.close(hi_w)
    except BaseException:
        os.close(cmd_w)
        os.close(evt_r)
        raise
    finally:
        os.close(cmd_r)
        os.close(evt_w)
    return proc, evt_r, cmd_w


class Browser:
    """One browser process. ``call`` is thread-safe and blocking.

    Events go to ``on_event`` on a separate thread, so a handler may itself
    use ``call``.
    """

    def __init__(self, exe: str, profile_dir: Path, *, headless: bool,
                 env: dict[str, str] | None = None,
                 on_event: Callable[[str, dict, str], None] | None = None,
                 window_size: str = "1400,900", extra_args: tuple[str, ...] = ()) -> None:
        profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not IS_WINDOWS:
            os.chmod(profile_dir, 0o700)
        argv = [exe, *base_args(profile_dir), "--remote-debugging-pipe",
                f"--window-size={window_size}", "--disable-session-crashed-bubble",
                *(["--headless=new"] if headless else []), *extra_args, "about:blank"]
        self.log_path = profile_dir / "sassymcp-browser.log"
        with open(self.log_path, "wb") as log:
            self.proc, self._rfd, self._wfd = _popen_with_pipes(argv, log, env)
        self._ids = itertools.count(1)
        self._pending: dict[int, queue.SimpleQueue] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = threading.Event()
        self._events: queue.SimpleQueue = queue.SimpleQueue()
        self._on_event = on_event
        threading.Thread(target=self._read_loop, name="cdp-read", daemon=True).start()
        threading.Thread(target=self._event_loop, name="cdp-events", daemon=True).start()

    @property
    def alive(self) -> bool:
        return not self._closed.is_set() and self.proc.poll() is None

    def _read_loop(self) -> None:
        buf = bytearray()
        try:
            while True:
                chunk = os.read(self._rfd, 1 << 16)
                if not chunk:
                    break
                scan_from = len(buf)
                buf += chunk
                while (end := buf.find(b"\0", scan_from)) >= 0:
                    raw = bytes(buf[:end])
                    del buf[:end + 1]
                    scan_from = 0
                    self._dispatch(json.loads(raw))
        except (OSError, ValueError) as e:
            logger.debug("browser pipe closed: %s", e)
        finally:
            self._closed.set()
            os.close(self._rfd)
            with self._lock:
                waiting, self._pending = list(self._pending.values()), {}
            for q in waiting:
                q.put({"error": {"message": "the browser closed"}})
            self._events.put(None)

    def _dispatch(self, msg: dict) -> None:
        if "id" in msg:
            with self._lock:
                q = self._pending.pop(msg["id"], None)
            if q is not None:
                q.put(msg)
        else:
            self._events.put(msg)

    def _event_loop(self) -> None:
        while (msg := self._events.get()) is not None:
            if self._on_event is None:
                continue
            try:
                self._on_event(msg.get("method", ""), msg.get("params", {}), msg.get("sessionId", ""))
            except Exception as e:
                logger.debug("browser event %s: %s", msg.get("method"), e)

    def post(self, method: str, params: dict | None = None,
             session: str = "") -> Callable[[float], dict]:
        """Send a command now; call the result with a timeout to get its reply.

        Commands of one session run in the order sent. A tab that is paused at
        birth answers only once resumed, so its setup and the resume have to be
        sent before waiting for any of them.
        """
        if self._closed.is_set():
            raise CDPError("the browser is not running")
        msg_id = next(self._ids)
        reply: queue.SimpleQueue = queue.SimpleQueue()
        with self._lock:
            self._pending[msg_id] = reply
        msg: dict = {"id": msg_id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            with self._write_lock:
                view = memoryview(json.dumps(msg).encode() + b"\0")
                while view:
                    view = view[os.write(self._wfd, view):]
        except OSError as e:
            with self._lock:
                self._pending.pop(msg_id, None)
            raise CDPError(f"the browser closed: {e}") from None

        def wait(timeout: float = 30.0) -> dict:
            try:
                result = reply.get(timeout=timeout)
            except queue.Empty:
                raise CDPError(f"{method} got no answer within {timeout:.0f}s") from None
            finally:
                with self._lock:
                    self._pending.pop(msg_id, None)
            if "error" in result:
                raise CDPError(f"{method}: {result['error'].get('message', 'failed')}")
            return result.get("result", {})
        return wait

    def call(self, method: str, params: dict | None = None, session: str = "",
             timeout: float = 30.0) -> dict:
        return self.post(method, params, session)(timeout)

    def close(self) -> None:
        if not self._closed.is_set():
            try:
                self.call("Browser.close", timeout=5)  # flushes cookies to disk
            except CDPError:
                pass
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        with self._write_lock:
            if self._wfd >= 0:
                os.close(self._wfd)
                self._wfd = -1

    def log_tail(self) -> str:
        try:
            lines = self.log_path.read_text(errors="replace").splitlines()
        except OSError:
            return ""
        return " | ".join(ln.strip() for ln in lines[-4:] if ln.strip())[:600]
