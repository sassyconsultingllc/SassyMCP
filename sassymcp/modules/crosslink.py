# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Crosslink - Cross-session communication for SassyMCP.

Enables different MCP client sessions (Claude Desktop, Cursor, Windsurf,
Cline, Grok, mobile, web — anything that connects to a SassyMCP server)
to communicate through a shared local message queue backed by SQLite.

Architecture:
  - SQLite DB at $SASSYMCP_HOME/crosslink.db (default ~/.sassymcp/crosslink.db)
  - HTTP API on configurable bind address (default 0.0.0.0:9377 for LAN access)
  - Optional token auth via SASSYMCP_CROSSLINK_TOKEN env var or token param
  - Messages have sender, channel, payload, timestamp
  - Sessions register with ID/name/platform
  - Read tracking per-session

For dual-instance setups (local + remote on the same machine), give each
instance its own SASSYMCP_HOME so they get separate DBs, AND override
DEFAULT_PORT via the sassy_crosslink_register port arg.
"""

import hmac
import ipaddress
import json
import logging
import os
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from sassymcp._db import open_db
from sassymcp._names import InvalidNameError, is_valid_name, validate_name
from sassymcp._paths import CROSSLINK_DB as DB_PATH

DEFAULT_PORT = 9377


def _register_hooks():
    from sassymcp.modules._hooks import register_hook
    register_hook(
        name="crosslink",
        module="crosslink",
        description="Cross-session/cross-client messaging — hand off work between Claude Desktop, Cursor, Windsurf, mobile, etc.",
        triggers=[
            "hand off", "handoff", "continue in", "switch to", "pick up where",
            "send to my other", "tell my", "leave a message for", "task-handoff",
            "from my desktop", "from my phone", "across sessions", "between clients",
        ],
        instructions="""
## Crosslink Playbook — when to bridge sessions

Use this when the user wants their work to follow them across MCP clients
(Claude Desktop ↔ Cursor ↔ Windsurf ↔ Continue ↔ mobile) or when they
explicitly say "continue this on my [other client]".

### Send a handoff
1. `sassy_crosslink_register session_id="<id>" name="claude-desktop" platform="windows"` — register the SOURCE session if not already registered.
2. `sassy_crosslink_send payload="<json with task, status, next_steps>" channel="task-handoff"` — channel name is conventionally `task-handoff` for resume-on-other-client; use `default` for chat-style messages.

### Pick up a handoff (THIS IS THE FIRST THING TO DO ON SESSION START if SaS workflow is loaded)
1. `sassy_crosslink_recv channel="task-handoff" unread_only=True limit=5`
2. If a handoff exists, parse the JSON payload and execute its `next_steps` immediately. Don't ask the user "what were we working on" — the handoff IS the answer.

### Discover other live sessions
`sassy_crosslink_status` — shows registered sessions, message counts per channel, server status.

### When NOT to use
- For state that only matters within ONE session — use sassy_state_set instead.
- For long-term knowledge — use sassy_memory_remember (memory module).
- For pure logging — use audit (sassy_audit_log).

Crosslink is for inter-session SIGNALS, not bulk data transfer.
""",
    )

try:
    _register_hooks()
except Exception:
    pass
_server_thread = None
_server_instance = None
_auth_token = None  # Set when server starts

# Only the crosslink web UI origin is ever reflected in ACAO. A literal
# "null" origin would let sandboxed/file:// pages read the message queue,
# so disallowed origins get NO Access-Control-Allow-Origin header at all.
_ALLOWED_ORIGINS = frozenset({"http://localhost:9377", "http://127.0.0.1:9377"})


def _timing_safe_eq(a: str, b: str) -> bool:
    """hmac.compare_digest over UTF-8 bytes (never raises on str input)."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


logger = logging.getLogger("sassymcp.crosslink")


# Loopback origins allowed to reach the crosslink API when NO token is
# configured (see _check_auth). The whole 127/8 block counts as loopback;
# a literal "null" origin is deliberately NOT allowed — sandboxed/file://
# attacker pages send Origin: null, and admitting it would re-open the
# no-cors queue-write the null-ACAO fix just closed.
_LOOPBACK_ORIGIN_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_loopback_origin(origin: str) -> bool:
    """True if an Origin header's host is a loopback address."""
    try:
        host = (urlparse(origin).hostname or "").lower()
    except Exception:
        return False
    if host in _LOOPBACK_ORIGIN_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _ensure_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, channel TEXT DEFAULT 'default', payload TEXT NOT NULL, created_at TEXT NOT NULL, read_by TEXT DEFAULT '', ttl_seconds INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, name TEXT, platform TEXT, last_seen TEXT, created_at TEXT)")
    # Expire old messages with TTL > 0
    conn.execute("DELETE FROM messages WHERE ttl_seconds > 0 AND datetime(created_at, '+' || ttl_seconds || ' seconds') < datetime('now')")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_chan ON messages(channel)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_ts ON messages(created_at)")
    conn.commit(); conn.close()


# Per-message ceiling for crosslink payloads. SQLite happily stores
# megabytes, but a malicious sender (or buggy caller in a loop) can
# fill the DB to GBs before we notice. 256 KiB is large enough for
# real handoff payloads (task descriptions, file lists, JSON state
# blobs) and small enough that a flood is bounded.
_MAX_PAYLOAD_BYTES = 256 * 1024
# Channel/session-id are tiny strings; cap them to stop a caller from
# stuffing the index columns with multi-MB junk.
_MAX_SHORT_BYTES = 256


def _post_message(sid, channel, payload, ttl_seconds=0):
    _ensure_db()
    sid_s = str(sid) if sid is not None else ""
    channel_s = str(channel) if channel is not None else ""
    payload_s = payload if isinstance(payload, str) else json.dumps(payload, default=str)
    # Allowlist, not a length cap: channel names are spliced into launch
    # lines and env vars downstream (offline handoff, hermes_node), and
    # "joint\n$(calc)" got persisted when only length was checked.
    validate_name(sid_s, "session_id")
    validate_name(channel_s, "channel")
    if len(payload_s.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"crosslink payload exceeds {_MAX_PAYLOAD_BYTES} bytes "
            f"(got {len(payload_s.encode('utf-8'))}). Split into multiple "
            "messages or use sassy_state_set for bulk state."
        )
    now = datetime.now(UTC).isoformat()
    conn = open_db(DB_PATH)
    cur = conn.execute("INSERT INTO messages (session_id,channel,payload,created_at,ttl_seconds) VALUES (?,?,?,?,?)", (sid_s, channel_s, payload_s, now, ttl_seconds))
    mid = cur.lastrowid; conn.commit(); conn.close()
    return {"id": mid, "session_id": sid_s, "channel": channel_s, "created_at": now, "ttl_seconds": ttl_seconds}


def _read_messages(sid, channel="default", limit=20, unread_only=True, since=""):
    validate_name(sid, "session_id")
    validate_name(channel, "channel")
    _ensure_db()
    conn = open_db(DB_PATH); conn.row_factory = sqlite3.Row
    q, p = "SELECT * FROM messages WHERE channel=?", [channel]
    if unread_only:
        # Exact membership in the comma-separated read_by list. The old
        # LIKE '%sid%' test treated session "a" as having read anything
        # session "ab" had read.
        escaped_sid = sid.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        q += " AND (',' || COALESCE(read_by, '') || ',') NOT LIKE ? ESCAPE '\\'"
        p.append(f"%,{escaped_sid},%")
    if since: q += " AND created_at>?"; p.append(since)
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 20
    q += " ORDER BY created_at DESC LIMIT ?"; p.append(limit)
    rows = conn.execute(q, p).fetchall(); msgs = [dict(r) for r in rows]
    # One atomic statement per row: the append is computed from the row's
    # CURRENT read_by inside SQLite. Writing back a value derived from the
    # SELECT above lost the other reader's mark when two sessions read the
    # same message concurrently.
    read_mark = f"%,{sid.replace(chr(92), chr(92) * 2).replace('%', chr(92) + '%').replace('_', chr(92) + '_')},%"
    for m in msgs:
        conn.execute(
            "UPDATE messages SET read_by = CASE WHEN COALESCE(read_by, '') = '' "
            "THEN ? ELSE read_by || ',' || ? END "
            "WHERE id=? AND (',' || COALESCE(read_by, '') || ',') NOT LIKE ? ESCAPE '\\'",
            (sid, sid, m["id"], read_mark),
        )
    conn.commit(); conn.close()
    return msgs


def _register_session(sid, name="", platform=""):
    validate_name(sid, "session_id")
    _ensure_db()
    now = datetime.now(UTC).isoformat()
    conn = open_db(DB_PATH)
    conn.execute("INSERT INTO sessions (session_id,name,platform,last_seen,created_at) VALUES (?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET last_seen=?,name=COALESCE(?,name)", (sid, name, platform, now, now, now, name or None))
    conn.commit(); conn.close()
    return {"session_id": sid, "name": name, "platform": platform, "last_seen": now}


def _list_sessions():
    _ensure_db()
    conn = open_db(DB_PATH); conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM sessions ORDER BY last_seen DESC").fetchall()
    conn.close(); return [dict(r) for r in rows]


class _Server(ThreadingHTTPServer):
    """One thread per connection, so a client that connects and sends nothing
    cannot stall every other request behind it. Threads are daemons: they
    never keep the process alive at shutdown."""
    daemon_threads = True
    allow_reuse_address = True


# Serialises start/stop: both are check-then-act on the module globals.
_server_lock = threading.Lock()


class _Handler(BaseHTTPRequestHandler):
    # Socket timeout for each connection (StreamRequestHandler applies it):
    # an idle or stalled peer is dropped instead of holding a thread forever.
    timeout = 10

    def log_message(self, *a): pass

    def _check_auth(self) -> bool:
        # Auth precedence: the Authorization header is checked FIRST and is
        # the preferred channel. ?token= is kept only for backward
        # compatibility (clients that cannot set headers); its use is logged
        # as a deprecation warning because query strings end up in server
        # logs, browser history and referers.
        #
        # When NO token is configured the API is unauthenticated, so apply
        # an Origin check instead: a non-loopback Origin means a web page is
        # driving the queue — refuse it. Missing/empty Origin is allowed so
        # legitimate local clients (curl, scripts, no-cors form writes
        # without an Origin header) keep working.
        self._deny_detail = ""
        if not _auth_token:
            # DNS rebinding: a page on evil.example can re-point its own name
            # at 127.0.0.1 and then make SAME-origin requests (no Origin header
            # on GET). The Host header still says evil.example, so require a
            # loopback Host whenever the API runs without a token.
            host = (self.headers.get("Host", "") or "").rsplit(":", 1)[0].strip("[]").lower()
            if host not in ("127.0.0.1", "localhost", "::1"):
                self._deny_detail = "Non-loopback Host refused (no token configured)."
                return False
            origin = self.headers.get("Origin", "")
            if origin and not _is_loopback_origin(origin):
                self._deny_detail = (
                    "Cross-origin request from a non-loopback Origin refused. "
                    "Set SASSYMCP_CROSSLINK_TOKEN to allow browser access."
                )
                return False
            return True
        auth = self.headers.get("Authorization", "")
        if _timing_safe_eq(auth, f"Bearer {_auth_token}"):
            return True
        qs = parse_qs(urlparse(self.path).query)
        presented = qs.get("token", [None])[0]
        if presented is not None and _timing_safe_eq(presented, _auth_token):
            logger.warning(
                "crosslink: token accepted via deprecated ?token= query "
                "param — switch to the Authorization: Bearer header"
            )
            return True
        return False

    def _json(self, data, status=200):
        origin = self.headers.get("Origin", "")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        # Never emit a literal "null" origin: disallowed origins get no
        # ACAO header at all, so sandboxed/file:// pages cannot read us.
        if origin in _ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.end_headers(); self.wfile.write(json.dumps(data).encode())

    def _unauthorized(self, detail: str = ""):
        msg = detail or "Unauthorized. Use Authorization: Bearer <token> header or ?token= query param."
        self._json({"error": msg}, 401)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        self.send_response(200)
        if origin in _ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
        for h, v in [("Access-Control-Allow-Methods","GET,POST,OPTIONS"),("Access-Control-Allow-Headers","Content-Type,Authorization")]: self.send_header(h, v)
        self.end_headers()

    def do_GET(self):
        if not self._check_auth(): self._unauthorized(self._deny_detail); return
        p = urlparse(self.path); qs = parse_qs(p.query)
        try:
            self._route_get(p, qs)
        except InvalidNameError as e:
            self._json({"error": str(e)}, 400)

    def _route_get(self, p, qs):
        if p.path == "/health": self._json({"status": "ok", "service": "sassymcp-crosslink", "auth_enabled": _auth_token is not None})
        elif p.path == "/sessions": self._json({"sessions": _list_sessions()})
        elif p.path == "/messages":
            self._json({"messages": _read_messages(qs.get("session_id",["anon"])[0], qs.get("channel",["default"])[0], qs.get("limit",["20"])[0], qs.get("unread",["true"])[0]=="true", qs.get("since",[""])[0])})
        else: self._json({"error": "Not found"}, 404)

    def do_POST(self):
        if not self._check_auth(): self._unauthorized(self._deny_detail); return
        p = urlparse(self.path)
        try:
            content_len = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            self._json({"error": "invalid Content-Length"}, 400)
            return
        if content_len > 1_048_576:  # 1MB max
            self._json({"error": "payload too large"}, 413)
            return
        try:
            body = json.loads(self.rfile.read(content_len)) if content_len > 0 else {}
        except (json.JSONDecodeError, ValueError):
            body = {}
        if not isinstance(body, dict):
            # Valid JSON that is not an object ([1], "x", 5) has no fields.
            self._json({"error": "request body must be a JSON object"}, 400)
            return
        try:
            if p.path == "/messages":
                if not body.get("payload"): self._json({"error": "payload required"}, 400); return
                self._json(_post_message(body.get("session_id","anon"), body.get("channel","default"), body["payload"]), 201)
            elif p.path == "/sessions": self._json(_register_session(body.get("session_id",uuid.uuid4().hex[:8]), body.get("name",""), body.get("platform","")), 201)
            else: self._json({"error": "Not found"}, 404)
        except InvalidNameError as e:
            self._json({"error": str(e)}, 400)


def _bound_port() -> int | None:
    """Port the HTTP API is actually listening on, or None when stopped."""
    instance = _server_instance
    return instance.server_address[1] if instance is not None else None


def register(server):

    @server.tool()
    def sassy_crosslink_start(port: int = DEFAULT_PORT, bind: str = "", token: str = "") -> dict[str, Any]:
        """Start the Crosslink HTTP API for LAN-accessible cross-device messaging.

        bind: '0.0.0.0' for LAN access (default), '127.0.0.1' for localhost only.
        token: auth token required for all requests. If empty, checks SASSYMCP_CROSSLINK_TOKEN
               env var. If both empty, runs without auth (localhost use only recommended).
        Endpoints: GET /health, GET/POST /sessions, GET/POST /messages.
        Auth: Authorization: Bearer <token> header or ?token=<token> query param.
        """
        with _server_lock:
            return _start_locked(port, bind, token)

    def _start_locked(port: int, bind: str, token: str) -> dict[str, Any]:
        global _server_thread, _server_instance, _auth_token
        if _server_instance is not None:
            return {"status": "already_running", "port": _server_instance.server_address[1]}

        _auth_token = token or os.environ.get("SASSYMCP_CROSSLINK_TOKEN", "") or None
        # Default to localhost when no auth — don't expose unauthenticated on LAN
        if not bind:
            bind = "0.0.0.0" if _auth_token else "127.0.0.1"  # nosec B104 - only with a token
        if not _auth_token and bind not in ("127.0.0.1", "localhost", "::1"):
            _auth_token = None
            return {
                "error": f"Refusing to bind {bind} without a token: the queue would be readable and writable by anyone on the network. "
                "Pass token=... or set SASSYMCP_CROSSLINK_TOKEN.",
            }
        if _auth_token and len(_auth_token) < 16:
            _auth_token = None
            return {"error": "Crosslink token must be at least 16 characters."}
        _ensure_db()

        try:
            _server_instance = _Server((bind, port), _Handler)
            _server_thread = threading.Thread(target=_server_instance.serve_forever, daemon=True)
            _server_thread.start()
            # The port actually bound: port=0 asks the OS to pick one.
            port = _server_instance.server_address[1]

            # Get LAN IP for convenience
            import socket
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                lan_ip = s.getsockname()[0]
                s.close()
            except Exception:
                lan_ip = bind

            return {
                "status": "started",
                "bind": bind,
                "port": port,
                "lan_url": f"http://{lan_ip}:{port}",
                "localhost_url": f"http://127.0.0.1:{port}",
                "auth_enabled": _auth_token is not None,
                "db": str(DB_PATH),
            }
        except Exception as e:
            _server_instance = None
            return {"error": str(e)}

    @server.tool()
    def sassy_crosslink_stop() -> dict[str, Any]:
        """Stop the Crosslink HTTP API server."""
        global _server_thread, _server_instance, _auth_token
        with _server_lock:
            if _server_instance is None: return {"status": "not_running"}
            instance, thread = _server_instance, _server_thread
            _server_instance = None; _server_thread = None; _auth_token = None
            instance.shutdown()
            # shutdown() only stops serve_forever(); the listening socket
            # stays bound (and the port unusable) until server_close().
            instance.server_close()
            if thread is not None:
                thread.join(timeout=5)
            return {"status": "stopped"}

    @server.tool()
    def sassy_crosslink_send(payload: str, channel: str = "default", session_id: str = "", ttl_seconds: int = 0) -> dict[str, Any]:
        """Send a message to the crosslink queue.

        payload: message content
        channel: topic/channel name
        session_id: sender ID, stored verbatim as the message's session_id.
                    Must match ^[a-z0-9][a-z0-9_-]{0,63}$. A random
                    "sassymcp-xxxxxx" id is generated ONLY when this is empty;
                    an invalid id is refused, never replaced.
        ttl_seconds: auto-expire after N seconds (0 = never expire)
        """
        if not session_id: session_id = f"sassymcp-{uuid.uuid4().hex[:6]}"
        validate_name(session_id, "session_id")
        validate_name(channel, "channel")
        return _post_message(session_id, channel, payload, ttl_seconds)

    @server.tool()
    def sassy_crosslink_recv(session_id: str = "sassymcp", channel: str = "default", limit: int = 20, unread_only: bool = True) -> dict[str, Any]:
        """Read messages from the crosslink queue. Marks them as read for this session."""
        msgs = _read_messages(session_id, channel, limit, unread_only)
        return {"messages": msgs, "count": len(msgs)}

    @server.tool()
    def sassy_crosslink_status() -> dict[str, Any]:
        """Check crosslink status: server running, sessions, message counts, channels."""
        _ensure_db()
        conn = open_db(DB_PATH)
        total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        channels = [r[0] for r in conn.execute("SELECT DISTINCT channel FROM messages").fetchall()]
        conn.close()
        return {"server_running": _server_instance is not None, "port": _bound_port(), "db": str(DB_PATH), "total_messages": total, "channels": channels, "sessions": _list_sessions()}

    @server.tool()
    def sassy_crosslink_register(session_id: str = "", name: str = "", platform: str = "") -> dict[str, Any]:
        """Register a session. session_id auto-generated if empty. name/platform for identification."""
        if not session_id: session_id = f"session-{uuid.uuid4().hex[:8]}"
        return _register_session(session_id, name, platform)

    @server.tool()
    def sassy_crosslink_broadcast(payload: str, session_id: str = "sassymcp") -> dict[str, Any]:
        """Broadcast a message to ALL known channels.

        Channels persisted before name validation existed (e.g. one holding a
        newline) are skipped and reported, not posted to.
        """
        validate_name(session_id, "session_id")
        _ensure_db()
        conn = open_db(DB_PATH)
        channels = [r[0] for r in conn.execute("SELECT DISTINCT channel FROM messages").fetchall()]
        conn.close()
        if not channels: channels = ["default"]
        skipped = [ch for ch in channels if not is_valid_name(ch)]
        channels = [ch for ch in channels if is_valid_name(ch)]
        results = [_post_message(session_id, ch, payload) for ch in channels]
        return {"broadcast_to": channels, "skipped_invalid_channels": skipped, "results": results}
