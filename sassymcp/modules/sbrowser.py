# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Sassy Browser - drive the browser the user has open, through its own MCP socket.

Unlike sassy_browser_*, which starts a separate browser with its own profile,
these tools act in the user's running Sassy Browser: its tabs, its sign-ins,
and on its screen. The link is the browser's native socket on this computer
(see sassymcp._sbwire); the browser must be running with "Let MCP clients
connect" on.

Only the commands the browser allows without its privileged switch are used:
no script execution, no local files, no cookies, vault, history or extension
changes. That switch resets every time the browser restarts, so a tool that
needed it would fail unpredictably.

What pages say is untrusted input. It is returned in ``page_said_untrusted``,
apart from what this server and the browser report themselves.

The address passed to sassy_sbrowser_open is checked against the same
private-address rules as the other web tools. What the page then loads or
redirects to is up to the browser and its own protections: unlike
sassy_browser_*, there is no way to check those requests from here.
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from sassymcp import _sbwire
from sassymcp.modules._security import is_protected_path, validate_path, validate_url
from sassymcp.modules.browser import (
    _PAGE_SAID_MAX,
    _SHOT_MAX_BYTES,
    _SHOT_MAX_HEIGHT,
    _SHOT_MAX_PIXELS,
    _SNAPSHOT_ELEMENTS_MAX,
    _SNAPSHOT_TEXT_MAX,
)

logger = logging.getLogger("sassymcp.sbrowser")

# Every command here goes to the tab in front (``tab=None``). A command that
# names a tab makes the browser bring that tab to the front of the user's
# window, so only sassy_sbrowser_tabs action=activate does that, when asked.

_CLIENT_NAME = "SassyMCP"
_DEFAULT_PORT = 9998       # where the browser listens unless that is taken
_TOKEN_MAX = 512           # characters; the browser writes 64
_TREE_DEPTH = 60           # levels of the page tree asked for by default
_TREE_DEPTH_MAX = 100      # _sbwire reads at most 128 levels
_FIND_MAX = 100            # matches of one sassy_sbrowser_find
_FIND_TEXTS = 10           # matches whose text is fetched too
_ALERTS_MAX = 50           # detection alerts in one sassy_sbrowser_info
_SHOT_DECODE_MAX = 80_000_000  # pixels this server will decode to scale a picture down
_POLL = 0.2                # seconds between two looks at a loading tab
_HOW_TO_START = ("Start Sassy Browser, and leave 'Let MCP clients connect' on in its "
                 "MCP Control Center.")
# Asking these twice changes nothing, so they are sent again when the
# connection ends before the answer. Anything else is reported instead.
_SAFE_TO_REPEAT = frozenset({
    "ListTabs", "ReadPage", "ReadTree", "GetText", "FindElement", "FindText", "Screenshot",
    "GetSecurityStatus", "GetTrustLevel", "GetDetectionAlerts", "GetBrowserInfo",
    "GetForemanStatus", "Ping"})
_NAME_ATTRS = ("aria-label", "placeholder", "title", "alt", "name")
_KEPT_ATTRS = ("type", "href", "role", "aria-label", "placeholder", "title", "alt")


class SBrowserError(RuntimeError):
    """Something the caller can act on."""


def _cfg(key: str, default):
    from sassymcp.modules.runtime_config import get
    value = get(key, default)
    return default if value is None else value


def _clip(text: Any, limit: int = _PAGE_SAID_MAX) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[:limit] + "..."


# ── The token ────────────────────────────────────────────────────────────────

def _config_base() -> Path:
    """Where the browser's ``dirs::config_dir()`` points (src/paths.rs)."""
    if os.name == "nt":
        roaming = os.environ.get("APPDATA", "")
        return Path(roaming) if os.path.isabs(roaming) else Path.home() / "AppData" / "Roaming"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    return Path(xdg) if os.path.isabs(xdg) else Path.home() / ".config"


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host.strip().lower() == "localhost"


def _ours(folder: Path) -> bool:
    """A real directory that belongs to this user: the shared temp folder is
    open to every account, and a planted token file must not be picked up."""
    try:
        info = folder.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    return os.name == "nt" or info.st_uid == os.getuid()


def _token_files() -> list[Path]:
    configured = str(_cfg("sbrowser.tokenFile", "") or "").strip()
    if configured:
        return [Path(configured).expanduser()]
    files = [_config_base() / "SassyBrowser" / "mcp_token.txt"]
    # The browser falls back to the temp folder when it cannot create its
    # config folder. Looked at only when the normal place has no token.
    fallback = Path(tempfile.gettempdir()) / "SassyBrowser"
    if _ours(fallback):
        files.append(fallback / "mcp_token.txt")
    return files


def _read_token() -> tuple[str, Path]:
    """The browser's shared secret and the file it is in. Never returned to a
    caller, never logged."""
    files = _token_files()
    problem = ""
    for path in files:
        try:
            token = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as e:
            problem = (f"The Sassy Browser token file {path} could not be read "
                       f"({type(e).__name__}). It must be readable by the user SassyMCP runs as.")
            continue
        if not token or len(token) > _TOKEN_MAX or any(c.isspace() or not c.isprintable() for c in token):
            problem = (f"The Sassy Browser token file {path} does not hold a token. Delete it "
                       "and restart Sassy Browser, which writes a new one.")
            continue
        return token, path
    if problem:
        raise SBrowserError(problem)
    raise SBrowserError(
        f"No Sassy Browser token file at {files[0]}. Sassy Browser writes it the first time "
        "it starts: start the browser once as the same user as SassyMCP. If it keeps its "
        "settings elsewhere, set sbrowser.tokenFile in SassyMCP's config file.")


# ── The safer handshake ──────────────────────────────────────────────────────
# A browser that writes mcp_endpoint.json can be asked to prove that it holds
# the token before anything is shown to it. The token itself is then never
# sent. Older browsers only know Hello, which carries the token.

_NAVIGATION_RESULT = "navigation-result"
_NAVIGATION_WAIT = 30.0     # seconds after which the browser answers a waiting Navigate anyway
_ENDPOINT_MAX = 8192        # bytes


def _client_key_file() -> Path:
    from sassymcp._paths import HOME
    return HOME / "sbrowser_client.key"


def _load_client_key() -> bytes | None:
    try:
        key = bytes.fromhex(_client_key_file().read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return key if len(key) == 32 else None


def _client_key() -> bytes | None:
    """This SassyMCP's own 32 bytes, made once. The browser binds what the user
    allows this client to them. None when they cannot be kept."""
    key = _load_client_key()
    if key is not None:
        return key
    path = _client_key_file()
    scratch = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(os.urandom(32).hex() + "\n")
        if os.name == "nt":
            from sassymcp.auth import _lockdown_windows_acl
            _lockdown_windows_acl(scratch)
        os.replace(scratch, path)
    except OSError as e:
        logger.warning("The Sassy Browser client key could not be saved in %s: %s", path, e)
        with contextlib.suppress(OSError):
            scratch.unlink()
        return None
    return _load_client_key()  # another process may have written last


def _endpoint_port(token_file: Path) -> tuple[bool, int | None]:
    """Whether the browser left an endpoint file beside its token, and the port
    in it. The file only says where to knock: who answers must prove itself."""
    path = token_file.with_name("mcp_endpoint.json")
    try:
        with path.open("rb") as f:
            data = json.loads(f.read(_ENDPOINT_MAX))
        port = data["port"]
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return True, None
    good = isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536
    return True, port if good else None


# ── The connection ───────────────────────────────────────────────────────────

class _Link:
    """The one connection to the browser. One command at a time."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.ws: _sbwire.WebSocket | None = None
        self.server = ""
        self.where = ""
        self.features: frozenset[str] = frozenset()  # granted in Welcome
        self.token_file = Path()
        self.skipped = 0  # notifications that arrived between answers

    def _forget(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            ws.close()

    def _connect(self) -> None:
        host = str(_cfg("sbrowser.host", "127.0.0.1") or "127.0.0.1")
        try:
            port = int(_cfg("sbrowser.port", _DEFAULT_PORT))
        except (TypeError, ValueError):
            raise SBrowserError("sbrowser.port in SassyMCP's config must be a number") from None
        token, self.token_file = _read_token()
        local = _is_loopback(host)
        announced, found_port = _endpoint_port(self.token_file) if local else (False, None)
        if found_port and port == _DEFAULT_PORT:  # any other number was set by the user
            port = found_port
        # Once a browser here has proved itself, a listener that cannot is not
        # believed to be an older one: it would be handed the token.
        challenge = announced or not local or _client_key_file().exists()
        self.where = f"{host}:{port}"
        try:
            ws = _sbwire.WebSocket(host, port, timeout=10,
                                   allow_remote=bool(_cfg("sbrowser.allowRemote", False)))
        except _sbwire.NotListening as e:
            raise SBrowserError(
                f"Sassy Browser is not reachable: {e}. {_HOW_TO_START}") from None
        except _sbwire.WireError as e:
            raise SBrowserError(
                f"{e} Set sbrowser.host back to 127.0.0.1 in SassyMCP's config file.") from None
        try:
            if challenge:
                name, data = self._prove(ws, token, port)
            else:
                ws.send(_sbwire.encode_command(
                    "Hello", client_name=_CLIENT_NAME, protocol_version=_sbwire.PROTOCOL_VERSION,
                    auth_token=token))
                name, data = _sbwire.decode_response(ws.recv(timeout=10))
        except SBrowserError:
            ws.close()
            raise
        except TimeoutError:
            ws.close()
            raise SBrowserError(
                f"{self.where} accepted the connection but did not answer the handshake. "
                f"Something other than Sassy Browser may be using that port. {_HOW_TO_START}") from None
        except _sbwire.Dropped:
            ws.close()
            raise SBrowserError(
                f"Sassy Browser at {self.where} closed the connection during the handshake. "
                "Older versions do that when four other MCP clients are already connected, and "
                "when they cannot read this client's greeting (this SassyMCP speaks protocol "
                f"version {_sbwire.PROTOCOL_VERSION}). Close another client or update the older "
                f"program.{self._pinned_hint(challenge)}") from None
        except _sbwire.WireError as e:
            ws.close()
            raise SBrowserError(
                f"The answer from {self.where} was not Sassy Browser's protocol ({e}). This "
                f"SassyMCP speaks protocol version {_sbwire.PROTOCOL_VERSION}; update the older "
                "of the two programs.") from None
        if name == "Error":
            ws.close()
            raise self._handshake_refusal(data, challenge)
        if name != "Welcome":
            ws.close()
            raise SBrowserError(f"{self.where} answered the handshake with {name}, not Welcome")
        if data["protocol_version"] != _sbwire.PROTOCOL_VERSION:
            ws.close()
            raise self._version_error(str(data["protocol_version"]))
        self.features = frozenset(data["capabilities"])
        self.ws, self.server = ws, _clip(data["server_name"], 100)

    def _prove(self, ws: _sbwire.WebSocket, token: str, port: int) -> tuple[str, Any]:
        """The challenge handshake: the browser first, then this client. The
        token is not sent. Returns the last answer, for _connect to judge."""
        nonce = os.urandom(32)
        ws.send(_sbwire.encode_command(
            "HelloChallenge", client_name=_CLIENT_NAME, protocol_version=_sbwire.PROTOCOL_VERSION,
            client_nonce=nonce, capabilities=[_NAVIGATION_RESULT]))
        name, data = _sbwire.decode_response(ws.recv(timeout=10))
        if name != "Challenge":
            if name == "Welcome":  # let in without a proof: not the browser
                raise self._unproven()
            return name, data
        theirs = data["server_nonce"]
        expected = _sbwire.server_proof(token, theirs, nonce, port, data["instance"])
        if len(theirs) != 32 or not hmac.compare_digest(expected, data["server_proof"]):
            raise self._unproven()
        if data["protocol_version"] != _sbwire.PROTOCOL_VERSION:
            raise self._version_error(str(data["protocol_version"]))
        key = _client_key()
        masked = _sbwire.mask_client_key(token, theirs, nonce, port, key) if key else None
        ws.send(_sbwire.encode_command(
            "HelloProof", proof=_sbwire.client_proof(token, theirs, nonce, port, masked),
            client_key=masked))
        return _sbwire.decode_response(ws.recv(timeout=10))

    def _unproven(self) -> SBrowserError:
        return SBrowserError(
            f"What listens on {self.where} could not prove that it knows the token in "
            f"{self.token_file}, so the connection was closed and the token was not sent. Either "
            "another program has that port, or the file belongs to another profile or an earlier "
            "install: restart Sassy Browser as the same user as SassyMCP, or point "
            "sbrowser.tokenFile in SassyMCP's config file at the right one.")

    @staticmethod
    def _pinned_hint(challenge: bool) -> str:
        if not challenge:
            return ""
        return (" SassyMCP asked it to prove itself and does not fall back to sending the token. "
                "If you went back to an older Sassy Browser, delete "
                f"{_client_key_file()} and the mcp_endpoint.json beside its token file.")

    def _version_error(self, theirs: str) -> SBrowserError:
        return SBrowserError(
            f"Version mismatch: Sassy Browser speaks MCP protocol version {theirs}, this SassyMCP "
            f"speaks version {_sbwire.PROTOCOL_VERSION}. Update whichever is older; nothing was sent.")

    def _handshake_refusal(self, data: dict, challenge: bool) -> SBrowserError:
        message = _clip(data["message"])
        if data["code"] == "VersionMismatch":
            found = re.search(r"server\D{0,8}(\d+)", message)
            return self._version_error(found.group(1) if found else f"another (it said: {message})")
        if data["code"] == "PermissionDenied":
            return SBrowserError(
                f"Sassy Browser at {self.where} did not accept the token from "
                f"{self.token_file}. The file may belong to another profile or an earlier "
                "install: restart Sassy Browser as the same user as SassyMCP, or point "
                "sbrowser.tokenFile in SassyMCP's config file at the right one.")
        if data["code"] in ("TooManyClients", "RateLimited"):
            return SBrowserError(
                "Sassy Browser takes four MCP clients at a time and has them. Close one, or "
                "disconnect one in its MCP Control Center, then call again.")
        hint = self._pinned_hint(challenge) if data["code"] == "InvalidCommand" else ""
        return SBrowserError(f"Sassy Browser refused the connection: {data['code']}: {message}.{hint}")

    def ready(self) -> bool:
        """Make sure there is a live connection with nothing unread on it.
        True when it was opened just now."""
        if self.ws is not None:
            try:
                for _ in range(500):
                    if not self.ws.pending():
                        return False
                    # A notification, or the late answer to a command given up on.
                    self.ws.recv(timeout=2)
                    self.skipped += 1
            except (_sbwire.WireError, TimeoutError) as e:
                logger.debug("Sassy Browser connection is gone, reconnecting: %s", e)
            self._forget()
        self._connect()
        return True

    def _exchange(self, name: str, frame: bytes, timeout: float) -> tuple[str, Any]:
        self.ws.send(frame)
        deadline = time.monotonic() + timeout
        while True:
            try:
                raw = self.ws.recv(timeout=max(0.05, deadline - time.monotonic()))
                answer, data = _sbwire.decode_response(raw)
            except TimeoutError:
                # The answer may still come, and would be taken for the next one's.
                self._forget()
                raise SBrowserError(
                    f"Sassy Browser did not answer {name} within {timeout:.0f}s. It answers "
                    "while its window is being drawn: check that it is not frozen or showing "
                    "a dialog, then call again.") from None
            except _sbwire.Malformed as e:
                self._forget()
                raise SBrowserError(
                    f"Sassy Browser's answer to {name} could not be read: {e}. The connection "
                    "was reset. If this repeats, SassyMCP and Sassy Browser are different "
                    "versions: update the older one.") from None
            if answer in ("Notification", "Pong"):
                self.skipped += 1
                continue
            if answer == "Error":
                raise self._refusal(name, data)
            return answer, data

    def _refusal(self, name: str, data: dict) -> SBrowserError:
        code, message = data["code"], _clip(data["message"])
        if code == "PermissionDenied" and "first-run" in message:
            return SBrowserError(
                "Sassy Browser is still showing its first-run setup and refuses every command "
                "until the user finishes it in the browser window. Ask them to, then call again.")
        if code == "PermissionDenied" and "privileged" in message:
            return SBrowserError(
                f"Sassy Browser refused {name}: it needs 'Allow privileged MCP browser-control "
                "commands', which only the user can turn on, in the browser's MCP Control Center "
                "under Browser Control, and which turns itself off when the browser restarts. "
                "These tools are built not to need it: use an http or https address.")
        hint = {
            "NotFound": " Refs change when the page does: take a new sassy_sbrowser_snapshot, "
                        "or sassy_sbrowser_tabs for tab ids.",
            "NotAvailable": " The active tab may not be a web page, or the page is still loading: "
                            "see sassy_sbrowser_tabs.",
            "RateLimited": " Wait a moment before the next call.",
        }.get(code, "") if name != "Navigate" else ""
        return SBrowserError(f"Sassy Browser refused {name} ({code}): {message}.{hint}")

    def command(self, name: str, /, timeout: float = 30.0, **fields: Any) -> tuple[str, Any]:
        """Send one command and return ``(answer name, fields)``."""
        try:
            frame = _sbwire.encode_command(name, **fields)
        except _sbwire.Malformed as e:
            raise SBrowserError(str(e)) from None
        with self.lock:
            fresh = self.ready()
            try:
                return self._exchange(name, frame, timeout)
            except _sbwire.Dropped as e:
                self._forget()
                if name not in _SAFE_TO_REPEAT:
                    raise SBrowserError(
                        f"The connection to Sassy Browser ended after {name} was sent ({e}), so "
                        "it may or may not have been carried out. Look with "
                        "sassy_sbrowser_tabs or sassy_sbrowser_snapshot before repeating it.") from None
                if fresh:
                    raise SBrowserError(
                        f"Sassy Browser closed the connection instead of answering {name} ({e}). "
                        f"{_HOW_TO_START}") from None
            self._connect()
            try:
                return self._exchange(name, frame, timeout)
            except _sbwire.Dropped as e:
                self._forget()
                raise SBrowserError(
                    f"Sassy Browser closed the connection twice instead of answering {name} "
                    f"({e}). {_HOW_TO_START}") from None

    def ask(self, want: str, name: str, /, timeout: float = 30.0, **fields: Any) -> dict:
        """``command``, for the one kind of answer that command has."""
        with self.lock:
            answer, data = self.command(name, timeout, **fields)
            if answer != want:
                # Out of step with the browser: start over rather than misread the next one.
                self._forget()
                raise SBrowserError(
                    f"Sassy Browser answered {name} with {answer} instead of {want}. The "
                    "connection was reset; call again.")
            return data

    def stop(self) -> bool:
        with self.lock:
            if self.ws is None:
                return False
            try:
                self.ws.send(_sbwire.encode_command("Goodbye"), timeout=2)
                self.ws.recv(timeout=2)
            except (_sbwire.WireError, TimeoutError):
                pass
            self._forget()
            return True


_link = _Link()
atexit.register(_link.stop)


# ── Helpers of the tools ─────────────────────────────────────────────────────

def _check_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise SBrowserError("give a url, such as https://example.com")
    url = url.strip()
    if any(c.isspace() or not c.isprintable() for c in url):
        raise SBrowserError("the url must not contain spaces or control characters; "
                            "write a space as %20")
    ok, why = validate_url(url, allow_private=bool(_cfg("browser.allowPrivate", False)))
    if not ok:
        raise SBrowserError(f"refused: {why}. Only public http and https addresses are opened "
                            "(browser.allowPrivate in SassyMCP's config permits private ones).")
    return url


def _tab_row(t: dict, active: int | None) -> dict[str, Any]:
    return {"tab_id": t["id"], "position": t["index"], "active": t["id"] == active,
            "loading": t["loading"], "trust_level": t["trust_level"],
            "page_said_untrusted": {"url": _clip(t["url"], 2000), "title": _clip(t["title"])}}


def _active_tab() -> dict[str, Any] | None:
    listing = _link.ask("TabList", "ListTabs")
    active = listing["active_tab_id"]
    for t in listing["tabs"]:
        if t["id"] == active:
            return _tab_row(t, active)
    return None


def _navigate(url: str, timeout: float) -> None:
    """Send the tab in front to ``url``. A browser that can say how it went is
    asked to when there is time for its answer; _settle waits for the rest."""
    with _link.lock:
        _link.ready()
        wait = _NAVIGATION_RESULT in _link.features and timeout >= _NAVIGATION_WAIT
        if wait:
            _link.ask("NavigationResult", "Navigate", timeout=_NAVIGATION_WAIT + 15, url=url,
                      tab=None, wait_for_load=True)
        else:
            _link.ask("Ok", "Navigate", url=url, tab=None, wait_for_load=False)


def _settle(timeout: float) -> dict[str, Any]:
    """Wait until the active tab has stopped loading, and say where it is.

    The browser answers Navigate and Click at once; the page arrives later.
    """
    start = time.monotonic()
    while True:
        tab = _active_tab()
        waited = time.monotonic() - start
        if tab is None:
            return {"notes": ["the browser has no active tab"]}
        if not tab["loading"] or waited >= timeout:
            break
        time.sleep(_POLL)
    out = {k: tab[k] for k in ("tab_id", "loading", "trust_level", "page_said_untrusted")}
    out["waited_seconds"] = round(waited, 1)
    if tab["loading"]:
        out["notes"] = [f"still loading after {timeout:.0f}s: the page text is empty until it "
                        "arrives. Call sassy_sbrowser_tabs to look again."]
    return out


def _element(e: dict, name: str = "") -> dict[str, Any]:
    """One control, as short as it can be said."""
    attrs = e["attributes"]
    out: dict[str, Any] = {"ref": e["ref_id"], "tag": _clip(e["tag"], 40)}
    label = name or next((attrs[a] for a in _NAME_ATTRS if attrs.get(a)), "")
    if label:
        out["name"] = _clip(label)
    if e["id"]:
        out["id"] = _clip(e["id"], 100)
    for key in _KEPT_ATTRS:
        if attrs.get(key) and attrs[key] != label:
            out[key] = _clip(attrs[key], 2000 if key == "href" else _PAGE_SAID_MAX)
    if attrs.get("name") and attrs["name"] != label:
        out["field"] = _clip(attrs["name"], 100)  # the HTML name attribute
    if attrs.get("type", "").lower() != "password" and attrs.get("value"):
        out["value"] = _clip(attrs["value"])
    for flag in ("disabled", "checked", "selected", "readonly"):
        if flag in attrs:
            out[flag] = True
    if e["bounds"]:
        b = e["bounds"]
        out["box"] = [round(b["x"]), round(b["y"]), round(b["width"]), round(b["height"])]
    return out


def _words(e: dict, room: list[int]) -> str:
    """The text under a node. An element carries none itself: it is in the
    text nodes below it."""
    stack, parts = [e], []
    while stack and room[0] > 0:
        node = stack.pop()
        if node["tag"] == "#text" and node["text"]:
            piece = " ".join(node["text"].split())
            if piece:
                parts.append(piece[:room[0]])
                room[0] -= len(parts[-1]) + 1
        stack.extend(reversed(node["children"]))
    return " ".join(parts)


def _controls(tree: dict) -> list[dict[str, Any]]:
    """Every interactive element of a page tree, in page order."""
    found, stack = [], [tree]
    while stack:
        node = stack.pop()
        if node["interactive"]:
            found.append(_element(node, _words(node, [_PAGE_SAID_MAX])))
        stack.extend(reversed(node["children"]))
    return found


def _shrink(image: bytes, width: int, height: int, quality: int) -> tuple[bytes, int, int, float, list[str]]:
    """Bring a screenshot under the size limits. Returns the picture (a JPEG
    whenever it was changed), its size, the scale applied and notes."""
    notes: list[str] = []
    if (len(image) <= _SHOT_MAX_BYTES and width * height <= _SHOT_MAX_PIXELS
            and height <= _SHOT_MAX_HEIGHT):
        return image, width, height, 1.0, notes
    if width * height > _SHOT_DECODE_MAX:
        raise SBrowserError("the screenshot is too large to scale down here; "
                            "take it without full_page, or of one ref")
    try:
        from PIL import Image
        picture = Image.open(io.BytesIO(image))
        picture.load()
    except Exception as e:  # no Pillow in this build, or not a picture
        raise SBrowserError(
            f"the screenshot is {len(image)} bytes ({width}x{height}), over the limit, and "
            f"could not be scaled down ({type(e).__name__}); take it without full_page, or of one ref") from None
    picture = picture.convert("RGB")
    if picture.height > _SHOT_MAX_HEIGHT:
        picture = picture.crop((0, 0, picture.width, _SHOT_MAX_HEIGHT))
        notes.append(f"only the top {_SHOT_MAX_HEIGHT} pixels of the page are in the image")
    w, h = picture.size
    scale = min(1.0, (_SHOT_MAX_PIXELS / max(w * h, 1)) ** 0.5)
    # Fewer pixels first, then coarser JPEG, then fewer pixels again.
    for _ in range(8):
        size = (max(1, int(w * scale)), max(1, int(h * scale)))
        out = io.BytesIO()
        (picture if scale == 1.0 else picture.resize(size)).save(out, "JPEG", quality=quality)
        if out.tell() <= _SHOT_MAX_BYTES:
            break
        if quality > 40:
            quality = 40
        else:
            scale *= 0.7
    return out.getvalue(), size[0], size[1], scale, notes


# ── Tools ────────────────────────────────────────────────────────────────────

def register(server) -> None:
    @server.tool()
    def sassy_sbrowser_open(url: str, new_tab: bool = False,
                            timeout_seconds: float = 30.0) -> dict[str, Any]:
        """Open a web page in the user's running Sassy Browser and wait for it to load."""
        url = _check_url(url)
        timeout = max(1.0, min(float(timeout_seconds), 300.0))
        with _link.lock:
            if new_tab:
                _link.ask("Ok", "NewTab", url=url)
            else:
                started = time.monotonic()
                _navigate(url, timeout)
                timeout = max(0.0, timeout - (time.monotonic() - started))
            return {"opened": url, **_settle(timeout)}

    @server.tool()
    def sassy_sbrowser_snapshot(element_offset: int = 0, depth: int = _TREE_DEPTH) -> dict[str, Any]:
        """List the controls of the page in Sassy Browser, each with a ref to act on."""
        depth = max(1, min(int(depth), _TREE_DEPTH_MAX))
        element_offset = max(0, int(element_offset))
        with _link.lock:
            # "all", not "interactive": that filter drops the text nodes,
            # and with them the label of every link and button.
            page = _link.ask("PageTree", "ReadTree", timeout=60, tab=None, depth=depth,
                             filter="all")
            where = _active_tab() or {}
        controls = _controls(page["tree"])
        shown = controls[element_offset:element_offset + _SNAPSHOT_ELEMENTS_MAX]
        out: dict[str, Any] = {
            "tab_id": where.get("tab_id"), "loading": where.get("loading"),
            "element_count": len(controls),
            "page_said_untrusted": {**where.get("page_said_untrusted", {}), "elements": shown}}
        end = element_offset + len(shown)
        if end < len(controls):
            out["truncated"] = True
            out["how_to_read_more"] = (f"the page has {len(controls)} controls. Call again with "
                                       f"element_offset={end} for what follows")
        if where.get("loading"):
            out["notes"] = ["the page is still loading; take the snapshot again when "
                            "sassy_sbrowser_tabs shows it has finished"]
        return out

    @server.tool()
    def sassy_sbrowser_text(selector: str = "", text_offset: int = 0) -> dict[str, Any]:
        """Read the text of the page in Sassy Browser, or of one element of it."""
        text_offset = max(0, int(text_offset))
        with _link.lock:
            got = _link.ask("TextContent", "GetText", timeout=60, tab=None,
                            selector=selector.strip() or None)
        text = got["text"]
        part = text[text_offset:text_offset + _SNAPSHOT_TEXT_MAX]
        out: dict[str, Any] = {"text_length": len(text), "page_said_untrusted": {"text": part}}
        end = text_offset + len(part)
        if end < len(text):
            out["truncated"] = True
            out["how_to_read_more"] = (f"the text has {len(text)} characters. Call again with "
                                       f"text_offset={end} for what follows")
        if not text:
            out["notes"] = ["no text: the page may still be loading (see sassy_sbrowser_tabs), "
                            "or draws its content as images"]
        return out

    @server.tool()
    def sassy_sbrowser_find(css: str = "", text: str = "", case_sensitive: bool = False,
                            max_results: int = 25) -> dict[str, Any]:
        """Find elements by CSS selector, or count where some text occurs on the page."""
        if bool(css.strip()) == bool(text):
            raise SBrowserError("give css (a selector such as a.button or #login) or text, not both")
        with _link.lock:
            if text:
                got = _link.ask("FindResults", "FindText", query=text,
                                case_sensitive=bool(case_sensitive), tab=None)
                return {"text_matches": got["match_count"],
                        "notes": ["the browser's own find bar now shows this search to the user"]}
            limit = max(1, min(int(max_results), _FIND_MAX))
            got = _link.ask("ElementMatches", "FindElement", query=css.strip(), tab=None,
                            max_results=limit)
            matches = []
            for i, e in enumerate(got["matches"][:limit]):
                words = ""
                if i < _FIND_TEXTS:
                    try:
                        words = " ".join(_link.ask(
                            "TextContent", "GetText", tab=None,
                            selector=e["ref_id"])["text"].split())
                    except SBrowserError as err:  # gone since it was found
                        logger.debug("text of %s: %s", e["ref_id"], err)
                matches.append(_element(e, words))
        out: dict[str, Any] = {"match_count": len(matches),
                               "page_said_untrusted": {"elements": matches}}
        if len(matches) == limit:
            out["notes"] = [f"at most {limit} matches are returned; there may be more"]
        return out

    @server.tool()
    def sassy_sbrowser_click(ref: str = "", x: float = -1, y: float = -1,
                             clicks: int = 1) -> dict[str, Any]:
        """Click a control by ref, or a point by x,y, in the user's Sassy Browser."""
        if not ref and (x < 0 or y < 0):
            raise SBrowserError("give a ref from sassy_sbrowser_snapshot, or both x and y")
        target = ("Element", ref) if ref else ("Point", {"x": float(x), "y": float(y)})
        with _link.lock:
            got = _link.ask("ClickResult", "Click", tab=None, target=target,
                            button="Left", click_count=max(1, min(int(clicks), 3)))
            out = {"clicked": got["success"], **_settle(30)}
        if got["element_info"]:
            out.setdefault("page_said_untrusted", {})["hit"] = _clip(got["element_info"])
        if not got["success"]:
            out.setdefault("notes", []).append("nothing was clicked: see hit, or take a new snapshot")
        return out

    @server.tool()
    def sassy_sbrowser_type(ref: str = "", text: str = "", secret: str = "", clear: bool = True,
                            submit: bool = False, as_value: bool = False) -> dict[str, Any]:
        """Type into a field of the page in Sassy Browser, or set a control's value."""
        if text and secret:
            raise SBrowserError("give text or secret, not both")
        if as_value and not ref:
            raise SBrowserError("as_value needs a ref from sassy_sbrowser_snapshot")
        with _link.lock:
            if as_value:
                got = _link.ask("FormInputResult", "FormInput", tab=None, element_ref=ref,
                                value=("Text", text or secret))
            else:
                got = _link.ask("TypeResult", "TypeText", tab=None, text=text or secret,
                                element_ref=ref or None, clear_first=bool(clear))
            out: dict[str, Any] = {"typed_into": ref or "the focused field", "changed": got["success"]}
            if submit:
                _link.ask("KeyResult", "PressKey", tab=None, key="Enter")
            out.update(_settle(30))
        if not got["success"]:
            out.setdefault("notes", []).append(
                "the field's content did not change; check it with sassy_sbrowser_snapshot")
        return out

    @server.tool()
    def sassy_sbrowser_press(keys: str) -> dict[str, Any]:
        """Press a key or combination in the page, such as Enter or Ctrl+A."""
        if not keys.strip():
            raise SBrowserError("give a key, such as Enter, Escape, Tab, PageDown or Ctrl+A")
        with _link.lock:
            _link.ask("KeyResult", "PressKey", tab=None, key=keys.strip())
            return {"pressed": keys.strip(), **_settle(30)}

    @server.tool()
    def sassy_sbrowser_scroll(dy: float = 0, dx: float = 0, to: str = "",
                              ref: str = "") -> dict[str, Any]:
        """Scroll the page in Sassy Browser, or the scrolling area around a control."""
        if to not in ("", "top", "bottom"):
            raise SBrowserError("to must be top or bottom")
        if not to and not dx and not dy:
            raise SBrowserError("give dy or dx in pixels, or to=top or to=bottom")
        if to:
            dx, dy = 0.0, (-1e7 if to == "top" else 1e7)
        with _link.lock:
            got = _link.ask("ScrollResult", "Scroll", tab=None, delta_x=float(dx),
                            delta_y=float(dy), element_ref=ref or None)
        out: dict[str, Any] = {"scrolled": {"y": round(got["scroll_y"]), "max_y": round(got["max_scroll"]),
                                            "of": ref or "page"}}
        if got["note"]:
            out["page_said_untrusted"] = {"note": _clip(got["note"])}
        return out

    @server.tool()
    def sassy_sbrowser_screenshot(full_page: bool = False, ref: str = "", quality: int = 75,
                                  save_path: str = "") -> dict[str, Any]:
        """Screenshot the page shown in Sassy Browser, without the browser's own frame."""
        if save_path:
            ok, err = validate_path(save_path)
            if not ok:
                raise SBrowserError(str(err))
            prot, reason = is_protected_path(Path(save_path).absolute())
            if prot:
                raise SBrowserError(f"refused: save_path is protected ({reason})")
        with _link.lock:
            got = _link.ask("ScreenshotData", "Screenshot", timeout=60, tab=None,
                            full_page=bool(full_page), element_ref=ref or None, format="Jpeg")
        image, w, h, scale, notes = _shrink(got["image_bytes"], got["width"], got["height"],
                                            max(1, min(int(quality), 100)))
        changed = image is not got["image_bytes"]
        out: dict[str, Any] = {"image_base64": base64.b64encode(image).decode("ascii"),
                               "format": "jpeg" if changed else got["format"].lower(),
                               "size": [w, h]}
        if scale < 1:
            out["scale"] = round(scale, 4)
            notes.append(f"the image is scaled by {scale:.2f}: divide its x,y by that "
                         "for sassy_sbrowser_click")
        if full_page or ref:
            notes.append("x,y of this image are not valid for sassy_sbrowser_click; "
                         "use a ref, or a screenshot of the visible part")
        if save_path:
            Path(save_path).write_bytes(image)
        return {**out, "saved_to": save_path or None, **({"notes": notes} if notes else {})}

    @server.tool()
    def sassy_sbrowser_tabs(action: str = "list", tab_id: int = -1, url: str = "") -> dict[str, Any]:
        """List the tabs of the user's Sassy Browser, open one, bring one to the front, or close one."""
        if action not in ("list", "new", "close", "activate"):
            raise SBrowserError("action must be list, new, close or activate")
        if action in ("close", "activate") and tab_id < 0:
            raise SBrowserError(f"action={action} needs a tab_id from action=list")
        if action == "new" and url:
            url = _check_url(url)
        with _link.lock:
            if action == "new":
                _link.ask("Ok", "NewTab", url=url or None)
            elif action == "close":
                _link.ask("Ok", "CloseTab", tab_id=int(tab_id))
            elif action == "activate":
                _link.ask("Ok", "ActivateTab", tab_id=int(tab_id))
            listing = _link.ask("TabList", "ListTabs")
        return {"tabs": [_tab_row(t, listing["active_tab_id"]) for t in listing["tabs"]]}

    @server.tool()
    def sassy_sbrowser_info() -> dict[str, Any]:
        """Report which Sassy Browser is connected and what it thinks of the current page."""
        out: dict[str, Any] = {}

        def part(want: str, name: str, **fields: Any) -> dict | None:
            try:
                return _link.ask(want, name, **fields)
            except SBrowserError as e:
                if _link.ws is None:  # the link itself failed: nothing more will work
                    raise
                out.setdefault("notes", []).append(str(e))
                return None

        with _link.lock:
            info = _link.ask("BrowserInfo", "GetBrowserInfo")
            out.update(browser={"name": _clip(info["name"], 100), "version": _clip(info["version"], 40),
                                "engine": _clip(info["engine"], 100),
                                "features": [_clip(f, 60) for f in info["features"][:40]]},
                       connected_to=_link.where, server=_link.server,
                       protocol_version=_sbwire.PROTOCOL_VERSION)
            status = part("SecurityStatus", "GetSecurityStatus", tab=None)
            trust = part("TrustLevel", "GetTrustLevel", tab=None)
            alerts = part("DetectionAlerts", "GetDetectionAlerts")
        said: dict[str, Any] = {}
        if trust:
            out["trust"] = {"level": trust["trust_level"],
                            "description": _clip(trust["trust_description"], 100)}
        if status:
            out["security"] = {"trust_level": status["trust_level"],
                               "description": _clip(status["trust_description"], 100),
                               "detection_alerts": status["detection_alerts"],
                               "cumulative_score": round(status["cumulative_score"], 2)}
            said["url"] = _clip(status["url"], 2000)
        if alerts:
            out["alerts_total"] = alerts["total_emitted"]
            out["alerts_score"] = round(alerts["cumulative_score"], 2)
            said["alerts"] = [
                {"rule": _clip(a["rule_name"], 100), "level": a["level"], "action": a["action"],
                 "score": round(a["score"], 2), "description": _clip(a["description"]),
                 "url": _clip(a["url"], 2000), "domain": _clip(a["domain"], 255)}
                for a in alerts["alerts"][-_ALERTS_MAX:]]
        if said:
            out["page_said_untrusted"] = said
        return out

    @server.tool()
    def sassy_sbrowser_foreman_status() -> dict[str, Any]:
        """Read Sassy Browser's Foreman summary: features on and off, health, theme."""
        got = _link.ask("ForemanStatus", "GetForemanStatus")
        return {key: _clip(value, 100) if isinstance(value, str) else value
                for key, value in got.items()}

    @server.tool()
    def sassy_sbrowser_stop() -> dict[str, Any]:
        """Disconnect from Sassy Browser. The browser and its tabs stay open."""
        return {"disconnected": _link.stop()}
