# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Talk to a running Sassy Browser over its native MCP socket.

Sassy Browser listens on ``ws://127.0.0.1:9998``. One WebSocket binary
message carries one frame: the four bytes ``SASY``, then a command or an
answer in bincode 1.3 (little-endian fixed-width integers, a u32 variant
index, a u64 length before every string, list and map, one tag byte before
an Option). There is no length prefix and no request id: answers come back
in the order the commands were sent, so a caller keeps one command in flight.

Three parts, top to bottom: the bincode readers and writers, the vocabulary
(a mirror of ``src/mcp_protocol.rs`` in the browser, variant order included,
because the order is the wire format), and a small RFC 6455 client.

Standard library only, so it works in the frozen binaries, which ship no
WebSocket library. The token that opens the socket is passed in by the
caller and is never logged here.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import select
import socket
import struct
import time
from typing import Any

PROTOCOL_VERSION = 4
MAGIC = b"SASY"
MAX_COMMAND_BYTES = 1024 * 1024       # the browser drops a client that sends more
MAX_MESSAGE_BYTES = 16 * 1024 * 1024  # the most this client collects for one answer
_MAX_NESTING = 128                    # of structs inside structs (a page tree)
_HANDSHAKE_MAX = 8192                 # bytes of HTTP answer to the upgrade
_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WireError(RuntimeError):
    """The link to Sassy Browser failed. Subclasses say how."""


class NotListening(WireError):
    """Nothing accepted the connection, or it was not Sassy Browser."""


class Dropped(WireError):
    """The connection ended, or went quiet for too long."""


class Malformed(WireError):
    """Bytes arrived that are not a frame this client understands."""


# ── bincode 1.3 ──────────────────────────────────────────────────────────────
# Each type knows its Rust spelling (compared against the browser's source by
# the tests), how to write a Python value and how to read one back.

class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.depth = 0

    @property
    def left(self) -> int:
        return len(self.data) - self.pos

    def take(self, n: int) -> bytes:
        if n > self.left:
            raise Malformed(f"frame ends {n - self.left} bytes early")
        self.pos += n
        return self.data[self.pos - n:self.pos]

    def length(self) -> int:
        """A u64 count. Every item is at least one byte, so a count beyond
        what is left is a lie and nothing is allocated for it."""
        (n,) = struct.unpack("<Q", self.take(8))
        if n > self.left:
            raise Malformed(f"a length of {n} is more than the {self.left} bytes that follow")
        return n


class _Type:
    rust = ""

    def write(self, out: bytearray, value: Any) -> None:
        raise NotImplementedError

    def read(self, r: _Reader) -> Any:
        raise NotImplementedError


class _Number(_Type):
    def __init__(self, rust: str, fmt: str) -> None:
        self.rust = rust
        self._s = struct.Struct(fmt)

    def write(self, out, value):
        try:
            out += self._s.pack(value)
        except struct.error as e:
            raise Malformed(f"{value!r} does not fit {self.rust}: {e}") from None

    def read(self, r):
        return self._s.unpack(r.take(self._s.size))[0]


class _Bool(_Type):
    rust = "bool"

    def write(self, out, value):
        out.append(1 if value else 0)

    def read(self, r):
        b = r.take(1)[0]
        if b > 1:
            raise Malformed(f"a bool was {b}")
        return b == 1


class _Str(_Type):
    rust = "String"

    def write(self, out, value):
        raw = value.encode("utf-8")
        out += struct.pack("<Q", len(raw)) + raw

    def read(self, r):
        try:
            return r.take(r.length()).decode("utf-8")
        except UnicodeDecodeError:
            raise Malformed("a string was not UTF-8") from None


class _Bytes(_Type):
    rust = "Vec<u8>"

    def write(self, out, value):
        out += struct.pack("<Q", len(value)) + bytes(value)

    def read(self, r):
        return r.take(r.length())


class Opt(_Type):
    def __init__(self, inner: _Type) -> None:
        self.inner = inner
        self.rust = f"Option<{inner.rust}>"

    def write(self, out, value):
        if value is None:
            out.append(0)
        else:
            out.append(1)
            self.inner.write(out, value)

    def read(self, r):
        tag = r.take(1)[0]
        if tag > 1:
            raise Malformed(f"an Option tag was {tag}")
        return self.inner.read(r) if tag else None


class Vec(_Type):
    def __init__(self, inner: _Type) -> None:
        self.inner = inner
        self.rust = f"Vec<{inner.rust}>"

    def write(self, out, value):
        out += struct.pack("<Q", len(value))
        for item in value:
            self.inner.write(out, item)

    def read(self, r):
        return [self.inner.read(r) for _ in range(r.length())]


class Map(_Type):
    def __init__(self, key: _Type, value: _Type) -> None:
        self.key, self.value = key, value
        self.rust = f"HashMap<{key.rust}, {value.rust}>"

    def write(self, out, value):
        out += struct.pack("<Q", len(value))
        for k, v in value.items():
            self.key.write(out, k)
            self.value.write(out, v)

    def read(self, r):
        return {self.key.read(r): self.value.read(r) for _ in range(r.length())}


class Named(_Type):
    """Another spelling of a type that changes nothing on the wire: a Rust
    ``type`` alias, a ``Box``, or a struct that contains itself."""

    def __init__(self, rust: str, inner: _Type | None = None) -> None:
        self.rust = rust
        self.inner = inner

    def write(self, out, value):
        self.inner.write(out, value)

    def read(self, r):
        return self.inner.read(r)


class Struct(_Type):
    """Fields in declaration order, nothing between them. A dict in Python."""

    def __init__(self, rust: str, /, **fields: _Type) -> None:
        self.rust = rust
        self.fields = fields

    def write(self, out, value):
        missing = self.fields.keys() - value.keys()
        extra = value.keys() - self.fields.keys()
        if missing or extra:
            raise Malformed(f"{self.rust}: missing {sorted(missing)}, unknown {sorted(extra)}")
        for name, kind in self.fields.items():
            kind.write(out, value[name])

    def read(self, r):
        r.depth += 1
        if r.depth > _MAX_NESTING:
            raise Malformed(f"{self.rust} is nested more than {_MAX_NESTING} deep")
        value = {name: kind.read(r) for name, kind in self.fields.items()}
        r.depth -= 1
        return value


class Variant:
    """One arm of an enum: ``V("Goodbye")`` has no data, ``V("Ping", seq=U64)``
    has named fields, ``V("Element", STR)`` wraps one unnamed value."""

    def __init__(self, name: str, single: _Type | None = None, /, **fields: _Type) -> None:
        self.name = name
        self.single = single
        self.body = Struct(name, **fields)

    @property
    def is_unit(self) -> bool:
        return self.single is None and not self.body.fields


V = Variant


class Enum(_Type):
    """A u32 variant index, then that variant's data.

    An enum whose variants all carry nothing is a plain string in Python
    (``"Left"``). Otherwise a value is ``(name, data)``: data is a dict of the
    named fields (empty for a variant without any), or the one wrapped value.
    """

    def __init__(self, rust: str, *variants: Variant) -> None:
        self.rust = rust
        self.variants = variants
        self.index = {v.name: i for i, v in enumerate(variants)}
        self.plain = all(v.is_unit for v in variants)

    def write(self, out, value):
        name, data = (value, {}) if self.plain else value
        if name not in self.index:
            raise Malformed(f"{self.rust} has no variant {name!r}")
        out += struct.pack("<I", self.index[name])
        variant = self.variants[self.index[name]]
        if variant.single is not None:
            variant.single.write(out, data)
        else:
            variant.body.write(out, data)

    def read(self, r):
        (i,) = struct.unpack("<I", r.take(4))
        if i >= len(self.variants):
            raise Malformed(
                f"unknown {self.rust} variant index {i} (this client knows 0 to "
                f"{len(self.variants) - 1}): the browser is newer than this client")
        variant = self.variants[i]
        if self.plain:
            return variant.name
        data = variant.single.read(r) if variant.single is not None else variant.body.read(r)
        return variant.name, data


U8 = _Number("u8", "<B")
U16 = _Number("u16", "<H")
U32 = _Number("u32", "<I")
U64 = _Number("u64", "<Q")
USIZE = _Number("usize", "<Q")
F32 = _Number("f32", "<f")
F64 = _Number("f64", "<d")
BOOL = _Bool()
STR = _Str()
BYTES = _Bytes()

# ── The vocabulary: src/mcp_protocol.rs, in its order ────────────────────────

TAB = Named("TabRef", Opt(U64))

MouseButton = Enum("MouseButton", V("Left"), V("Middle"), V("Right"))
ClickTarget = Enum("ClickTarget", V("Element", STR), V("Point", x=F32, y=F32))
FormValue = Enum("FormValue", V("Text", STR), V("Bool", BOOL), V("Number", F64))
ImageFormat = Enum("ImageFormat", V("Png"), V("Jpeg"))
CookieAction = Enum("CookieAction", V("Get"), V("Set"), V("Delete"), V("List"))
ForemanActionWire = Enum("ForemanActionWire", V("Enable"), V("Disable"), V("Configure"), V("Query"))
ErrorCode = Enum(
    "ErrorCode", V("Unknown"), V("InvalidCommand"), V("PermissionDenied"), V("NotFound"),
    V("Timeout"), V("VersionMismatch"), V("InternalError"), V("RateLimited"), V("NotAvailable"),
    V("TooManyClients"))
NotificationType = Enum("NotificationType", V("DetectionAlert"))

ElementBounds = Struct("ElementBounds", x=F32, y=F32, width=F32, height=F32)
_ElementInfoAgain = Named("ElementInfo")
ElementInfo = Struct(
    "ElementInfo", ref_id=STR, tag=STR, id=Opt(STR), classes=Vec(STR), text=Opt(STR),
    attributes=Map(STR, STR), interactive=BOOL, bounds=Opt(ElementBounds),
    children=Vec(_ElementInfoAgain))
_ElementInfoAgain.inner = ElementInfo
DownloadWire = Struct("DownloadWire", url=STR, filename=STR, received=U64, total=Opt(U64), done=BOOL)
LinkWire = Struct("LinkWire", url=STR, title=STR)
DetectionAlertWire = Struct(
    "DetectionAlertWire", rule_name=STR, level=U8, description=STR, url=STR, domain=STR,
    score=F32, action=U8)
TabInfo = Struct("TabInfo", id=U64, index=USIZE, title=STR, url=STR, loading=BOOL, trust_level=U8)
CookieWire = Struct("CookieWire", domain=STR, name=STR, value=STR, secure=BOOL, http_only=BOOL)

_CommandAgain = Named("Box<McpCommand>")
McpCommand = Enum(
    "McpCommand",
    # Session
    V("Hello", client_name=STR, protocol_version=U32, auth_token=Opt(STR)),
    V("Ping", seq=U64),
    V("Goodbye"),
    # Navigation
    V("Navigate", url=STR, tab=TAB, wait_for_load=BOOL),
    V("GoBack", tab=TAB),
    V("GoForward", tab=TAB),
    V("Reload", tab=TAB),
    # Tabs
    V("ListTabs"),
    V("NewTab", url=Opt(STR)),
    V("CloseTab", tab_id=U64),
    V("ActivateTab", tab_id=U64),
    # Reading
    V("ReadPage", tab=TAB),
    V("ReadTree", tab=TAB, depth=U32, filter=STR),
    V("GetText", tab=TAB, selector=Opt(STR)),
    V("FindElement", query=STR, tab=TAB, max_results=U32),
    V("FindText", query=STR, case_sensitive=BOOL, tab=TAB),
    # Interaction
    V("Click", tab=TAB, target=ClickTarget, button=MouseButton, click_count=U32),
    V("TypeText", tab=TAB, text=STR, element_ref=Opt(STR), clear_first=BOOL),
    V("PressKey", tab=TAB, key=STR),
    V("Scroll", tab=TAB, delta_x=F32, delta_y=F32, element_ref=Opt(STR)),
    V("FormInput", tab=TAB, element_ref=STR, value=FormValue),
    # Capture
    V("Screenshot", tab=TAB, full_page=BOOL, element_ref=Opt(STR), format=ImageFormat),
    # Scripting
    V("ExecuteScript", tab=TAB, code=STR),
    # Security
    V("GetSecurityStatus", tab=TAB),
    V("GetTrustLevel", tab=TAB),
    V("GetDetectionAlerts"),
    V("ClearDetectionAlerts"),
    # Files
    V("OpenFile", path=STR),
    V("GetFileInfo", tab=TAB),
    # Stored data
    V("Cookie", action=CookieAction, domain=STR, name=STR, value=Opt(STR)),
    V("VaultQuery", domain=STR),
    V("SearchBookmarks", query=STR),
    V("AddBookmark", url=STR, title=STR, folder_id=Opt(STR)),
    V("SearchHistory", query=STR, limit=U32),
    V("StartDownload", url=STR, filename=Opt(STR)),
    V("ListDownloads"),
    V("WebSearch", query=STR),
    # Browser
    V("GetBrowserInfo"),
    V("Extension", name=STR, payload=BYTES),
    # Foreman
    V("GetForemanStatus"),
    V("ForemanQuery", aspect=STR),
    V("ForemanModify", target=STR, action=ForemanActionWire, params=Map(STR, STR), source=STR),
    # The handshake that proves the token without sending it, and numbered commands
    V("HelloChallenge", client_name=STR, protocol_version=U32, client_nonce=BYTES, capabilities=Vec(STR)),
    V("HelloProof", proof=BYTES, client_key=Opt(BYTES)),
    V("Enveloped", id=U64, command=_CommandAgain),
)
_CommandAgain.inner = McpCommand

_ResponseAgain = Named("Box<McpResponse>")
McpResponse = Enum(
    "McpResponse",
    V("Welcome", server_name=STR, protocol_version=U32, capabilities=Vec(STR)),
    V("NavigationComplete", url=STR, title=STR, status_code=U16, load_time_ms=U64),
    V("PageContent", url=STR, title=STR, text_content=STR, html_snippet=Opt(STR), trust_level=U8),
    V("PageTree", tree=Named("Box<ElementInfo>", ElementInfo), depth=U32, filter=STR),
    V("TextContent", text=STR, selector=Opt(STR)),
    V("ElementMatches", query=STR, matches=Vec(ElementInfo)),
    V("ScreenshotData", image_bytes=BYTES, format=ImageFormat, width=U32, height=U32),
    V("ClickResult", success=BOOL, element_info=Opt(STR)),
    V("TypeResult", success=BOOL),
    V("KeyResult", success=BOOL, key=STR),
    V("ScrollResult", scroll_y=F32, max_scroll=F32, note=Opt(STR)),
    V("FormInputResult", success=BOOL, element_ref=STR),
    V("ScriptResult", output=STR, error=Opt(STR), console=Vec(STR)),
    V("SecurityStatus", url=STR, trust_level=U8, trust_description=STR, detection_alerts=USIZE,
      cumulative_score=F32),
    V("TrustLevel", trust_level=U8, trust_description=STR),
    V("DetectionAlerts", alerts=Vec(DetectionAlertWire), total_emitted=U64, cumulative_score=F32),
    V("TabList", tabs=Vec(TabInfo), active_tab_id=Opt(U64)),
    V("BrowserInfo", name=STR, version=STR, engine=STR, features=Vec(STR)),
    V("FindResults", query=STR, match_count=USIZE),
    V("CookieResult", cookies=Vec(CookieWire)),
    V("VaultResult", domain=STR, has_credentials=BOOL, username=Opt(STR)),
    V("OpenFileResult", path=STR, format=STR, viewer=STR),
    V("FileInfo", path=STR, size=U64, format=STR),
    V("LinkResults", links=Vec(LinkWire)),
    V("DownloadList", downloads=Vec(DownloadWire)),
    V("Ok", message=STR),
    V("Error", code=ErrorCode, message=STR),
    V("Pong", seq=U64),
    V("Notification", event_type=NotificationType, payload=BYTES),
    V("ForemanStatus", name=STR, version=STR, features_on=U32, features_off=U32, viewer_count=U32,
      format_count=U32, health=U8, status=STR, changes_this_session=U32, denied=U32,
      theme_name=STR, dark_mode=BOOL),
    V("ForemanQueryResult", aspect=STR, data=STR),
    V("ForemanModifyResult", approved=BOOL, reason=STR, applied=BOOL),
    V("Challenge", server_name=STR, protocol_version=U32, server_nonce=BYTES, instance=BYTES,
      server_proof=BYTES),
    V("Enveloped", id=U64, response=_ResponseAgain),
    V("NavigationResult", url=STR, title=STR, status_code=Opt(U16), load_time_ms=Opt(U64),
      timed_out=BOOL),
)
_ResponseAgain.inner = McpResponse

# ── Proofs of the challenge handshake: src/mcp_handshake.rs ──────────────────

def _mac(token: str, server_nonce: bytes, client_nonce: bytes, port: int, *rest: bytes) -> bytes:
    return hmac.new(token.encode(), b"".join((server_nonce, client_nonce, struct.pack(">H", port), *rest)),
                    hashlib.sha256).digest()


def server_proof(token: str, server_nonce: bytes, client_nonce: bytes, port: int, instance: bytes) -> bytes:
    """What only a listener that knows the token, on the port dialled, can say."""
    return _mac(token, server_nonce, client_nonce, port, instance, b"server")


def client_proof(token: str, server_nonce: bytes, client_nonce: bytes, port: int,
                 masked_key: bytes | None) -> bytes:
    return _mac(token, server_nonce, client_nonce, port, b"client", masked_key or b"")


def mask_client_key(token: str, server_nonce: bytes, client_nonce: bytes, port: int, key: bytes) -> bytes:
    pad = _mac(token, server_nonce, client_nonce, port, b"client-key")
    return bytes(a ^ b for a, b in zip(key, pad, strict=True))


# Every enum and struct above, for the test that compares them with the Rust.
SCHEMA = (McpCommand, McpResponse, MouseButton, ClickTarget, FormValue, ImageFormat, CookieAction,
          ForemanActionWire, ErrorCode, NotificationType, ElementInfo, ElementBounds, DownloadWire,
          LinkWire, DetectionAlertWire, TabInfo, CookieWire)


def encode(kind: Enum, name: str, fields: Any = None) -> bytes:
    """One frame: the magic, then ``kind::name`` with ``fields``."""
    out = bytearray(MAGIC)
    try:
        kind.write(out, (name, {} if fields is None else fields))
    except (TypeError, ValueError, AttributeError, KeyError) as e:
        raise Malformed(f"{kind.rust}::{name} cannot be written: {e}") from None
    return bytes(out)


def decode(kind: Enum, frame: bytes) -> tuple[str, Any]:
    """The ``(name, fields)`` in one frame. Nothing may follow it."""
    if len(frame) < len(MAGIC):
        raise Malformed("frame too short")
    if frame[:len(MAGIC)] != MAGIC:
        raise Malformed("frame does not start with SASY: this is not Sassy Browser's protocol")
    r = _Reader(frame)
    r.pos = len(MAGIC)
    try:
        value = kind.read(r)
    except RecursionError:
        raise Malformed(f"{kind.rust} is nested too deep") from None
    if r.left:
        raise Malformed(f"{r.left} bytes follow a complete {kind.rust}::{value[0]}")
    return value


def encode_command(name: str, /, **fields: Any) -> bytes:
    frame = encode(McpCommand, name, fields)
    if len(frame) > MAX_COMMAND_BYTES:
        raise Malformed(f"{name} is {len(frame)} bytes; the browser takes at most {MAX_COMMAND_BYTES}")
    return frame


def decode_response(frame: bytes) -> tuple[str, Any]:
    return decode(McpResponse, frame)


# ── WebSocket (RFC 6455), client side ────────────────────────────────────────

_CONTINUATION, _TEXT, _BINARY, _CLOSE, _PING, _PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


def loopback_addresses(host: str, port: int) -> list[tuple[int, tuple]]:
    """The addresses ``host`` resolves to, as (family, sockaddr).

    Raises unless every one is a loopback address: the token is sent in the
    clear, and a name that resolves elsewhere would hand it to another machine.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise NotListening(f"the address {host!r} could not be resolved: {e}") from None
    found = []
    for family, _type, _proto, _name, sockaddr in infos:
        if not ipaddress.ip_address(sockaddr[0].split("%")[0]).is_loopback:
            raise WireError(
                f"{host!r} is {sockaddr[0]}, which is not this computer. The connection would cross "
                "the network unencrypted, so it was not made.")
        if (family, sockaddr) not in found:
            found.append((family, sockaddr))
    if not found:
        raise NotListening(f"the address {host!r} could not be resolved")
    return found


def accept_for(key: bytes) -> str:
    """The Sec-WebSocket-Accept a server must answer to this Sec-WebSocket-Key."""
    return base64.b64encode(hashlib.sha1(key + _WS_GUID).digest()).decode("ascii")


def mask(payload: bytes, key: bytes) -> bytes:
    """XOR with the four key bytes, repeated. The same call unmasks."""
    n = len(payload)
    if not n:
        return b""
    pad = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big")


def build_frame(opcode: int, payload: bytes, *, key: bytes | None = None, fin: bool = True) -> bytes:
    """One frame. With ``key`` it is masked, as everything a client sends must be."""
    head = bytearray([(0x80 if fin else 0) | opcode])
    flag = 0x80 if key is not None else 0
    n = len(payload)
    if n < 126:
        head.append(flag | n)
    elif n < 1 << 16:
        head.append(flag | 126)
        head += struct.pack(">H", n)
    else:
        head.append(flag | 127)
        head += struct.pack(">Q", n)
    if key is None:
        return bytes(head) + payload
    return bytes(head) + key + mask(payload, key)


class WebSocket:
    """One client connection carrying binary messages. Not thread-safe: the
    caller holds a lock around each exchange."""

    def __init__(self, host: str, port: int, *, timeout: float = 10.0, allow_remote: bool = False,
                 max_message: int = MAX_MESSAGE_BYTES) -> None:
        self.max_message = max_message
        self._buf = bytearray()
        self._closed = False
        if allow_remote:
            try:
                targets = [(f, a) for f, _t, _p, _n, a in
                           socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
            except (OSError, UnicodeError) as e:
                raise NotListening(f"the address {host!r} could not be resolved: {e}") from None
        else:
            targets = loopback_addresses(host, port)
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        self.sock: socket.socket | None = None
        # The checked address is the one dialled, so the name cannot change in between.
        for family, sockaddr in targets:
            s = socket.socket(family, socket.SOCK_STREAM)
            try:
                s.settimeout(max(0.05, deadline - time.monotonic()))
                s.connect(sockaddr)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.sock = s
                break
            except OSError as e:
                last = e
                s.close()
        if self.sock is None:
            raise NotListening(f"nothing is listening on {host}:{port} ({last})")
        try:
            self._upgrade(host, port, deadline)
        except BaseException:
            self._drop()
            raise

    # -- plumbing --

    def _drop(self) -> None:
        self._closed = True
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass

    def _send(self, data: bytes, deadline: float) -> None:
        if self._closed:
            raise Dropped("the connection is closed")
        try:
            self.sock.settimeout(max(0.05, deadline - time.monotonic()))
            self.sock.sendall(data)
        except OSError as e:
            self._drop()
            raise Dropped(f"the connection ended while sending ({e})") from None

    def _fill(self, deadline: float) -> None:
        if self._closed:
            raise Dropped("the connection is closed")
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        try:
            self.sock.settimeout(left)
            chunk = self.sock.recv(1 << 16)
        except TimeoutError:
            raise
        except OSError as e:
            self._drop()
            raise Dropped(f"the connection ended ({e})") from None
        if not chunk:
            self._drop()
            raise Dropped("the other side closed the connection")
        self._buf += chunk

    def _read(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            self._fill(deadline)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _upgrade(self, host: str, port: int, deadline: float) -> None:
        key = base64.b64encode(os.urandom(16))
        name = f"[{host}]" if ":" in host else host
        # No Origin header: the browser takes one as the mark of a web page
        # and answers 403.
        self._send(b"GET / HTTP/1.1\r\nHost: " + f"{name}:{port}".encode("ascii", "replace")
                   + b"\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: " + key
                   + b"\r\nSec-WebSocket-Version: 13\r\n\r\n", deadline)
        try:
            while (end := self._buf.find(b"\r\n\r\n")) < 0:
                if len(self._buf) > _HANDSHAKE_MAX:
                    raise NotListening(f"{host}:{port} answered, but not as a WebSocket server")
                self._fill(deadline)
        except TimeoutError:
            raise NotListening(f"{host}:{port} accepted the connection and then said nothing") from None
        except Dropped:
            raise NotListening(f"{host}:{port} closed the connection during the handshake") from None
        head = bytes(self._buf[:end]).decode("latin-1").split("\r\n")
        del self._buf[:end + 4]
        status = head[0].split(" ", 2)
        if len(status) < 2 or not status[0].startswith("HTTP/1.1"):
            raise NotListening(f"{host}:{port} answered, but not as a WebSocket server")
        if status[1] != "101":
            raise NotListening(f"{host}:{port} refused the WebSocket upgrade (HTTP {status[1][:3]})")
        headers = {}
        for line in head[1:]:
            k, sep, v = line.partition(":")
            if sep:
                headers[k.strip().lower()] = v.strip()
        if (headers.get("upgrade", "").lower() != "websocket"
                or "upgrade" not in headers.get("connection", "").lower()
                or headers.get("sec-websocket-accept") != accept_for(key)):
            raise NotListening(f"{host}:{port} did not complete the WebSocket handshake correctly")

    # -- messages --

    def send(self, payload: bytes, *, timeout: float = 10.0, opcode: int = _BINARY) -> None:
        self._send(build_frame(opcode, payload, key=os.urandom(4)), time.monotonic() + timeout)

    def pending(self) -> bool:
        """True when bytes are waiting, or the other side has gone (the next
        recv then says so). Never blocks."""
        if self._buf or self._closed:
            return True
        try:
            readable, _, _ = select.select([self.sock], [], [], 0)
        except (OSError, ValueError):
            return True
        return bool(readable)

    def recv(self, *, timeout: float = 30.0) -> bytes:
        """The next binary message, fragments joined. Pings are answered,
        text messages are skipped. Raises Dropped when the connection ends
        and TimeoutError when nothing complete arrives in time."""
        deadline = time.monotonic() + timeout
        parts: list[bytes] = []
        total = 0
        kind: int | None = None
        while True:
            b0, b1 = self._read(2, deadline)
            fin, opcode, n = bool(b0 & 0x80), b0 & 0x0F, b1 & 0x7F
            if b0 & 0x70:
                self._fail("a frame used an extension that was never agreed")
            if b1 & 0x80:
                self._fail("the server sent a masked frame")
            if n == 126:
                (n,) = struct.unpack(">H", self._read(2, deadline))
            elif n == 127:
                (n,) = struct.unpack(">Q", self._read(8, deadline))
            if opcode >= 0x8:
                if not fin or n > 125:
                    self._fail("a control frame was fragmented or too long")
                body = self._read(n, deadline)
                if opcode == _PING:
                    self._send(build_frame(_PONG, body, key=os.urandom(4)), deadline)
                elif opcode == _CLOSE:
                    try:
                        self._send(build_frame(_CLOSE, body[:2], key=os.urandom(4)), deadline)
                    except Dropped:
                        pass
                    self._drop()
                    raise Dropped("the other side closed the connection")
                elif opcode != _PONG:
                    self._fail(f"unknown control frame {opcode:#x}")
                continue
            if opcode == _CONTINUATION:
                if kind is None:
                    self._fail("a continuation frame came with nothing to continue")
            elif opcode in (_TEXT, _BINARY):
                if kind is not None:
                    self._fail("a new message began inside another")
                kind = opcode
            else:
                self._fail(f"unknown frame type {opcode:#x}")
            total += n
            if total > self.max_message:
                self._fail(f"a message of more than {self.max_message} bytes was refused", Malformed)
            parts.append(self._read(n, deadline))
            if fin:
                if kind == _BINARY:
                    return b"".join(parts)
                parts, total, kind = [], 0, None  # text: not part of this protocol

    def _fail(self, why: str, error: type[WireError] = Malformed) -> None:
        """Past this point the byte stream cannot be trusted: close it."""
        self._drop()
        raise error(why)

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._send(build_frame(_CLOSE, struct.pack(">H", 1000), key=os.urandom(4)),
                       time.monotonic() + 2)
        except WireError:
            pass
        self._drop()
