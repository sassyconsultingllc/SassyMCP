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

What pages say is untrusted input. Page navigations are checked against the
same private-address rules as the other web tools, redirects included.
"""
from __future__ import annotations

import atexit
import base64
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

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
        self.accept_dialogs = False
        self.notes: list[str] = []


class Controller:
    """The one browser of this server. Tool calls are serialised."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.browser: _cdp.Browser | None = None
        self.tabs: dict[str, _Tab] = {}
        self.active = ""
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
        self.browser, self.tabs, self.active = None, {}, ""
        self.headless = not _desktop.active()
        profile = self._profile_dir()
        browser = _cdp.Browser(self._exe(), profile, headless=self.headless,
                               on_event=self._on_event, extra_args=_EXTRA_ARGS)
        self.browser = browser
        try:
            browser.call("Target.setAutoAttach",
                         {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                         timeout=30)
            BROWSER_DOWNLOADS.mkdir(parents=True, exist_ok=True, mode=0o700)
            browser.call("Browser.setDownloadBehavior", {
                "behavior": "allow", "downloadPath": str(BROWSER_DOWNLOADS), "eventsEnabled": True})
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
            self.tabs, self.active = {}, ""
            if browser is not None:
                browser.close()

    # ── events (own thread; may use call()) ────────────────────────────
    def _on_event(self, method: str, p: dict, session: str) -> None:
        browser = self.browser
        if browser is None:
            return
        if method == "Target.attachedToTarget":
            self._attached(browser, p)
            return
        if method == "Target.detachedFromTarget":
            for key, t in list(self.tabs.items()):
                if t.session == p.get("sessionId"):
                    del self.tabs[key]
                    if self.active == key:
                        self.active = next(reversed(self.tabs), "")
            return
        if method == "Browser.downloadWillBegin":
            self._note_active(f"download started: {p.get('suggestedFilename')}")
            return
        if method == "Browser.downloadProgress" and p.get("state") == "completed":
            self._note_active(f"download finished: {p.get('filePath') or BROWSER_DOWNLOADS}")
            return
        tab = next((t for t in list(self.tabs.values()) if t.session == session), None)
        if tab is None:
            return
        if method == "Page.frameStartedLoading" and p.get("frameId") == tab.frame:
            tab.idle.clear()
        elif method == "Page.frameStoppedLoading" and p.get("frameId") == tab.frame:
            tab.idle.set()
        elif method == "Fetch.requestPaused":
            self._checks.submit(self._check_navigation, browser, tab, p)
        elif method == "Page.javascriptDialogOpening":
            kind = p.get("type")
            accept = tab.accept_dialogs or kind in ("alert", "beforeunload")
            browser.call("Page.handleJavaScriptDialog", {"accept": accept}, session)
            tab.notes.append(f"{kind} dialog {'accepted' if accept else 'dismissed'}: {p.get('message')}")

    def _note_active(self, text: str) -> None:
        tab = self.tabs.get(self.active)
        if tab:
            tab.notes.append(text)

    def _attached(self, browser: _cdp.Browser, p: dict) -> None:
        info, session = p["targetInfo"], p["sessionId"]
        waits = []
        if info["type"] == "page":
            tab = _Tab(info["targetId"], session)
            opener = self.tabs.get(self.active)
            self.tabs[tab.target] = tab
            self.active = tab.target
            if opener is not None:
                opener.notes.append("a new tab opened and is now the active one")
                tab.idle.clear()  # its page is about to load
            # Sent before the resume below, so the checks are in place before
            # the page is allowed to load anything.
            waits.append(browser.post("Fetch.enable", {"patterns": [
                {"urlPattern": "*", "resourceType": "Document"}]}, session))
            waits.append(browser.post("Page.enable", session=session))
        if p.get("waitingForDebugger"):
            waits.append(browser.post("Runtime.runIfWaitingForDebugger", session=session))

        def finish() -> None:
            # Not on the event thread: these replies can depend on events that
            # thread has yet to handle, such as the new tab's first request.
            for wait in waits:
                try:
                    wait(15)
                except _cdp.CDPError as e:
                    logger.debug("setting up a tab: %s", e)
        threading.Thread(target=finish, name="browser-attach", daemon=True).start()

    def _check_navigation(self, browser: _cdp.Browser, tab: _Tab, p: dict) -> None:
        url = p["request"]["url"]
        ok, why = validate_url(url, allow_private=bool(_cfg("browser.allowPrivate", False)))
        try:
            if ok:
                browser.call("Fetch.continueRequest", {"requestId": p["requestId"]}, tab.session)
            else:
                tab.notes.append(f"blocked {url[:200]}: {why}")
                browser.call("Fetch.failRequest", {
                    "requestId": p["requestId"], "errorReason": "BlockedByClient"}, tab.session)
        except _cdp.CDPError as e:
            logger.debug("navigation check: %s", e)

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
        tab = self.tabs.get(self.active, tab)
        if not tab.idle.wait(timeout):
            tab.notes.append(f"still loading after {timeout:.0f}s")

    def report(self) -> dict[str, Any]:
        """Where things stand, plus whatever happened on the way."""
        tab = self.tab()
        info = self.call(tab, "Target.getTargetInfo")["targetInfo"]
        notes = [n for t in self.tabs.values() for n in t.notes]
        for t in self.tabs.values():
            t.notes.clear()
        out = {"url": info["url"], "title": info["title"]}
        if notes:
            out["notes"] = notes
        return out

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
            if new_tab or not _ctl.tabs:
                before = set(_ctl.tabs)
                browser.call("Target.createTarget", {"url": "about:blank"})
                deadline = time.monotonic() + 10
                while not (set(_ctl.tabs) - before):
                    if time.monotonic() > deadline:
                        raise BrowserError("the new tab did not open")
                    time.sleep(0.02)
                time.sleep(0.05)
                _ctl.report()  # drop the "new tab" notes, the caller asked for it
            tab = _ctl.tab()
            timeout = max(1.0, min(float(timeout_seconds), 300.0))
            result = _ctl.call(tab, "Page.navigate", {"url": url}, timeout=timeout)
            _ctl.settle(tab, timeout)
            out = _ctl.report()
            if result.get("errorText"):
                raise BrowserError(f"could not open {url}: {result['errorText']}"
                                   + "".join(f"; {n}" for n in out.get("notes", [])))
            return out

    @server.tool()
    def sassy_browser_snapshot() -> dict[str, Any]:
        """Read the page: its text, and every control with a ref to act on."""
        with _ctl.lock:
            tab = _ctl.tab()
            snap = _ctl.js(tab, "snapshot")
            if snap["unreadable"]:
                snap["unreadable_frames"] = snap["unreadable"]
                snap["hint"] = "use sassy_browser_screenshot and click by x,y inside those frames"
            del snap["unreadable"]
            notes = _ctl.report().get("notes")
            return {**snap, **({"notes": notes} if notes else {})}

    @server.tool()
    def sassy_browser_click(ref: str = "", x: float = -1, y: float = -1, button: str = "left",
                            clicks: int = 1, accept_dialog: bool = False) -> dict[str, Any]:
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
            tab.accept_dialogs = accept_dialog
            try:
                _ctl.click_at(tab, x, y, button, max(1, min(clicks, 3)))
                _ctl.settle(tab, 30)
            finally:
                tab.accept_dialogs = False
            return {"clicked": name or [x, y], **_ctl.report()}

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
    def sassy_browser_press(keys: str) -> dict[str, Any]:
        """Press a key or combination in the page, such as Enter or Control+A."""
        with _ctl.lock:
            tab = _ctl.tab()
            _ctl.press(tab, keys)
            _ctl.settle(tab, 30)
            return {"pressed": keys, **_ctl.report()}

    @server.tool()
    def sassy_browser_upload(ref: str, path: str) -> dict[str, Any]:
        """Put a local file into a file input of the page."""
        ok, err = validate_path(path)
        if not ok:
            raise BrowserError(str(err))
        denied, reason = is_sensitive_read_path(path)
        if denied:
            raise BrowserError(f"refused: {reason}")
        file = Path(path).expanduser().resolve()
        if not file.is_file():
            raise BrowserError(f"file not found: {path}")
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
            left = 0 if full_page else metrics["cssVisualViewport"]["pageX"]
            top = 0 if full_page else metrics["cssVisualViewport"]["pageY"]
            # Scale so one image pixel is one CSS pixel on any screen density.
            ratio = _ctl.call(tab, "Runtime.evaluate", {
                "expression": "devicePixelRatio", "returnByValue": True})["result"]["value"] or 1
            data = _ctl.call(tab, "Page.captureScreenshot", {
                "format": "jpeg", "quality": max(1, min(quality, 100)),
                "captureBeyondViewport": full_page,
                "clip": {"x": left, "y": top, "width": w, "height": h, "scale": 1 / ratio}},
                timeout=60)["data"]
            if save_path:
                Path(save_path).write_bytes(base64.b64decode(data))
            return {"image_base64": data, "format": "jpeg", "size": [round(w), round(h)],
                    "saved_to": save_path or None, **_ctl.report()}

    @server.tool()
    def sassy_browser_tabs(action: str = "list", tab_id: str = "") -> dict[str, Any]:
        """List the open tabs, switch to one, or close one."""
        if action not in ("list", "switch", "close"):
            raise BrowserError("action must be list, switch or close")
        with _ctl.lock:
            _ctl.tab()
            if action != "list":
                if tab_id not in _ctl.tabs:
                    raise BrowserError(f"no tab {tab_id!r}, use action=list")
                if action == "switch":
                    _ctl.active = tab_id
                    _ctl.call(_ctl.tabs[tab_id], "Page.bringToFront")
                elif len(_ctl.tabs) == 1:
                    raise BrowserError("that is the last tab, use sassy_browser_stop instead")
                else:
                    _ctl.browser.call("Target.closeTarget", {"targetId": tab_id})
                    deadline = time.monotonic() + 5
                    while tab_id in _ctl.tabs and time.monotonic() < deadline:
                        time.sleep(0.02)
            tabs = []
            for key, t in list(_ctl.tabs.items()):
                info = _ctl.call(t, "Target.getTargetInfo")["targetInfo"]
                tabs.append({"tab_id": key, "url": info["url"], "title": info["title"],
                             "active": key == _ctl.active})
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
