# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""server.py: refusals that must refuse, open-bind exit, fatal audit
wiring, argument redaction, and stdio pipe isolation.

Run: pytest tests/test_fix_core_server.py
"""
import asyncio
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from mcp.server.fastmcp.exceptions import ToolError

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def wrapped(monkeypatch):
    """An audit_tool-wrapped tool plus the audit entries it produced."""
    from sassymcp import server

    entries = []
    calls = []

    def log_tool_call(tool_name, args, elapsed_ms=0, error=None):
        entries.append({"tool": tool_name, "args": args, "error": error})

    async def sassy_probe(**kwargs):
        calls.append(kwargs)
        return "ran"

    monkeypatch.setattr(server, "_get_audit_logger", lambda: log_tool_call)
    monkeypatch.setattr(server, "get_group_for_tool", lambda name: "shell")
    monkeypatch.setattr(server, "_rate_limiter", None)
    monkeypatch.setattr(server, "_touch_peer_from_ctx", lambda: None)
    monkeypatch.setenv("SASSYMCP_OFFLINE_GATE", "off")
    return server, server.audit_tool(sassy_probe), calls, entries


# ── 1. a refusal must stop the call ──────────────────────────────────
def test_offline_gate_refusal_is_not_swallowed(wrapped, monkeypatch):
    server, tool, calls, entries = wrapped
    from sassymcp import _netstate

    monkeypatch.setattr(_netstate, "gate", lambda *a, **k: {"error": "offline", "tool": "sassy_probe"})
    with pytest.raises(ToolError) as exc:
        asyncio.run(tool())
    assert json.loads(str(exc.value))["error"] == "offline"
    assert calls == [], "the tool body ran after the gate refused it"
    assert [e["error"] for e in entries] == ["refused: offline gate: offline"]


def test_offline_gate_failure_still_falls_through(wrapped, monkeypatch):
    server, tool, calls, _entries = wrapped
    from sassymcp import _netstate

    def boom(*a, **k):
        raise RuntimeError("probe broke")

    monkeypatch.setattr(_netstate, "gate", boom)
    assert asyncio.run(tool()) == "ran"


class _Limiter:
    def __init__(self, result):
        self.result = result
        self.released = 0

    async def acquire(self, group):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def release(self, group):
        self.released += 1


def test_rate_limit_refusal_is_not_swallowed(wrapped, monkeypatch):
    server, tool, calls, entries = wrapped
    monkeypatch.delenv("SASSYMCP_STRICT_RATE_LIMIT", raising=False)
    monkeypatch.setattr(server, "_rate_limiter", _Limiter(False))
    with pytest.raises(ToolError) as exc:
        asyncio.run(tool())
    assert json.loads(str(exc.value))["error"] == "Rate limited (group: shell)"
    assert calls == [], "the tool body ran after the rate limiter refused it"
    assert len(entries) == 1 and "rate limit hit" in entries[0]["error"]


def test_strict_limiter_error_refuses_once_with_the_right_hint(wrapped, monkeypatch):
    server, tool, calls, entries = wrapped
    monkeypatch.setenv("SASSYMCP_STRICT_RATE_LIMIT", "1")
    monkeypatch.setattr(server, "_rate_limiter", _Limiter(RuntimeError("limiter down")))
    with pytest.raises(ToolError) as exc:
        asyncio.run(tool())
    payload = json.loads(str(exc.value))
    assert "fails closed" in payload["retry_hint"]
    assert calls == []
    assert len(entries) == 1, "a refusal is audited once"
    # A real over-capacity refusal in strict mode keeps its own hint.
    entries.clear()
    monkeypatch.setattr(server, "_rate_limiter", _Limiter(False))
    with pytest.raises(ToolError) as exc:
        asyncio.run(tool())
    assert "at capacity" in json.loads(str(exc.value))["retry_hint"]
    assert len(entries) == 1


def test_limiter_error_outside_strict_mode_lets_the_call_through(wrapped, monkeypatch):
    server, tool, calls, _entries = wrapped
    monkeypatch.delenv("SASSYMCP_STRICT_RATE_LIMIT", raising=False)
    monkeypatch.setattr(server, "_rate_limiter", _Limiter(RuntimeError("limiter down")))
    assert asyncio.run(tool()) == "ran"


# ── 12. redaction of logged arguments ────────────────────────────────
def test_arguments_are_redacted_by_name_sibling_header_and_shape(wrapped):
    _server, tool, _calls, entries = wrapped
    asyncio.run(tool(
        name="GITHUB_PAT", value="s3cr3t-value",
        headers='{"Authorization": "Bearer abc.def", "Accept": "text/html"}',
        url="https://bob:hunter2@example.com/x",
        db_pass="pw1", userPwd="pw2", authCookie="c=1", dsn="postgres://x",
        path="/tmp/pattern/compat", pattern="p", key_path="HKCU\\Software", author="me",
    ))
    args = entries[-1]["args"]
    logged = json.dumps(args)
    for secret in ("s3cr3t-value", "abc.def", "hunter2", "pw1", "pw2", "c=1", "postgres://x"):
        assert secret not in logged, secret
    assert "text/html" in logged and "bob:" in logged
    # ordinary names are not redacted
    assert args["path"] == "/tmp/pattern/compat" and args["pattern"] == "p"
    assert args["key_path"] == "HKCU\\Software" and args["author"] == "me"
    assert args["name"] == "GITHUB_PAT"


def test_header_dict_values_are_redacted():
    from sassymcp.modules.audit import redact_args

    out = redact_args({"headers": {"Cookie": "a=b", "X-API-Key": "k1", "Proxy-Authorization": "Basic x", "Accept": "a"}})
    assert out["headers"] == {
        "Cookie": "***REDACTED***", "X-API-Key": "***REDACTED***",
        "Proxy-Authorization": "***REDACTED***", "Accept": "a",
    }


# ── 15. no wrapper, no server ────────────────────────────────────────
def test_audit_wiring_failure_is_fatal(monkeypatch):
    from sassymcp import server

    def boom(fn):
        raise RuntimeError("validation exploded")

    class _Tool:
        def fn(self):
            return None

    monkeypatch.setattr(server, "validate_tool", boom)
    monkeypatch.setattr(server.mcp._tool_manager, "_tools", {"t": _Tool()})
    with pytest.raises(RuntimeError, match="audit middleware"):
        server._wrap_all_tools()


# ── 11. no token + non-loopback bind ─────────────────────────────────
def test_open_bind_without_token_exits(monkeypatch):
    from sassymcp import server

    monkeypatch.delenv("SASSYMCP_NO_AUTH", raising=False)
    with pytest.raises(SystemExit) as exc:
        server._refuse_open_bind("0.0.0.0", None)
    assert "refusing to start" in str(exc.value)
    # Loopback, an active token, or an explicit opt-out all start.
    server._refuse_open_bind("127.0.0.1", None)
    server._refuse_open_bind("0.0.0.0", "a-token")
    monkeypatch.setenv("SASSYMCP_NO_AUTH", "1")
    server._refuse_open_bind("0.0.0.0", None)


def test_server_with_unwritable_home_refuses_non_loopback_bind(tmp_path):
    # A home directory under a regular file can never be created, on any
    # OS and for any user, so the token bootstrap fails.
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith("SASSYMCP_")}
    env.update(SASSYMCP_HOME=str(blocker / "home"), SASSYMCP_NO_UPDATE_CHECK="1")
    proc = subprocess.run(
        [sys.executable, "-m", "sassymcp.server", "--http", "--host", "0.0.0.0", "--port", "39117"],
        cwd=REPO, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode != 0
    assert "refusing to start" in proc.stderr


# ── 16. stdio: children never get the JSON-RPC pipe ──────────────────
class _StdioClient:
    def __init__(self, proc):
        self.proc = proc
        self.seen = {}

    def send(self, obj):
        self.proc.stdin.write((json.dumps(obj) + "\n").encode())
        self.proc.stdin.flush()

    def recv(self, msg_id, timeout=90):
        deadline = time.time() + timeout
        while msg_id not in self.seen:
            assert time.time() < deadline, f"no answer to request {msg_id}"
            ready, _, _ = select.select([self.proc.stdout], [], [], 1)
            if not ready:
                continue
            line = self.proc.stdout.readline()
            assert line, "server closed stdout"
            msg = json.loads(line)  # anything that is not JSON-RPC fails here
            if "id" in msg:
                self.seen[msg["id"]] = msg
        return self.seen[msg_id]


@pytest.mark.skipif(sys.platform == "win32", reason="stdio pipe isolation is POSIX-only")
def test_stdio_children_do_not_inherit_the_protocol_pipe(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SASSYMCP_")}
    env.update(SASSYMCP_HOME=str(tmp_path), SASSYMCP_NO_UPDATE_CHECK="1",
               SASSYMCP_OFFLINE_GATE="off")
    proc = subprocess.Popen(
        [sys.executable, "-m", "sassymcp.server", "--stdio"],
        cwd=REPO, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    client = _StdioClient(proc)
    try:
        client.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"}}})
        assert client.recv(1)["result"]["serverInfo"]
        client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        fd_dir = Path(f"/proc/{proc.pid}/fd")
        if fd_dir.is_dir():
            # What every child inherits as stdin / stdout.
            assert os.readlink(fd_dir / "0") == os.devnull
            assert os.readlink(fd_dir / "1") == os.readlink(fd_dir / "2")

        # A child that reads stdin to EOF and writes to stdout, then the
        # request that child would have swallowed.
        client.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "sassy_shell", "arguments": {
                "command": "cat; echo CHILD_WROTE_STDOUT; readlink /proc/$PPID/fd/0",
                "shell": "sh", "timeout_seconds": 20}}})
        client.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        text = client.recv(2)["result"]["content"][0]["text"]
        assert "CHILD_WROTE_STDOUT" in text
        if fd_dir.is_dir():
            assert os.devnull in text
        assert client.recv(3)["result"] == {}
        client.send({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        assert client.recv(4)["result"]["tools"]
    finally:
        proc.kill()
        proc.wait(timeout=10)
