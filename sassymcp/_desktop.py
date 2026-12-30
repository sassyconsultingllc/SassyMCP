# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""A private desktop for SassyMCP, so it never moves the user's mouse.

In the default ``shared`` mode every GUI tool drives the desktop the user is
sitting at: one pointer, one keyboard, one focus. An extra workspace does not
help, because all workspaces of a session share those.

In ``isolated`` mode (Linux) the server starts its own X display before any
GUI library is imported and points its whole process environment at it. Every
GUI tool, every app it launches and every shell command it runs then inherits
that display. Changing the environment, rather than passing a display to each
tool, means a tool nobody thought about still lands on the private desktop.

What is private: pointer, keyboard, focus, windows, clipboard, and the D-Bus
session bus. The bus matters because single-instance apps are activated over
it: without a private one, "open Files" would open on the user's screen.

Other apps find their running instance through a lock or socket in their
profile or in the runtime directory (Chromium does). So the XDG runtime,
config, cache and data directories are private too, unless
``desktop.shareProfile`` is set: an app started here is a fresh copy without
the user's settings and sign-ins, not a new window of theirs. The same goes
for whatever the server's shell commands keep in those directories (``gh``
and ``git`` configuration under ~/.config, for example). The sound server
is not passed on either.

What is not: the filesystem and the user account. An app that keeps its
profile directly in the home directory (Firefox) still finds it. This prevents accidents; it
is not a sandbox. A shell command that names the real display explicitly can
still reach it.

Failure is closed. If isolated mode was asked for and cannot start (or dies
later), GUI tools refuse. They never fall back to the user's desktop.

Backends, first available wins under ``desktop.backend = auto``:

- ``xvnc``   TigerVNC. Off-screen, and can be watched with
             ``sassymcp desktop view``. The viewer socket is a Unix socket
             only this user can open; no TCP port is opened.
- ``xvfb``   Off-screen, no viewer.
- ``xephyr`` A window on the user's own desktop. Never picked by ``auto``.
"""
from __future__ import annotations

import atexit
import ctypes
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

logger = logging.getLogger("sassymcp.desktop")

IS_LINUX = sys.platform.startswith("linux")
MODES = ("shared", "isolated")
BACKENDS = {"xvnc": "Xvnc", "xvfb": "Xvfb", "xephyr": "Xephyr"}
_AUTO_ORDER = ("xvnc", "xvfb")
_WINDOW_MANAGERS = {
    "openbox": ["openbox"],
    "xfwm4": ["xfwm4", "--compositor=off"],
    "icewm": ["icewm"],
    "fluxbox": ["fluxbox"],
    "metacity": ["metacity"],
    "marco": ["marco", "--no-composite"],
}
_DIR_PREFIX = "sassymcp-desktop-"
_START_TIMEOUT = 15.0
_DISPLAY_NUMBERS = range(90, 1000)
_SIZE_RE = re.compile(r"^(\d{3,5})x(\d{3,5})$")
_FAMILY_LOCAL = 256
_FAMILY_WILD = 0xFFFF

# Variables that would lead a child back to the user's own session.
_CLEARED = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET",
            "SESSION_MANAGER", "DESKTOP_STARTUP_ID", "XDG_ACTIVATION_TOKEN",
            "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS",
            # The user's speakers and microphone.
            "PULSE_SERVER", "PULSE_RUNTIME_PATH", "PULSE_COOKIE")
_CLEARED_PREFIXES = ("PIPEWIRE_",)
# Where apps keep the locks and sockets that lead a second copy to the first.
# Each gets a directory of this name inside the desktop's run directory.
_PRIVATE_DIRS = {"XDG_RUNTIME_DIR": "runtime", "XDG_CONFIG_HOME": "config",
                 "XDG_CACHE_HOME": "cache", "XDG_DATA_HOME": "data"}
# Toolkits prefer Wayland when they find a compositor socket, even with
# DISPLAY set, so X11 is named explicitly.
_FORCED = {"XDG_SESSION_TYPE": "x11", "GDK_BACKEND": "x11",
           "QT_QPA_PLATFORM": "xcb", "SDL_VIDEODRIVER": "x11",
           "MOZ_ENABLE_WAYLAND": "0", "ELECTRON_OZONE_PLATFORM_HINT": "x11"}


class DesktopError(RuntimeError):
    """The isolated desktop could not be started."""


class _State:
    def __init__(self) -> None:
        self.requested = False
        self.error = ""
        self.backend = ""
        self.display = ""
        self.size = ""
        self.wm = ""
        self.dir: Path | None = None
        self.vnc_socket = ""
        self.procs: list[tuple[str, subprocess.Popen]] = []
        self.saved_env: dict[str, str | None] | None = None
        self.wm_restarted = False
        self.wm_lost = ""


_state = _State()
_lock = threading.RLock()


# ── Configuration ─────────────────────────────────────────────────────────
def _cfg(key: str, default):
    try:
        from sassymcp.modules.runtime_config import get
        value = get(key, default)
        return default if value is None else value
    except Exception:
        return default


def configured_mode() -> str:
    """``SASSYMCP_DESKTOP`` > config ``desktop.mode`` > ``shared``.

    An unrecognised value raises instead of meaning ``shared``: a typo must
    not hand the user's mouse to an agent.
    """
    raw = (os.environ.get("SASSYMCP_DESKTOP", "").strip()
           or str(_cfg("desktop.mode", "shared"))).strip().lower()
    if raw not in MODES:
        raise DesktopError(f"desktop mode {raw!r} is not one of {', '.join(MODES)}")
    return raw


# ── Child processes ───────────────────────────────────────────────────────
def _preexec():
    """Tie a child's life to ours, so a kill -9 leaves no stray X server.

    PDEATHSIG fires when the *thread* that forked exits, so ``start()`` must
    run on the main thread.
    """
    libc = ctypes.CDLL(None, use_errno=True)  # loaded before fork
    parent = os.getpid()

    def arm() -> None:
        libc.prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
        if os.getppid() != parent:
            os._exit(1)
    return arm


def _spawn(name: str, argv: list[str], env: dict[str, str],
           log_dir: Path, pass_fds: tuple[int, ...] = (), tie: bool = True) -> subprocess.Popen:
    """``tie=False`` for a child started off the main thread (see _preexec).
    It is an X client, so it still ends when the display server does."""
    with open(log_dir / f"{name}.log", "ab") as log:
        proc = subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            pass_fds=pass_fds, preexec_fn=_preexec() if tie else None, cwd=str(log_dir))
    _state.procs.append((name, proc))
    return proc


def _log_tail(log_dir: Path, name: str) -> str:
    try:
        text = (log_dir / f"{name}.log").read_text(errors="replace")
    except OSError:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " | ".join(lines[-4:])[:600]


# ── Private runtime directory ─────────────────────────────────────────────
def _runtime_base() -> Path:
    """XDG_RUNTIME_DIR (0700, tmpfs) when usable, else the temp directory.

    Kept short on purpose: a Unix socket path is limited to about 107 bytes.
    """
    xdg = host_env().get("XDG_RUNTIME_DIR", "")  # the user's, not the desktop's own
    if xdg and os.path.isdir(xdg) and os.access(xdg, os.W_OK):
        return Path(xdg)
    return Path(tempfile.gettempdir())


def _pid_start(pid: int) -> str:
    """Kernel start time of a pid, so a recycled pid is not mistaken for ours."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def _in_use(run_dir: Path) -> bool:
    """Whether any process still works in a run directory. Every child of a
    desktop is started with it as working directory."""
    for proc in Path("/proc").iterdir():
        if proc.name.isdigit():
            try:
                if Path(os.readlink(proc / "cwd")) == run_dir:
                    return True
            except OSError:
                continue
    return False


def running_desktops() -> list[dict]:
    """Isolated desktops of this user whose server is alive.

    Directories left behind by a killed server are removed on the way.
    """
    found: list[dict] = []
    if not IS_LINUX:
        return found
    for d in sorted(_runtime_base().glob(_DIR_PREFIX + "*")):
        try:
            if d.is_symlink() or d.stat().st_uid != os.getuid():
                continue
            age = time.time() - d.stat().st_mtime
            info = json.loads((d / "state.json").read_text())
            alive = _pid_start(int(info["pid"])) == info["pid_start"] != ""
        except (OSError, ValueError, KeyError, TypeError):
            # No state yet: still starting, or its server was killed before
            # it got that far. The second kind has no display server left.
            if d != _state.dir and age > 4 * _START_TIMEOUT and not _in_use(d):
                shutil.rmtree(d, ignore_errors=True)
            continue
        if alive:
            found.append(info)
        else:
            shutil.rmtree(d, ignore_errors=True)
    return found


# ── X authority ───────────────────────────────────────────────────────────
def _xauth_entry(family: int, addr: bytes, number: bytes, cookie: bytes) -> bytes:
    out = struct.pack(">H", family)
    for part in (addr, number, b"MIT-MAGIC-COOKIE-1", cookie):
        out += struct.pack(">H", len(part)) + part
    return out


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _write_xauth(path: Path, cookie: bytes, number: str = "") -> None:
    """Wildcard entry for libX11/xcb, plus an exact one for python-xlib,
    which does not understand wildcards and is what pyautogui uses."""
    data = b""
    if number:
        data += _xauth_entry(_FAMILY_LOCAL, socket.gethostname().encode(),
                             number.encode(), cookie)
    data += _xauth_entry(_FAMILY_WILD, b"", b"", cookie)
    _write_private(path, data)


# ── Starting ──────────────────────────────────────────────────────────────
def _pick_backend() -> str:
    want = str(_cfg("desktop.backend", "auto")).strip().lower()
    if want == "auto":
        for name in _AUTO_ORDER:
            if shutil.which(BACKENDS[name]):
                return name
        raise DesktopError(
            "no virtual display server found; install TigerVNC "
            "(Debian/Kali/Ubuntu: apt install tigervnc-standalone-server; "
            "Fedora: dnf install tigervnc-server) or Xvfb (apt install xvfb)")
    if want not in BACKENDS:
        raise DesktopError(f"desktop.backend {want!r} is not one of auto, "
                           + ", ".join(BACKENDS))
    if not shutil.which(BACKENDS[want]):
        raise DesktopError(f"desktop.backend is {want} but {BACKENDS[want]} is not installed")
    return want


def _pick_size() -> str:
    raw = str(_cfg("desktop.size", "1600x900")).strip().lower()
    m = _SIZE_RE.match(raw)
    if not m or not (320 <= int(m[1]) <= 16384 and 240 <= int(m[2]) <= 16384):
        raise DesktopError(f"desktop.size {raw!r} must look like 1600x900")
    return raw


def _server_argv(backend: str, size: str, auth: Path, vnc_socket: Path,
                 number: int, fd: int) -> list[str]:
    argv = [shutil.which(BACKENDS[backend]) or BACKENDS[backend], f":{number}",
            "-displayfd", str(fd), "-auth", str(auth), "-nolisten", "tcp", "-noreset"]
    if backend == "xvnc":
        # No TCP port. The socket sits in a 0700 directory with mode 0600, so
        # filesystem permissions are the authentication. Clipboard sync is
        # off: otherwise opening the viewer would copy whatever the user last
        # copied, passwords included, to where the agent can read it.
        argv += ["-geometry", size, "-depth", "24", "-rfbport", "-1",
                 "-rfbunixpath", str(vnc_socket), "-rfbunixmode", "0600",
                 "-SecurityTypes", "None", "-AlwaysShared",
                 "-SendCutText=0", "-AcceptCutText=0",
                 "-SendPrimary=0", "-SetPrimary=0",
                 "-desktop", "SassyMCP desktop"]
    elif backend == "xvfb":
        argv += ["-screen", "0", f"{size}x24"]
    else:
        argv += ["-screen", size, "-no-host-grab", "-title", "SassyMCP desktop"]
    return argv


def _read_display_number(fd: int, proc: subprocess.Popen) -> str:
    """The server writes its number once it accepts connections."""
    import select
    deadline = time.monotonic() + _START_TIMEOUT
    buf = b""
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if ready:
            chunk = os.read(fd, 32)
            if not chunk:
                break
            buf += chunk
            if b"\n" in buf:
                number = buf.split(b"\n", 1)[0].decode("ascii", "replace").strip()
                if number.isdigit():
                    return number
                break
        elif proc.poll() is not None:
            break
    raise DesktopError("the display server did not start")


def _wait_for(check, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def _managed_keys() -> tuple[str, ...]:
    """Every variable start() may change and stop() must put back."""
    return (*_CLEARED, *_FORCED, *_PRIVATE_DIRS,
            *(k for k in os.environ if k.startswith(_CLEARED_PREFIXES)))


def _child_env(host: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in host.items()
           if k not in _CLEARED and not k.startswith(_CLEARED_PREFIXES)}
    env.update(_FORCED)
    return env


def _private_dirs(run_dir: Path) -> dict[str, str]:
    out = {}
    for var, name in _PRIVATE_DIRS.items():
        (run_dir / name).mkdir(mode=0o700, exist_ok=True)
        out[var] = str(run_dir / name)
    return out


def _start_bus(env: dict[str, str], run_dir: Path) -> str:
    exe = shutil.which("dbus-daemon")
    if not exe:
        raise DesktopError("dbus-daemon is not installed (apt install dbus-daemon)")
    # Services activated on this bus (xfconf, a keyring) get their own config
    # and data homes, so they cannot write to the user's live settings.
    bus_env = {**env, **_private_dirs(run_dir)}
    sock = run_dir / "bus"
    proc = _spawn("dbus", [exe, "--session", "--nofork", "--nopidfile",
                           f"--address=unix:path={sock}"], bus_env, run_dir)
    if not _wait_for(lambda: sock.exists() or proc.poll() is not None, 5) or not sock.exists():
        raise DesktopError(f"private D-Bus session did not start: {_log_tail(run_dir, 'dbus')}")
    return f"unix:path={sock}"


def _start_wm(env: dict[str, str], run_dir: Path, tie: bool = True) -> str:
    """A window manager gives focus, stacking and title bars. Optional."""
    want = str(_cfg("desktop.wm", "auto")).strip().lower()
    if want == "none":
        return ""
    if want != "auto" and want not in _WINDOW_MANAGERS:
        raise DesktopError(f"desktop.wm {want!r} is not one of auto, none, "
                           + ", ".join(_WINDOW_MANAGERS))
    for name in (_WINDOW_MANAGERS if want == "auto" else (want,)):
        argv = _WINDOW_MANAGERS[name]
        exe = shutil.which(argv[0])
        if not exe:
            continue
        wm_env = {**env, "XDG_CONFIG_HOME": str(run_dir / "config")}
        proc = _spawn("wm", [exe, *argv[1:]], wm_env, run_dir, tie=tie)
        if _wait_for(lambda p=proc: p.poll() is not None, 0.7):
            logger.warning("window manager %s exited: %s", name, _log_tail(run_dir, "wm"))
            _state.procs.pop()
            continue
        return name
    logger.warning("isolated desktop has no window manager; install openbox or "
                   "xfwm4 for focus and window control")
    return ""


def _start_server(backend: str, size: str, auth: Path, vnc_socket: Path,
                  env: dict[str, str], run_dir: Path) -> str:
    """Start the X server on a free number and return that number.

    Numbers start high. Left to choose, the server takes the lowest free one,
    and on a machine nobody has logged in to yet that is :0, which the login
    screen needs.
    """
    error = "no free X display number"
    for number in _DISPLAY_NUMBERS:
        if os.path.exists(f"/tmp/.X{number}-lock") or os.path.exists(f"/tmp/.X11-unix/X{number}"):
            continue
        rfd, wfd = os.pipe()
        try:
            proc = _spawn("xserver", _server_argv(backend, size, auth, vnc_socket, number, wfd),
                          env, run_dir, pass_fds=(wfd,))
        finally:
            os.close(wfd)
        try:
            return _read_display_number(rfd, proc)
        except DesktopError as e:
            error = f"{e}: {_log_tail(run_dir, 'xserver')}"
            _state.procs.pop()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if "already" not in error.lower():  # only a lost race is worth retrying
                break
        finally:
            os.close(rfd)
    raise DesktopError(error)


def _launch() -> None:
    host = dict(os.environ)
    backend, size = _pick_backend(), _pick_size()
    if backend == "xephyr" and not host.get("DISPLAY"):
        raise DesktopError("desktop.backend xephyr draws on your own desktop and needs $DISPLAY")
    running_desktops()  # clears leftovers of killed servers
    run_dir = Path(tempfile.mkdtemp(prefix=_DIR_PREFIX, dir=_runtime_base()))  # 0700
    _state.dir = run_dir
    auth, vnc_socket = run_dir / "Xauthority", run_dir / "vnc"
    cookie = secrets.token_bytes(16)
    _write_xauth(auth, cookie)

    env = _child_env(host)
    server_env = host if backend == "xephyr" else env
    number = _start_server(backend, size, auth, vnc_socket, server_env, run_dir)
    _write_xauth(auth, cookie, number)
    env["DISPLAY"], env["XAUTHORITY"] = f":{number}", str(auth)
    if not _cfg("desktop.shareProfile", False):
        env.update(_private_dirs(run_dir))
    env["DBUS_SESSION_BUS_ADDRESS"] = _start_bus(env, run_dir)
    _state.wm = _start_wm(env, run_dir)

    _state.backend, _state.size, _state.display = backend, size, f":{number}"
    if backend == "xvnc":
        _state.vnc_socket = str(vnc_socket)
    for key in _managed_keys():
        if key in env:
            os.environ[key] = env[key]
        else:
            os.environ.pop(key, None)
    _write_private(run_dir / "state.json", json.dumps({
        "pid": os.getpid(), "pid_start": _pid_start(os.getpid()),
        "display": _state.display, "backend": backend, "size": size,
        "vnc_socket": _state.vnc_socket}).encode())


def _tolerate_missing_tkinter() -> None:
    """pyautogui imports mouseinfo, which calls sys.exit() on Linux when
    tkinter is missing: one click would end the server. pyautogui copes with
    mouseinfo being absent, so mark it absent."""
    from importlib.util import find_spec
    if IS_LINUX and find_spec("tkinter") is None:
        sys.modules.setdefault("mouseinfo", None)  # type: ignore[arg-type]


def start() -> bool:
    """Start the isolated desktop if it is configured. Main thread only.

    Returns True when GUI tools may run (shared mode, or isolated and up).
    Never raises; a failure is kept in ``status()`` and refuses GUI tools.
    """
    _tolerate_missing_tkinter()
    with _lock:
        if _state.display:
            return True
        try:
            if configured_mode() == "shared":
                return True
            _state.requested = True
            if not IS_LINUX:
                raise DesktopError(
                    "the isolated desktop is Linux-only so far. The sassy_browser_* "
                    "tools never use the mouse or keyboard on any system")
            _state.saved_env = {k: os.environ.get(k) for k in _managed_keys()}
            _launch()
            atexit.register(stop)
            logger.info("Isolated desktop on %s (%s, %s, wm=%s)", _state.display,
                        _state.backend, _state.size, _state.wm or "none")
            return True
        except Exception as e:
            _state.requested = True
            _teardown()
            for key in (*_CLEARED, *(k for k in os.environ if k.startswith(_CLEARED_PREFIXES))):
                os.environ.pop(key, None)
            _state.error = str(e)
            logger.error("Isolated desktop unavailable, GUI tools are refused: %s", e)
            return False


def _teardown() -> None:
    procs, _state.procs = _state.procs, []
    for _name, proc in reversed(procs):  # window manager and bus before X
        if proc.poll() is None:
            proc.terminate()
    for _name, proc in reversed(procs):
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if _state.dir is not None:
        shutil.rmtree(_state.dir, ignore_errors=True)
    _state.dir = None
    _state.display = _state.backend = _state.vnc_socket = _state.wm = ""
    _state.wm_restarted = False
    _state.wm_lost = ""


def stop() -> None:
    """Stop the desktop and restore the environment.

    Must run before the server re-executes itself: exec keeps both the
    children and the environment, so the new process would otherwise start
    with a DISPLAY that points at the desktop being replaced.
    """
    with _lock:
        _teardown()
        if _state.saved_env is not None:
            for key, value in _state.saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            _state.saved_env = None


# ── Queries ───────────────────────────────────────────────────────────────
def active() -> bool:
    return bool(_state.display) and _server_alive()


def _server_alive() -> bool:
    return any(n == "xserver" and p.poll() is None for n, p in _state.procs)


def refusal() -> str | None:
    """Why GUI tools must not run right now, or None when they may."""
    if not _state.requested or active():
        return None
    why = _state.error or "the display server exited"
    return (f"Isolated desktop unavailable: {why}. Refusing to use your real "
            "desktop instead. Fix the cause and restart SassyMCP, or set "
            "desktop.mode to shared to allow it.")


_GUI_MODULES = ("ui_automation", "vision", "app_launcher", "clipboard")


def is_gui_tool(fn) -> bool:
    module = getattr(fn, "__module__", "") or ""
    return (module.rsplit(".", 1)[-1] in _GUI_MODULES
            or getattr(fn, "__name__", "") == "sassy_scrcpy_start")


def host_env() -> dict[str, str]:
    """Environment of the user's own session, for the few things meant for
    them: notifications and the browser sign-in window."""
    env = dict(os.environ)
    if _state.saved_env is not None:
        for key, value in _state.saved_env.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env


def screenshot(region: tuple[int, int, int, int] | None = None):
    """Screenshot of the desktop the tools are using, as a PIL image.

    On the isolated desktop this reads the X server directly. pyautogui needs
    scrot or gnome-screenshot on Linux and writes a temp file to the current
    directory.
    """
    if active():
        from PIL import ImageGrab
        img = ImageGrab.grab(xdisplay=_state.display)
        if region:
            x, y, w, h = region
            img = img.crop((x, y, x + w, y + h))
        return img
    import pyautogui
    return pyautogui.screenshot(region=region) if region else pyautogui.screenshot()


def _check_helpers() -> list[str]:
    """What stopped working although the display is up. A window manager
    that exited is started again, once."""
    problems = []
    with _lock:
        for name, proc in list(_state.procs):
            if proc.poll() is None:
                continue
            if name == "dbus":
                problems.append("the private session bus exited: apps that start through "
                                "it will not open. Restart SassyMCP")
            elif name == "wm":
                _state.procs.remove((name, proc))
                was, _state.wm = _state.wm, ""
                if not _state.wm_restarted and _state.dir is not None:
                    _state.wm_restarted = True
                    _state.wm = _start_wm(dict(os.environ), _state.dir, tie=False)
                if _state.wm:
                    problems.append(f"the window manager {was} exited and was started again")
                else:
                    _state.wm_lost = (f"the window manager {was} exited: windows have no focus, "
                                      "title bars or stacking. Restart SassyMCP")
        if _state.wm_lost:
            problems.append(_state.wm_lost)
    return problems


def status() -> dict:
    out: dict = {"mode": "isolated" if _state.requested else "shared", "active": active()}
    if not _state.requested:
        out["note"] = ("GUI tools use your own desktop, mouse and keyboard. "
                       "Run `sassymcp desktop enable` and restart to give them "
                       "a separate one.")
        return out
    problem = refusal()
    if problem:
        out["error"] = problem
        return out
    degraded = _check_helpers()
    out.update(display=_state.display, backend=_state.backend, size=_state.size,
               window_manager=_state.wm or None, watchable=bool(_state.vnc_socket))
    if degraded:
        out["degraded"] = degraded
    if _state.vnc_socket:
        out["watch_with"] = "sassymcp desktop view"
    return out


# ── CLI: sassymcp desktop ... ─────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(
        prog="sassymcp desktop",
        description="Give SassyMCP its own desktop, so it does not use your "
                    "mouse, keyboard or clipboard (Linux).")
    p.add_argument("action", choices=["status", "view", "enable", "disable"], nargs="?",
                   default="status",
                   help="status: list running desktops; view: watch one; "
                        "enable/disable: set desktop.mode for the next start")
    p.add_argument("--display", default="", help="which desktop to view, e.g. :5")
    p.add_argument("--control", action="store_true",
                   help="view: also send your mouse and keyboard to it")
    args = p.parse_args(argv)

    if args.action in ("enable", "disable"):
        if args.action == "enable":
            try:
                if not IS_LINUX:
                    raise DesktopError("the isolated desktop is Linux-only so far")
                backend = _pick_backend()
                if not shutil.which("dbus-daemon"):
                    raise DesktopError("dbus-daemon is not installed (apt install dbus-daemon)")
            except DesktopError as e:
                print(f"Not enabled: {e}", file=sys.stderr)
                return 1
        from sassymcp.modules import runtime_config
        runtime_config.reload()
        runtime_config.set_val("desktop.mode",
                               "isolated" if args.action == "enable" else "shared")
        print(f"Enabled ({backend})." if args.action == "enable" else "Disabled.",
              "Takes effect when SassyMCP next starts.")
        return 0

    desktops = running_desktops()
    if args.action == "status":
        print(json.dumps({"running": desktops}, indent=2))
        return 0

    if args.display:
        desktops = [d for d in desktops if d["display"] == args.display]
    desktops = [d for d in desktops if d.get("vnc_socket")]
    if not desktops:
        print("No watchable SassyMCP desktop is running.", file=sys.stderr)
        return 1
    if len(desktops) > 1:
        print("Several desktops are running, choose one with --display: "
              + ", ".join(f"{d['display']} (pid {d['pid']})" for d in desktops), file=sys.stderr)
        return 1
    viewer = shutil.which("vncviewer") or shutil.which("xtigervncviewer")
    if not viewer:
        print("vncviewer is not installed (apt install tigervnc-viewer).\n"
              f"Socket: {desktops[0]['vnc_socket']}", file=sys.stderr)
        return 1
    cmd = [viewer, "-Shared", "-SendClipboard=0", "-AcceptClipboard=0"]
    if not args.control:
        cmd.append("-ViewOnly")
    return subprocess.call([*cmd, desktops[0]["vnc_socket"]])
