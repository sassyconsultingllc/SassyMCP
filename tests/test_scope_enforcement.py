# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Token scopes are enforced in the tool wrapper (sassymcp._scopes).

Run: pytest tests/test_scope_enforcement.py
"""
import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp.exceptions import ToolError

from sassymcp import _scopes


def _token(*scopes, client_id="laptop"):
    return AccessToken(token="id", client_id=client_id, scopes=list(scopes))


@pytest.fixture
def harness(monkeypatch):
    """Wrap named probe tools; choose the caller's token per test."""
    from sassymcp import server
    from sassymcp.modules import runtime_config

    state = {"token": None, "calls": [], "audit": []}

    def log_tool_call(tool_name, args, elapsed_ms=0, error=None):
        state["audit"].append((tool_name, error))

    monkeypatch.setattr(server, "_get_audit_logger", lambda: log_tool_call)
    monkeypatch.setattr(server, "_rate_limiter", None)
    monkeypatch.setattr(server, "_touch_peer_from_ctx", lambda: None)
    monkeypatch.setattr(server, "_caller_token", lambda: state["token"])
    monkeypatch.setenv("SASSYMCP_OFFLINE_GATE", "off")
    monkeypatch.setitem(runtime_config._config, "auth.enforceScopes", True)

    def make(name):
        async def probe(**kwargs):
            state["calls"].append((name, kwargs))
            return "ran"
        probe.__name__ = name
        return server.audit_tool(probe)

    state["make"] = make
    return state


def _refused(coro):
    with pytest.raises(ToolError) as exc:
        asyncio.run(coro)
    return json.loads(str(exc.value))


# ── the wrapper ──────────────────────────────────────────────────────
def test_read_token_cannot_call_shell(harness):
    harness["token"] = _token("read")
    err = _refused(harness["make"]("sassy_shell")(command="id"))
    assert err["missing_scope"] == "admin"
    assert harness["calls"] == []
    assert harness["audit"] == [("sassy_shell", "refused: token lacks scope 'admin'")]


def test_read_write_token_loses_shell_and_is_told_how_to_fix_it(harness):
    harness["token"] = _token("read", "write", client_id="laptop")
    err = _refused(harness["make"]("sassy_shell")(command="id"))
    assert "'admin'" in err["error"]
    assert "sassymcp generate-token --client-id laptop --scopes read,write,admin" in err["error"]
    assert "auth.enforceScopes" in err["error"]


def test_read_token_cannot_write_but_can_read(harness):
    harness["token"] = _token("read")
    assert _refused(harness["make"]("sassy_write_file")(path="x"))["missing_scope"] == "write"
    assert asyncio.run(harness["make"]("sassy_read_file")(path="x")) == "ran"


def test_write_and_admin_tokens(harness):
    harness["token"] = _token("read", "write")
    assert asyncio.run(harness["make"]("sassy_write_file")(path="x")) == "ran"
    harness["token"] = _token("read", "write", "admin")
    assert asyncio.run(harness["make"]("sassy_shell")(command="id")) == "ran"


def test_no_token_is_the_local_user(harness):
    harness["token"] = None  # stdio, or HTTP with auth off
    assert asyncio.run(harness["make"]("sassy_shell")(command="id")) == "ran"


def test_escape_hatch(harness, monkeypatch):
    from sassymcp.modules import runtime_config

    monkeypatch.setitem(runtime_config._config, "auth.enforceScopes", False)
    harness["token"] = _token("read")
    assert asyncio.run(harness["make"]("sassy_shell")(command="id")) == "ran"


def test_action_dependent_tools(harness):
    harness["token"] = _token("read")
    perm = harness["make"]("sassy_permission")
    assert asyncio.run(perm()) == "ran"
    assert asyncio.run(perm(action="status")) == "ran"
    assert _refused(perm(action="set_mode", mode="bypass"))["missing_scope"] == "admin"
    panel = harness["make"]("sassy_panel")
    assert asyncio.run(panel(action="status")) == "ran"
    for action in ("start", "stop", "rotate"):
        assert _refused(panel(action=action))["missing_scope"] == "admin"
    harness["token"] = _token("read", "write")
    assert _refused(panel(action="Rotate "))["missing_scope"] == "admin"
    assert _refused(perm(action="add_rule"))["missing_scope"] == "admin"


def test_unknown_tool_needs_write(harness):
    harness["token"] = _token("read")
    assert _refused(harness["make"]("sassy_not_annotated")())["missing_scope"] == "write"


# ── how the token reaches the wrapper ────────────────────────────────
def _ctx(request):
    from mcp.server.lowlevel.server import request_ctx
    return request_ctx.set(SimpleNamespace(request=request, session=None))


def test_caller_token_comes_from_the_request_that_carried_the_call():
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.lowlevel.server import request_ctx

    from sassymcp import server

    assert server._caller_token() is None  # no request at all: stdio

    opener = AuthenticatedUser(_token("read", "write", "admin", client_id="opener"))
    caller = AuthenticatedUser(_token("read", client_id="caller"))
    # A stateful HTTP session keeps the opener's contextvar; the request
    # attached to this message is what counts.
    t1 = auth_context_var.set(opener)
    t2 = _ctx(SimpleNamespace(scope={"user": caller}))
    try:
        assert server._caller_token().client_id == "caller"
    finally:
        request_ctx.reset(t2)
        auth_context_var.reset(t1)


def test_request_without_a_token_is_refused_when_auth_is_on(monkeypatch):
    from mcp.server.lowlevel.server import request_ctx

    from sassymcp import server

    t = _ctx(SimpleNamespace(scope={}))
    try:
        monkeypatch.setattr(server.mcp.settings, "auth", object(), raising=False)
        assert server._caller_token().scopes == []
        monkeypatch.setattr(server.mcp.settings, "auth", None, raising=False)
        assert server._caller_token() is None
    finally:
        request_ctx.reset(t)


def test_http_end_to_end_scopes_reach_the_tool(tmp_path, monkeypatch):
    """Real HTTP: bearer token -> SDK auth -> wrapper, two tokens on one app."""
    from mcp.server.auth.settings import AuthSettings
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.testclient import TestClient

    from sassymcp import auth, server
    from sassymcp.modules import runtime_config

    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps({"tokens": [
        {"token": "r" * 32, "client_id": "reader", "scopes": ["read"]},
        {"token": "a" * 32, "client_id": "boss", "scopes": ["read", "write", "admin"]},
        {"token": "o" * 32, "client_id": "old-style"},
    ]}))
    tokens.chmod(0o600)
    monkeypatch.setattr(auth, "_TOKENS_FILE", tokens)
    monkeypatch.setattr(auth, "_check_file_permissions", lambda p: True)
    monkeypatch.delenv("SASSYMCP_AUTH_TOKEN", raising=False)
    monkeypatch.setitem(runtime_config._config, "auth.enforceScopes", True)
    monkeypatch.setattr(server, "_rate_limiter", None)
    monkeypatch.setattr(server, "_get_audit_logger", lambda: None)
    monkeypatch.setenv("SASSYMCP_OFFLINE_GATE", "off")

    app_mcp = FastMCP(
        name="scopes", token_verifier=auth.SassyTokenVerifier(),
        auth=AuthSettings(issuer_url="http://127.0.0.1:1", resource_server_url="http://127.0.0.1:1"),
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        stateless_http=True, json_response=True,
    )
    monkeypatch.setattr(server, "mcp", app_mcp)

    @app_mcp.tool()
    def sassy_shell(command: str) -> str:
        return "ran " + command

    tool = app_mcp._tool_manager._tools["sassy_shell"]
    tool.fn = server.audit_tool(tool.fn)
    tool.is_async = True

    def call(client, bearer):
        r = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {bearer}",
                     "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "sassy_shell", "arguments": {"command": "id"}}},
        )
        assert r.status_code == 200, r.text
        return r.json()["result"]

    with TestClient(app_mcp.streamable_http_app()) as client:
        denied = call(client, "r" * 32)
        assert denied["isError"] is True
        assert "needs the 'admin' scope" in denied["content"][0]["text"]
        ok = call(client, "a" * 32)
        assert not ok.get("isError") and ok["content"][0]["text"] == "ran id"
        # A tokens.json entry with no "scopes" field keeps full access.
        old = call(client, "o" * 32)
        assert not old.get("isError") and old["content"][0]["text"] == "ran id"


# ── tokens ───────────────────────────────────────────────────────────
def _verifier(tmp_path, monkeypatch, entries, env=None):
    from sassymcp import auth

    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps({"tokens": entries}))
    monkeypatch.setattr(auth, "_TOKENS_FILE", tokens)
    monkeypatch.setattr(auth, "_check_file_permissions", lambda p: True)
    if env:
        monkeypatch.setenv("SASSYMCP_AUTH_TOKEN", env)
    else:
        monkeypatch.delenv("SASSYMCP_AUTH_TOKEN", raising=False)
    return auth.SassyTokenVerifier()


def test_env_token_and_scopeless_entry_keep_full_access(tmp_path, monkeypatch):
    v = _verifier(tmp_path, monkeypatch, [
        {"token": "o" * 32, "client_id": "old-style"},
        {"token": "e" * 32, "client_id": "empty", "scopes": []},
    ], env="s" * 32)
    full = ["read", "write", "admin"]
    assert asyncio.run(v.verify_token("s" * 32)).scopes == full
    assert asyncio.run(v.verify_token("o" * 32)).scopes == full
    assert asyncio.run(v.verify_token("e" * 32)).scopes == []


def test_startup_log_names_affected_tokens(tmp_path, monkeypatch, caplog):
    from sassymcp.modules import runtime_config

    monkeypatch.setitem(runtime_config._config, "auth.enforceScopes", True)
    entries = [
        {"token": "w" * 32, "client_id": "laptop", "scopes": ["read", "write"]},
        {"token": "a" * 32, "client_id": "boss", "scopes": ["read", "write", "admin"]},
        {"token": "o" * 32, "client_id": "old-style"},
    ]
    with caplog.at_level(logging.WARNING, logger="sassymcp.auth"):
        _verifier(tmp_path, monkeypatch, entries)
    text = caplog.text
    assert "laptop (read,write)" in text and "generate-token" in text
    assert "boss" not in text and "old-style" not in text

    caplog.clear()
    monkeypatch.setitem(runtime_config._config, "auth.enforceScopes", False)
    with caplog.at_level(logging.WARNING, logger="sassymcp.auth"):
        _verifier(tmp_path, monkeypatch, entries)
    assert "laptop" not in caplog.text


# ── the table ────────────────────────────────────────────────────────
def test_every_registered_tool_is_classified():
    """Each tool has a readOnlyHint to derive its scope from, and every
    name in ADMIN_TOOLS is a real tool."""
    import importlib
    import pkgutil

    from mcp.server.fastmcp import FastMCP

    import sassymcp.modules as modules
    from sassymcp.tool_annotations import TOOL_ANNOTATIONS

    probe = FastMCP(name="probe")
    for info in pkgutil.iter_modules(modules.__path__):
        if info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"sassymcp.modules.{info.name}")
        if hasattr(mod, "register"):
            mod.register(probe)
    names = set(probe._tool_manager._tools)
    assert len(names) > 250
    unclassified = sorted(
        n for n in names
        if n not in _scopes.ADMIN_TOOLS and "readOnlyHint" not in TOOL_ANNOTATIONS.get(n, {})
    )
    assert unclassified == []
    assert sorted(set(_scopes.ADMIN_TOOLS) - names) == []
    for name in names:
        assert _scopes.required_scope(name, {}) in (None, "write", "admin")


@pytest.mark.parametrize("name", [
    "sassy_shell", "sassy_shell_confirm", "sassy_session_start", "sassy_session_send",
    "sassy_session_read", "sassy_session_list", "sassy_session_stop", "sassy_session_stop_all",
    "sassy_linux_exec", "sassy_launch_exe", "sassy_set_config", "sassy_setup_generate_token",
    "sassy_tool_group_toggle", "sassy_kill_process", "sassy_kill_all_sassymcp",
    "sassy_update_apply", "sassy_reg_write", "sassy_env_set", "sassy_adb_shell",
])
def test_admin_tools(name):
    assert _scopes.required_scope(name, {}) == "admin"


def test_enforce_scopes_key_is_a_default_and_locked_from_sessions():
    from sassymcp.modules import runtime_config

    assert runtime_config._DEFAULTS["auth.enforceScopes"] is True
    assert "cannot be changed" in runtime_config._set_config_refusal("auth.enforceScopes", False)


# ── batch: checked per inner tool ────────────────────────────────────
def test_batch_checks_each_inner_tool(harness, monkeypatch):
    from mcp.server.fastmcp import FastMCP

    from sassymcp import server
    from sassymcp.modules import batch

    app = FastMCP(name="b")
    batch.register(app)

    @app.tool()
    async def sassy_shell(command: str) -> str:
        return "shell ran"

    @app.tool()
    async def sassy_write_file(path: str) -> str:
        return "write ran"

    for tool in app._tool_manager._tools.values():
        tool.fn = server.audit_tool(tool.fn)
        tool.is_async = True

    ops = json.dumps([
        {"tool": "sassy_shell", "args": {"command": "id"}},
        {"tool": "sassy_write_file", "args": {"path": "x"}},
    ])
    harness["token"] = _token("read", "write")
    out = asyncio.run(app._tool_manager.call_tool(
        "sassy_batch", {"operations": ops}, context=None, convert_result=False))
    by_tool = {r["tool"]: r for r in out["results"]}
    assert by_tool["sassy_shell"]["ok"] is False
    assert "needs the 'admin' scope" in by_tool["sassy_shell"]["error"]
    assert by_tool["sassy_write_file"]["ok"] is True

    harness["token"] = _token("read")
    with pytest.raises(Exception) as exc:
        asyncio.run(app._tool_manager.call_tool(
            "sassy_batch", {"operations": ops}, context=None, convert_result=False))
    assert "needs the 'write' scope" in str(exc.value)


# ── what the user is told ────────────────────────────────────────────
def test_consent_page_says_what_scopes_allow(monkeypatch):
    from sassymcp import _oauth
    from sassymcp.modules import runtime_config

    monkeypatch.setitem(runtime_config._config, "auth.enforceScopes", True)
    kw = dict(client_name="App", client_id="c", redirect_uri="https://x/cb", request_id="r")
    page = _oauth._consent_page(scopes=["read", "write"], **kw)
    assert "change files, type and click" in page
    assert "will not be able to run shell commands" in page
    admin = _oauth._consent_page(scopes=["read", "write", "admin"], **kw)
    assert "run any command on this computer" in admin
    assert "will not be able to run shell" not in admin


def test_generate_token_description_is_truthful():
    from sassymcp.tool_descriptions import TOOL_DESCRIPTIONS

    text = TOOL_DESCRIPTIONS["sassy_setup_generate_token"]
    assert "admin is needed for sassy_shell" in text
    assert "cannot run shell commands" in text
