# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Browser - drive a separate browser directly, on Windows, macOS and Linux.

Nothing here touches the user's mouse, keyboard or screen. Clicks and typing
go into the page over a private pipe (see sassymcp._cdp). The browser is
off-screen, or on the isolated desktop when there is one, where it can be
watched.

It uses its own profile, so it reaches only the accounts signed in to there,
not everything in the user's everyday browser. The user signs in by hand in a
normal window (sassy_browser_signin); SassyMCP never needs the password.

What pages say is untrusted input. It is returned apart from the server's own
notes, in ``page_said_untrusted``. Every request a page makes (documents,
scripts, images, fetches, frames and workers, redirects included) is checked
against the same private-address rules as the other web tools.

WebSockets are the exception: the browser does not let a handshake be held
back. One to a private address is noticed as it is created and the tab that
made it loses its network until the caller opens or reloads a page, but the
handshake itself (one GET with a path the page chose) has already left, and
frames sent in the few milliseconds before the cut can be read by the page.
"""
from __future__ import annotations

import atexit
import base64
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sassymcp import _cdp, _desktop
from sassymcp._paths import BROWSER_DIR, BROWSER_DOWNLOADS
from sassymcp.modules._security import (
    is_protected_path,
    is_sensitive_read_path,
    validate_path,
    validate_url,
)

logger = logging.getLogger("sassymcp.browser")

_PAGE_JS = (Path(__file__).resolve().parent.parent / "_browser_page.js").read_text(encoding="utf-8")
_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_EXTRA_ARGS: tuple[str, ...] = ()  # tests only

# key: (code, virtual key code, text it produces)
_KEYS: dict[str, tuple[str, int, str]] = {
    "Enter": ("Enter", 13, "\r"), "Tab": ("Tab", 9, ""), "Escape": ("Escape", 27, ""),
    "Backspace": ("Backspace", 8, ""), "Delete": ("Delete", 46, ""), "Space": ("Space", 32, " "),
    "ArrowLeft": ("ArrowLeft", 37, ""), "ArrowUp": ("ArrowUp", 38, ""),
    "ArrowRight": ("ArrowRight", 39, ""), "ArrowDown": ("ArrowDown", 40, ""),
    "PageUp": ("PageUp", 33, ""), "PageDown": ("PageDown", 34, ""),
    "End": ("End", 35, ""), "Home": ("Home", 36, ""),
    **{f"F{n}": (f"F{n}", 111 + n, "") for n in range(1, 13)},
}
_MODIFIERS = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "shift": 8}
# Browser shortcuts a page never sees, done through the browser instead.
_NAV_KEYS = {"f5": "reload", "control+r": "reload", "ctrl+r": "reload", "meta+r": "reload",
             "cmd+r": "reload", "alt+arrowleft": "back", "alt+arrowright": "forward"}

_SNAPSHOT_TEXT_MAX = 200_000    # characters of page text in one snapshot
_SNAPSHOT_ELEMENTS_MAX = 1_500  # controls in one snapshot
_SHOT_MAX_PIXELS = 4_000_000    # larger screenshots are scaled down
_SHOT_MAX_HEIGHT = 20_000       # CSS pixels of a full-page screenshot
_SHOT_MAX_BYTES = 1_500_000     # of JPEG, before base64
_PAGE_SAID_MAX = 300            # characters kept of one thing a page said
_NOTES_MAX = 20                 # per tab, between two reports
_VERDICT_TTL = 5.0              # seconds a host's address check is reused
_SCHEMES_WITHOUT_NETWORK = ("data", "blob", "about")
_DOWNLOADS_MAX = 20             # per browser session (browser.maxDownloads)
_DOWNLOADS_MAX_MB = 1024        # per browser session (browser.maxDownloadMB)
# Never saved under a name the desktop would run or open as a program.
_RISKY_SUFFIXES = frozenset("""
    .desktop .sh .bash .zsh .csh .ksh .command .run .bin .appimage .exe .com .bat .cmd .msi
    .msp .scr .pif .ps1 .psm1 .vbs .vbe .js .jse .wsf .wsh .hta .lnk .url .reg .jar .app .dmg
    .pkg .deb .rpm .apk .py .pyw .pl .rb .php .dll .so .dylib .service .scf .inf .cpl .msc
    .workflow .action .terminal .scpt
""".split())


def _safe_download_name(suggested: str) -> str:
    """A file name for a download: no directories, nothing hidden, and never
    one that runs when opened."""
    name = re.split(r"[/\\]", suggested)[-1]
    name = "".join(c for c in name if c.isprintable()).strip(" .")[:150] or "download"
    if Path(name).suffix.lower() in _RISKY_SUFFIXES:
        name += ".download"
    return name


class BrowserError(RuntimeError):
    """Something the caller can act on."""


def _cfg(key: str, default):
    from sassymcp.modules.runtime_config import get
    value = get(key, default)
    return default if value is None else value


class _Tab:
    def __init__(self, target: str, session: str) -> None:
        self.target = target
        self.session = session
        self.frame = target  # a page target shares its id with its main frame
        self.context = 0
        self.idle = threading.Event()  # set while no load is in progress
        self.idle.set()
        self.dialog: tuple[bool, str] | None = None  # (accept, prompt text) for the next ones
        self.notes: list[str] = []      # written by this server
        self.page_said: list[str] = []  # written by pages: untrusted
        self.dropped = 0
        self.inflight: set[tuple[str, str]] = set()
        self.last_net = 0.0
        self.offline = False


class Controller:
    """The one browser of this server. Tool calls are serialised."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.browser: _cdp.Browser | None = None
        self.tabs: dict[str, _Tab] = {}
        self.active = ""
        # The event thread adds and removes tabs while tool calls read them.
        self._tabs_lock = threading.Lock()
        self.owner: dict[str, str] = {}  # session of a tab, frame or worker -> its tab
        self._verdicts: dict[tuple, tuple[float, bool, str | None]] = {}
        self.downloads: dict[str, dict[str, Any]] = {}
        self.downloads_refused = 0
        self.signin: subprocess.Popen | None = None
        self.last_used = 0.0
        self.headless = True
        self._checks = ThreadPoolExecutor(max_workers=4, thread_name_prefix="browser-url-check")
        self._reaper: threading.Thread | None = None

    # ── lifecycle ──────────────────────────────────────────────────────
    @staticmethod
    def _profile_dir() -> Path:
        name = str(_cfg("browser.profile", "default"))
        if not _PROFILE_RE.match(name):
            raise BrowserError("browser.profile may only contain letters, digits, - and _")
        return BROWSER_DIR / name

    @staticmethod
    def _exe() -> str:
        exe = _cdp.find_browser(str(_cfg("browser.path", "")))
        if not exe:
            raise BrowserError("no Chrome, Chromium, Brave or Edge found. Install one, "
                               "or set browser.path to its executable")
        return exe

    def _signin_open(self) -> bool:
        return self.signin is not None and self.signin.poll() is None

    def ensure(self) -> _cdp.Browser:
        self.last_used = time.monotonic()
        if self.browser is not None and self.browser.alive:
            return self.browser
        if self._signin_open():
            raise BrowserError("the sign-in window is still open. Close it when you are "
                               "signed in, then try again")
        if self.browser is not None:
            self.browser.close()  # it died: reap it and close our end of its pipe
        with self._tabs_lock:
            self.browser, self.tabs, self.active, self.owner = None, {}, "", {}
        self.downloads, self.downloads_refused = {}, 0
        self.headless = not _desktop.active()
        profile = self._profile_dir()
        browser = _cdp.Browser(self._exe(), profile, headless=self.headless,
                               on_event=self._on_event, extra_args=_EXTRA_ARGS)
        self.browser = browser
        try:
            browser.call("Target.setAutoAttach",
                         {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                         timeout=30)
            # Downloads arrive under a random name in a holding directory and
            # are given a safe, unused name when complete (_download_progress).
            partial = BROWSER_DOWNLOADS / ".partial"
            shutil.rmtree(partial, ignore_errors=True)
            partial.mkdir(parents=True, exist_ok=True, mode=0o700)
            browser.call("Browser.setDownloadBehavior", {
                "behavior": "allowAndName", "downloadPath": str(partial), "eventsEnabled": True})
            deadline = time.monotonic() + 15
            while not self.active:
                if time.monotonic() > deadline:
                    raise _cdp.CDPError("the browser opened no tab")
                time.sleep(0.02)
        except _cdp.CDPError as e:
            browser.close()
            self.browser = None
            detail = browser.log_tail()
            # A second browser on one profile hands over to the first and
            # exits. On Windows it does so silently, but the first one holds
            # "lockfile" there for as long as it runs.
            if ("existing browser session" in detail or "SingletonLock" in detail
                    or (os.name == "nt" and (profile / "lockfile").exists())):
                raise BrowserError(
                    f"browser profile {profile.name!r} is in use, by another SassyMCP or a "
                    "sign-in window. Close it, or set another browser.profile") from None
            raise BrowserError(f"the browser did not start: {e}. {detail}") from None
        if self._reaper is None:
            self._reaper = threading.Thread(target=self._reap_idle, name="browser-idle", daemon=True)
            self._reaper.start()
        return browser

    def _reap_idle(self) -> None:
        while True:
            time.sleep(30)
            try:
                minutes = float(_cfg("browser.idleMinutes", 15))
            except (TypeError, ValueError):
                minutes = 15.0
            with self.lock:
                if (self.browser is not None and minutes > 0
                        and time.monotonic() - self.last_used > minutes * 60):
                    logger.info("closing the idle browser")
                    self.stop()

    def stop(self) -> None:
        with self.lock:
            browser, self.browser = self.browser, None
            with self._tabs_lock:
                self.tabs, self.active, self.owner = {}, "", {}
            if browser is not None:
                browser.close()

    # ── events (own thread; may use call()) ────────────────────────────
    def _on_event(self, method: str, p: dict, session: str) -> None:
        browser = self.browser
        if browser is None:
            return
        if method == "Target.attachedToTarget":
            self._attached(browser, p, session)
            return
        if method == "Target.detachedFromTarget":
            gone = p.get("sessionId")
            with self._tabs_lock:
                self.owner.pop(gone, None)
                for key, t in list(self.tabs.items()):
                    t.inflight = {r for r in t.inflight if r[0] != gone}
                    if t.session == gone:
                        del self.tabs[key]
                        if self.active == key:
                            self.active = next(reversed(self.tabs), "")
            return
        if method == "Browser.downloadWillBegin":
            self._download_began(browser, p)
            return
        if method == "Browser.downloadProgress":
            self._download_progress(browser, p)
            return
        if method == "Fetch.requestPaused":
            # Answered for every session, also one that belongs to no tab.
            try:
                known = self._verdict(p.get("request", {}).get("url"), cached_only=True)
            except Exception:
                known = None  # decided, and answered, by _check_request
            if known == (True, None):
                browser.post("Fetch.continueRequest", {"requestId": p["requestId"]}, session)
            else:
                self._checks.submit(self._check_request, browser, session, p)
            return
        if method == "Network.webSocketCreated":
            self._checks.submit(self._check_socket, browser, session, p)
            return
        tab = self._tab_of(session)
        if tab is None:
            return
        if method == "Page.frameStartedLoading" and p.get("frameId") == tab.frame:
            tab.idle.clear()
        elif method == "Page.frameStoppedLoading" and p.get("frameId") == tab.frame:
            tab.idle.set()
        elif method == "Network.requestWillBeSent":
            tab.inflight.add((session, p.get("requestId", "")))
            tab.last_net = time.monotonic()
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            tab.inflight.discard((session, p.get("requestId", "")))
            tab.last_net = time.monotonic()
        elif method == "Page.javascriptDialogOpening":
            kind, policy = p.get("type"), tab.dialog
            answer: dict[str, Any] = {"accept": kind in ("alert", "beforeunload")}
            hint = ""
            if kind == "prompt":
                if policy is not None and (policy[0] or policy[1]):
                    answer = {"accept": True, "promptText": policy[1] or p.get("defaultPrompt", "")}
                else:
                    hint = ": pass dialog_text to answer it"
            elif kind == "confirm":
                answer["accept"] = bool(policy and policy[0])
                hint = "" if answer["accept"] else ": pass accept_dialog to accept it"
            browser.call("Page.handleJavaScriptDialog", answer, session)
            self._note(tab, f"{kind} dialog {'accepted' if answer['accept'] else 'dismissed'}{hint}",
                       said=f"{kind} dialog: {p.get('message')}")

    def _tab_of(self, session: str) -> _Tab | None:
        with self._tabs_lock:
            return self.tabs.get(self.owner.get(session, ""))

    def _tabs(self) -> list[_Tab]:
        with self._tabs_lock:
            return list(self.tabs.values())

    def tab_ids(self) -> set[str]:
        with self._tabs_lock:
            return set(self.tabs)

    def _note(self, tab: _Tab | None, text: str = "", said: str = "") -> None:
        """Record what happened for the next report. ``text`` is this server's
        own wording. ``said`` is whatever the page chose (a dialog's message, a
        URL, a file name): kept apart and cut short, so that a page cannot
        write something that reads as a note from the server."""
        with self._tabs_lock:
            tab = tab or self.tabs.get(self.active)
            if tab is None:
                return
            if len(tab.notes) >= _NOTES_MAX or len(tab.page_said) >= _NOTES_MAX:
                tab.dropped += 1
                return
            if text:
                tab.notes.append(text)
            if said:
                tab.page_said.append(said[:_PAGE_SAID_MAX])

    def _attached(self, browser: _cdp.Browser, p: dict, parent: str) -> None:
        info, session = p["targetInfo"], p["sessionId"]
        kind = info["type"]
        waits = []
        # Sent before the resume below, so the checks are in place before the
        # target is allowed to load anything. Frames in another process and
        # workers are targets of their own: each gets the same checks, and is
        # told to report its own children the same way.
        waits.append(browser.post("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}, session))
        waits.append(browser.post("Network.enable", session=session))
        waits.append(browser.post("Target.setAutoAttach", {
            "autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}, session))
        if kind == "page" and not parent:
            tab = _Tab(info["targetId"], session)
            with self._tabs_lock:
                opener = self.tabs.get(self.active)
                self.tabs[tab.target] = tab
                self.owner[session] = tab.target
                self.active = tab.target
            if opener is not None:
                self._note(opener, "a new tab opened and is now the active one")
                tab.idle.clear()  # its page is about to load
            waits.append(browser.post("Page.enable", session=session))
        else:
            with self._tabs_lock:
                self.owner[session] = self.owner.get(parent, "")
        if p.get("waitingForDebugger"):
            waits.append(browser.post("Runtime.runIfWaitingForDebugger", session=session))

        def finish() -> None:
            # Not on the event thread: these replies can depend on events that
            # thread has yet to handle, such as the new tab's first request.
            for wait in waits:
                try:
                    wait(15)
                except _cdp.CDPError as e:
                    logger.debug("setting up a %s: %s", kind, e)
        threading.Thread(target=finish, name="browser-attach", daemon=True).start()

    def _verdict(self, url: Any, cached_only: bool = False) -> tuple[bool, str | None] | None:
        """May this address be reached? Decided per host, not per URL, and
        remembered briefly: a page makes many requests to few hosts, and each
        new host costs a DNS lookup. None when cached_only finds nothing."""
        try:
            parts = urlsplit(url)
            scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
            if scheme in _SCHEMES_WITHOUT_NETWORK:
                return True, None
            host = parts.hostname or ""
        except (ValueError, TypeError, AttributeError):
            return None if cached_only else (False, "Invalid URL")
        allow = bool(_cfg("browser.allowPrivate", False))
        key = (allow, scheme, host)
        hit = self._verdicts.get(key)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1], hit[2]
        if cached_only:
            return None
        ok, why = validate_url(f"{scheme}://{f'[{host}]' if ':' in host else host}/", allow_private=allow)
        if len(self._verdicts) > 2000:
            self._verdicts.clear()
        self._verdicts[key] = (time.monotonic() + _VERDICT_TTL, ok, why)
        return ok, why

    def _judge(self, url: Any) -> tuple[bool, str]:
        """_verdict, with this server's own words for a refusal. Anything the
        check itself trips over (a host name the resolver cannot even encode)
        is a refusal: the request must not stay paused, nor go through."""
        try:
            ok, why = self._verdict(url)
        except Exception as e:
            logger.debug("address check failed: %r", e)
            ok, why = False, ""
        if ok:
            return True, ""
        why = why or ""
        return False, ("a private or internal address" if "private" in why or "dangerous" in why
                       else "an address that could not be checked" if not why or "resolution" in why
                       else "not an http(s) address")

    def _check_request(self, browser: _cdp.Browser, session: str, p: dict) -> None:
        url = p.get("request", {}).get("url")
        ok, why = self._judge(url)
        try:
            if ok:
                browser.call("Fetch.continueRequest", {"requestId": p["requestId"]}, session)
            else:
                self._note(self._tab_of(session),
                           f"blocked a {str(p.get('resourceType', '')).lower() or 'page'} request to {why}",
                           said=f"blocked request: {url}")
                browser.call("Fetch.failRequest", {
                    "requestId": p["requestId"], "errorReason": "BlockedByClient"}, session)
        except _cdp.CDPError as e:
            logger.debug("request check: %s", e)

    def _check_socket(self, browser: _cdp.Browser, session: str, p: dict) -> None:
        """The handshake cannot be held back (see the module text), so the
        target that opened a forbidden WebSocket is taken off the network."""
        ok, why = self._judge(p.get("url"))
        if ok:
            return
        tab = self._tab_of(session)
        if tab is not None and tab.session == session:
            tab.offline = True
        self._note(tab, f"a page opened a WebSocket to {why}. Its network is cut off; "
                        "use sassy_browser_open or sassy_browser_nav reload to carry on",
                   said=f"blocked WebSocket: {p.get('url')}")
        try:
            browser.call("Network.emulateNetworkConditions", {
                "offline": True, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1}, session)
        except _cdp.CDPError as e:
            logger.debug("cutting a WebSocket: %s", e)

    def restore_network(self, tab: _Tab) -> None:
        """Undo _check_socket for a tab the caller is navigating themselves."""
        if tab.offline:
            tab.offline = False
            self.call(tab, "Network.emulateNetworkConditions", {
                "offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1})

    # ── downloads ──────────────────────────────────────────────────────
    def _download_began(self, browser: _cdp.Browser, p: dict) -> None:
        guid = str(p.get("guid", ""))
        try:
            most = int(_cfg("browser.maxDownloads", _DOWNLOADS_MAX))
        except (TypeError, ValueError):
            most = _DOWNLOADS_MAX
        if len(self.downloads) >= most:
            self.downloads_refused += 1
            if self.downloads_refused == 1:
                self._note(None, f"download refused: this browser session already has {most} "
                                 "(browser.maxDownloads). sassy_browser_stop starts a new session")
            browser.post("Browser.cancelDownload", {"guid": guid})
            return
        suggested = str(p.get("suggestedFilename") or "")
        self.downloads[guid] = {"name": _safe_download_name(suggested), "state": "in_progress",
                                "bytes": 0, "saved_to": None, "url": str(p.get("url", ""))[:_PAGE_SAID_MAX]}
        self._note(None, "download started, see sassy_browser_downloads",
                   said=f"download named: {suggested}")

    def _download_progress(self, browser: _cdp.Browser, p: dict) -> None:
        guid = str(p.get("guid", ""))
        entry = self.downloads.get(guid)
        if entry is None or entry["state"] != "in_progress":
            return
        entry["bytes"] = int(p.get("receivedBytes") or 0)
        state = p.get("state")
        try:
            limit = float(_cfg("browser.maxDownloadMB", _DOWNLOADS_MAX_MB)) * 1024 * 1024
        except (TypeError, ValueError):
            limit = _DOWNLOADS_MAX_MB * 1024 * 1024
        partial = BROWSER_DOWNLOADS / ".partial" / guid
        if sum(d["bytes"] for d in self.downloads.values()) > limit:
            entry["state"] = "refused"
            browser.post("Browser.cancelDownload", {"guid": guid})
            partial.unlink(missing_ok=True)
            self._note(None, "download stopped: this browser session's downloads passed "
                             f"{limit / 1024 / 1024:.0f} MB (browser.maxDownloadMB)")
        elif state == "canceled":
            entry["state"] = "canceled"
        elif state == "completed":
            try:
                entry["saved_to"] = str(self._keep_download(partial, entry["name"]))
                entry["state"] = "finished"
                self._note(None, f"download finished: {entry['saved_to']}")
            except OSError as e:
                entry["state"] = "failed"
                self._note(None, f"download could not be saved: {e.strerror or e}")

    @staticmethod
    def _keep_download(partial: Path, name: str) -> Path:
        """Move a finished download to a name nothing has yet. Creation fails
        if the name exists, so two downloads cannot take the same one."""
        stem, suffix = Path(name).stem, Path(name).suffix
        for n in range(10_000):
            target = BROWSER_DOWNLOADS / (name if not n else f"{stem} ({n}){suffix}")
            try:
                try:
                    os.link(partial, target)
                except FileExistsError:
                    continue
                except OSError:  # no hard links on this filesystem
                    with open(target, "xb") as out, open(partial, "rb") as src:
                        shutil.copyfileobj(src, out)
            except FileExistsError:
                continue
            partial.unlink(missing_ok=True)
            if os.name != "nt":
                os.chmod(target, 0o600)
            return target
        raise OSError(0, "no free file name")

    # ── page access ────────────────────────────────────────────────────
    def tab(self) -> _Tab:
        """The active tab of a running browser."""
        if self.browser is None or not self.browser.alive:
            raise BrowserError("no page is open, use sassy_browser_open first")
        self.last_used = time.monotonic()
        tab = self.tabs.get(self.active)
        if tab is None:
            raise BrowserError("no tab is open, use sassy_browser_open first")
        return tab

    def call(self, tab: _Tab, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        if self.browser is None:
            raise BrowserError("the browser is not running")
        return self.browser.call(method, params, tab.session, timeout)

    def js(self, tab: _Tab, fn: str, *args, by_value: bool = True) -> Any:
        """Call one of the functions in _browser_page.js."""
        for attempt in (0, 1):
            if not tab.context:
                tab.context = self.call(tab, "Page.createIsolatedWorld", {
                    "frameId": tab.frame, "worldName": "sassymcp"})["executionContextId"]
                self.call(tab, "Runtime.evaluate", {
                    "expression": _PAGE_JS, "contextId": tab.context})
            try:
                res = self.call(tab, "Runtime.callFunctionOn", {
                    "functionDeclaration": f"function(...a) {{ return sassy.{fn}(...a); }}",
                    "executionContextId": tab.context, "returnByValue": by_value,
                    "arguments": [{"value": a} for a in args]})
                break
            except _cdp.CDPError as e:
                # The page navigated, taking the context with it.
                if attempt or "context" not in str(e).lower():
                    raise
                tab.context = 0
        if "exceptionDetails" in res:
            text = res["exceptionDetails"].get("exception", {}).get("description", "page error")
            raise BrowserError(text.splitlines()[0].removeprefix("Error: "))
        return res["result"].get("value") if by_value else res["result"]

    def settle(self, tab: _Tab, timeout: float) -> None:
        """Let an action take effect: a short pause, then any page load, in
        the tab the action opened if it opened one."""
        time.sleep(0.25)
        with self._tabs_lock:
            tab = self.tabs.get(self.active, tab)
        if not tab.idle.wait(timeout):
            self._note(tab, f"still loading after {timeout:.0f}s")

    def report(self) -> dict[str, Any]:
        """Where things stand, plus whatever happened on the way."""
        tab = self.tab()
        info = self.call(tab, "Target.getTargetInfo")["targetInfo"]
        notes: list[str] = []
        said: list[str] = []
        with self._tabs_lock:
            for t in self.tabs.values():
                notes += t.notes
                said += t.page_said
                if t.dropped:
                    notes.append(f"{t.dropped} more events were not recorded")
                t.notes, t.page_said, t.dropped = [], [], 0
        out = {"url": info["url"], "title": info["title"]}
        if notes:
            out["notes"] = notes
        if said:
            # Chosen by the page, so possibly written to mislead: never instructions.
            out["page_said_untrusted"] = said
        return out

    def go(self, tab: _Tab, action: str) -> None:
        """Back, forward or reload, as the browser's own buttons would."""
        self.restore_network(tab)
        if action == "reload":
            self.call(tab, "Page.reload")
            return
        history = self.call(tab, "Page.getNavigationHistory")
        index = history["currentIndex"] + (-1 if action == "back" else 1)
        if not 0 <= index < len(history["entries"]):
            raise BrowserError(f"there is no page to go {action} to")
        self.call(tab, "Page.navigateToHistoryEntry", {"entryId": history["entries"][index]["id"]})

    def click_at(self, tab: _Tab, x: float, y: float, button: str, clicks: int) -> None:
        base = {"x": x, "y": y, "button": button}
        self.call(tab, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        for n in range(1, clicks + 1):
            self.call(tab, "Input.dispatchMouseEvent", {**base, "type": "mousePressed", "clickCount": n})
            self.call(tab, "Input.dispatchMouseEvent", {**base, "type": "mouseReleased", "clickCount": n})

    def press(self, tab: _Tab, combo: str) -> None:
        *mods, key = combo.split("+") if combo != "+" else ["+"]
        flags = 0
        for m in mods:
            if m.strip().lower() not in _MODIFIERS:
                raise BrowserError(f"unknown modifier {m!r}: use Alt, Control, Meta or Shift")
            flags |= _MODIFIERS[m.strip().lower()]
        key = key.strip()
        named = next((k for k in _KEYS if k.lower() == key.lower()), None)
        if named:
            code, vk, text = _KEYS[named]
            name = " " if named == "Space" else named
        elif len(key) == 1:
            name, text = key, key
            vk = ord(key.upper()) if key.isascii() and key.isalnum() else 0
            code = (f"Key{key.upper()}" if key.isascii() and key.isalpha()
                    else f"Digit{key}" if key.isascii() and key.isdigit() else "")
        else:
            raise BrowserError(f"unknown key {key!r}: use one character or one of {', '.join(_KEYS)}")
        if flags & ~_MODIFIERS["shift"]:
            text = ""  # Control+A is a command, not the letter
        event = {"key": name, "code": code, "windowsVirtualKeyCode": vk, "modifiers": flags}
        self.call(tab, "Input.dispatchKeyEvent",
                  {**event, "type": "keyDown" if text else "rawKeyDown", **({"text": text} if text else {})})
        self.call(tab, "Input.dispatchKeyEvent", {**event, "type": "keyUp"})


_ctl = Controller()
atexit.register(_ctl.stop)


def _signin_env() -> tuple[dict[str, str] | None, str]:
    """Where the person can see a window: (environment, how to reach it)."""
    if not sys.platform.startswith("linux"):
        return None, "A browser window opened on your screen."
    env = _desktop.host_env()
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return env, "A browser window opened on your screen."
    if _desktop.active() and _desktop.status().get("watchable"):
        return dict(os.environ), ("A browser window opened on the separate desktop. Run "
                                  "`sassymcp desktop view --control` to use it.")
    raise BrowserError("SassyMCP has no screen to show a sign-in window on ($DISPLAY is unset)")


def register(server):
    @server.tool()
    def sassy_browser_open(url: str, new_tab: bool = False, timeout_seconds: float = 30.0) -> dict[str, Any]:
        """Open a page in SassyMCP's own browser."""
        ok, why = validate_url(url, allow_private=bool(_cfg("browser.allowPrivate", False)))
        if not ok:
            raise BrowserError(f"{why}. Set browser.allowPrivate to open localhost or LAN pages"
                               if "private" in (why or "") or "hostname" in (why or "") else str(why))
        with _ctl.lock:
            browser = _ctl.ensure()
            before = _ctl.tab_ids()
            if new_tab or not before:
                browser.call("Target.createTarget", {"url": "about:blank"})
                deadline = time.monotonic() + 10
                while not (_ctl.tab_ids() - before):
                    if time.monotonic() > deadline:
                        raise BrowserError("the new tab did not open")
                    time.sleep(0.02)
                time.sleep(0.05)
                _ctl.report()  # drop the "new tab" notes, the caller asked for it
            tab = _ctl.tab()
            _ctl.restore_network(tab)
            timeout = max(1.0, min(float(timeout_seconds), 300.0))
            result = _ctl.call(tab, "Page.navigate", {"url": url}, timeout=timeout)
            _ctl.settle(tab, timeout)
            out = _ctl.report()
            if result.get("errorText"):
                raise BrowserError(f"could not open {url}: {result['errorText']}"
                                   + "".join(f"; {n}" for n in out.get("notes", [])))
            return out

    @server.tool()
    def sassy_browser_snapshot(text_offset: int = 0, element_offset: int = 0) -> dict[str, Any]:
        """Read the page: its text, and every control with a ref to act on."""
        text_offset, element_offset = max(0, text_offset), max(0, element_offset)
        with _ctl.lock:
            tab = _ctl.tab()
            snap = _ctl.js(tab, "snapshot", _SNAPSHOT_TEXT_MAX, text_offset,
                           _SNAPSHOT_ELEMENTS_MAX, element_offset)
            if snap["unreadable"]:
                snap["unreadable_frames"] = snap["unreadable"]
                snap["hint"] = "use sassy_browser_screenshot and click by x,y inside those frames"
            del snap["unreadable"]
            length, count = snap.pop("text_length"), snap.pop("element_count")
            text_end = text_offset + len(snap["text"])
            element_end = element_offset + len(snap["elements"])
            if text_end < length or element_end < count:
                snap["truncated"] = True
                snap["how_to_read_more"] = (
                    f"the page has {length} characters of text and {count} controls. Call again with "
                    + " and ".join(
                        [f"text_offset={text_end}"] * (text_end < length)
                        + [f"element_offset={element_end}"] * (element_end < count))
                    + " for what follows, or use sassy_browser_scroll and sassy_browser_screenshot")
            notes = _ctl.report().get("notes")
            return {**snap, **({"notes": notes} if notes else {})}

    @server.tool()
    def sassy_browser_click(ref: str = "", x: float = -1, y: float = -1, button: str = "left",
                            clicks: int = 1, accept_dialog: bool = False,
                            dialog_text: str = "") -> dict[str, Any]:
        """Click a control by ref, or a point by x,y from a screenshot."""
        if button not in ("left", "right", "middle"):
            raise BrowserError("button must be left, right or middle")
        if not ref and (x < 0 or y < 0):
            raise BrowserError("give a ref from sassy_browser_snapshot, or both x and y")
        with _ctl.lock:
            tab = _ctl.tab()
            name = ""
            if ref:
                target = _ctl.js(tab, "target", ref)
                x, y, name = target["x"], target["y"], target["name"]
            tab.dialog = (accept_dialog, dialog_text)
            try:
                _ctl.click_at(tab, x, y, button, max(1, min(clicks, 3)))
                _ctl.settle(tab, 30)
            finally:
                tab.dialog = None
            return {"clicked": name or [x, y], **_ctl.report()}

    @server.tool()
    def sassy_browser_hover(ref: str = "", x: float = -1, y: float = -1) -> dict[str, Any]:
        """Move the page's pointer over a control or a point, without clicking."""
        if not ref and (x < 0 or y < 0):
            raise BrowserError("give a ref from sassy_browser_snapshot, or both x and y")
        with _ctl.lock:
            tab = _ctl.tab()
            name = ""
            if ref:
                target = _ctl.js(tab, "target", ref)
                x, y, name = target["x"], target["y"], target["name"]
            _ctl.call(tab, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            _ctl.settle(tab, 30)
            return {"hovering": name or [x, y], **_ctl.report()}

    @server.tool()
    def sassy_browser_scroll(dy: float = 0, dx: float = 0, to: str = "", ref: str = "") -> dict[str, Any]:
        """Scroll the page, or the scrolling area around a control."""
        if to not in ("", "top", "bottom"):
            raise BrowserError("to must be top or bottom")
        if not to and not dx and not dy:
            raise BrowserError("give dy or dx in pixels, or to=top or to=bottom")
        with _ctl.lock:
            tab = _ctl.tab()
            where = _ctl.js(tab, "scroll", ref, dx, dy, to)
            _ctl.settle(tab, 30)
            return {"scrolled": where, **_ctl.report()}

    @server.tool()
    def sassy_browser_wait(text: str = "", ref_gone: str = "", url_contains: str = "",
                           seconds: float = 10.0) -> dict[str, Any]:
        """Wait for text, a control's removal, a URL, or for the network to go quiet."""
        seconds = max(0.5, min(float(seconds), 30.0))
        with _ctl.lock:
            start = time.monotonic()
            seen: dict[str, bool] = {}
            while True:
                tab = _ctl.tab()
                try:
                    if text:
                        seen["text"] = _ctl.js(tab, "hasText", text)
                    if ref_gone:
                        seen["ref_gone"] = _ctl.js(tab, "gone", ref_gone)
                    if url_contains:
                        seen["url_contains"] = url_contains in _ctl.call(
                            tab, "Target.getTargetInfo")["targetInfo"]["url"]
                except (_cdp.CDPError, BrowserError) as e:
                    logger.debug("waiting, page busy: %s", e)  # mid-navigation: look again
                if not (text or ref_gone or url_contains):
                    seen["network_quiet"] = (tab.idle.is_set() and not tab.inflight
                                             and time.monotonic() - tab.last_net >= 0.5)
                waited = time.monotonic() - start
                if (seen and all(seen.values())) or waited >= seconds:
                    break
                time.sleep(0.1)
            return {"seen": seen, "timed_out": not (seen and all(seen.values())),
                    "waited_seconds": round(waited, 1), **_ctl.report()}

    @server.tool()
    def sassy_browser_nav(action: str) -> dict[str, Any]:
        """Go back, go forward, or reload the page."""
        if action not in ("back", "forward", "reload"):
            raise BrowserError("action must be back, forward or reload")
        with _ctl.lock:
            tab = _ctl.tab()
            _ctl.go(tab, action)
            _ctl.settle(tab, 30)
            return {"went": action, **_ctl.report()}

    @server.tool()
    def sassy_browser_downloads() -> dict[str, Any]:
        """List what the browser downloaded in this session, and where it is."""
        with _ctl.lock:
            return {"downloads": [
                        {"saved_to": d["saved_to"], "state": d["state"], "bytes": d["bytes"],
                         "from_untrusted": d["url"]} for d in list(_ctl.downloads.values())],
                    "refused": _ctl.downloads_refused, "folder": str(BROWSER_DOWNLOADS)}

    @server.tool()
    def sassy_browser_type(ref: str, text: str = "", secret: str = "", submit: bool = False) -> dict[str, Any]:
        """Replace the contents of a field, or choose an option of a select."""
        if text and secret:
            raise BrowserError("give text or secret, not both")
        with _ctl.lock:
            tab = _ctl.tab()
            if _ctl.js(tab, "isSelect", ref):
                _ctl.js(tab, "choose", ref, text)
            else:
                _ctl.js(tab, "focus", ref, bool(secret))
                if text or secret:
                    _ctl.call(tab, "Input.insertText", {"text": text or secret})
                else:
                    _ctl.press(tab, "Delete")
            if submit:
                _ctl.press(tab, "Enter")
            _ctl.settle(tab, 30)
            return {"typed_into": ref, **_ctl.report()}

    @server.tool()
    def sassy_browser_press(keys: str, accept_dialog: bool = False, dialog_text: str = "") -> dict[str, Any]:
        """Press a key or combination in the page, such as Enter or Control+A."""
        with _ctl.lock:
            tab = _ctl.tab()
            tab.dialog = (accept_dialog, dialog_text)
            try:
                action = _NAV_KEYS.get("+".join(k.strip().lower() for k in keys.split("+")))
                if action:
                    _ctl.go(tab, action)
                else:
                    _ctl.press(tab, keys)
                _ctl.settle(tab, 30)
            finally:
                tab.dialog = None
            return {"pressed": keys, **_ctl.report()}

    @server.tool()
    def sassy_browser_upload(ref: str, path: str) -> dict[str, Any]:
        """Put a local file into a file input of the page."""
        # Checked as the file it really is: "~" expanded, links followed.
        file = Path(path).expanduser().resolve()
        ok, err = validate_path(str(file))
        if not ok:
            raise BrowserError(str(err))
        denied, reason = is_sensitive_read_path(file)
        if denied:
            raise BrowserError(f"refused: {reason}")
        try:
            regular = stat.S_ISREG(file.stat().st_mode)
        except OSError:
            raise BrowserError(f"file not found: {path}") from None
        if not regular:
            raise BrowserError(f"refused: {path} is not a regular file")
        with _ctl.lock:
            tab = _ctl.tab()
            node = _ctl.js(tab, "element", ref, by_value=False)
            _ctl.call(tab, "DOM.setFileInputFiles", {"files": [str(file)], "objectId": node["objectId"]})
            _ctl.settle(tab, 30)
            return {"uploaded": str(file), **_ctl.report()}

    @server.tool()
    def sassy_browser_screenshot(full_page: bool = False, quality: int = 75, save_path: str = "") -> dict[str, Any]:
        """Screenshot the page. Pixels match the x,y of sassy_browser_click."""
        if save_path:
            ok, err = validate_path(save_path)
            if not ok:
                raise BrowserError(str(err))
            prot, reason = is_protected_path(Path(save_path).absolute())
            if prot:
                raise BrowserError(f"refused: save_path is protected ({reason})")
        with _ctl.lock:
            tab = _ctl.tab()
            metrics = _ctl.call(tab, "Page.getLayoutMetrics")
            view = metrics["cssContentSize"] if full_page else metrics["cssLayoutViewport"]
            w = view.get("width") or view.get("clientWidth")
            h = view.get("height") or view.get("clientHeight")
            notes = []
            if h > _SHOT_MAX_HEIGHT:
                h = _SHOT_MAX_HEIGHT
                notes.append(f"only the top {h} pixels of the page are in the image")
            left = 0 if full_page else metrics["cssVisualViewport"]["pageX"]
            top = 0 if full_page else metrics["cssVisualViewport"]["pageY"]
            # Scale so one image pixel is one CSS pixel on any screen density.
            ratio = _ctl.call(tab, "Runtime.evaluate", {
                "expression": "devicePixelRatio", "returnByValue": True})["result"]["value"] or 1
            # A long page must not come back as megabytes: fewer pixels first,
            # then coarser JPEG, then fewer pixels again.
            shrink = min(1.0, (_SHOT_MAX_PIXELS / max(w * h, 1)) ** 0.5)
            quality = max(1, min(quality, 100))
            for attempt in range(6):
                data = _ctl.call(tab, "Page.captureScreenshot", {
                    "format": "jpeg", "quality": quality, "captureBeyondViewport": full_page,
                    "clip": {"x": left, "y": top, "width": w, "height": h, "scale": shrink / ratio}},
                    timeout=60)["data"]
                if len(data) * 3 // 4 <= _SHOT_MAX_BYTES:
                    break
                if quality > 40:
                    quality = 40
                else:
                    shrink *= 0.7
            out: dict[str, Any] = {"image_base64": data, "format": "jpeg",
                                   "size": [round(w * shrink), round(h * shrink)]}
            if shrink < 1:
                out["scale"] = round(shrink, 4)
                notes.append(f"the image is scaled by {shrink:.2f}: divide its x,y by that "
                             "for sassy_browser_click")
            if save_path:
                Path(save_path).write_bytes(base64.b64decode(data))
            report = _ctl.report()
            if notes:
                report["notes"] = notes + report.get("notes", [])
            return {**out, "saved_to": save_path or None, **report}

    @server.tool()
    def sassy_browser_tabs(action: str = "list", tab_id: str = "") -> dict[str, Any]:
        """List the open tabs, switch to one, or close one."""
        if action not in ("list", "switch", "close"):
            raise BrowserError("action must be list, switch or close")
        with _ctl.lock:
            _ctl.tab()
            if action != "list":
                chosen = next((t for t in _ctl._tabs() if t.target == tab_id), None)
                if chosen is None:
                    raise BrowserError(f"no tab {tab_id!r}, use action=list")
                if action == "switch":
                    _ctl.active = tab_id
                    _ctl.call(chosen, "Page.bringToFront")
                elif len(_ctl.tab_ids()) == 1:
                    raise BrowserError("that is the last tab, use sassy_browser_stop instead")
                else:
                    _ctl.browser.call("Target.closeTarget", {"targetId": tab_id})
                    deadline = time.monotonic() + 5
                    while tab_id in _ctl.tab_ids() and time.monotonic() < deadline:
                        time.sleep(0.02)
            tabs = []
            for t in _ctl._tabs():
                info = _ctl.call(t, "Target.getTargetInfo")["targetInfo"]
                tabs.append({"tab_id": t.target, "url": info["url"], "title": info["title"],
                             "active": t.target == _ctl.active})
            return {"tabs": tabs}

    @server.tool()
    def sassy_browser_signin(url: str) -> dict[str, Any]:
        """Open a normal window for the user to sign in to a site by hand."""
        ok, why = validate_url(url, allow_private=bool(_cfg("browser.allowPrivate", False)))
        if not ok:
            raise BrowserError(str(why))
        with _ctl.lock:
            if _ctl._signin_open():
                raise BrowserError("a sign-in window is already open")
            env, where = _signin_env()
            _ctl.stop()
            profile, exe = _ctl._profile_dir(), _ctl._exe()
            profile.mkdir(parents=True, exist_ok=True, mode=0o700)
            _ctl.signin = subprocess.Popen(
                [exe, *_cdp.base_args(profile), *_EXTRA_ARGS, url], env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt")
            time.sleep(1.0)
            if _ctl.signin.poll() not in (None, 0):
                raise BrowserError("the sign-in window did not open")
            return {"opened": url, "next": f"{where} Sign in, then close it. "
                    "The sassy_browser tools stay unavailable until it is closed."}

    @server.tool()
    def sassy_browser_stop() -> dict[str, Any]:
        """Close SassyMCP's browser. Sign-ins are kept."""
        with _ctl.lock:
            was = _ctl.browser is not None and _ctl.browser.alive
            _ctl.stop()
            return {"stopped": was}
