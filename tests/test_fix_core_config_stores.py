# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""sassy_set_config / sassy_panel limits, sensitive-read denylist, audit
log redaction and clamps, wildcard-host cap, tokens.json shape, OAuth
store caps and the consent cookie.

Run: pytest tests/test_fix_core_config_stores.py
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest


class _Tools:
    def __init__(self):
        self.tools = {}

    def tool(self, *_a, **_k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


# ── 6. sassy_set_config / sassy_panel ────────────────────────────────
@pytest.fixture
def config_tools(monkeypatch, capsys):
    from sassymcp.modules import runtime_config as rc

    store = dict(rc._DEFAULTS)
    store["blockedCommands"] = ["netsh", "bcdedit"]
    monkeypatch.setattr(rc, "_config", store)
    monkeypatch.setattr(rc, "_save", lambda: None)
    tools = _Tools()
    rc.register(tools)
    return rc, tools.tools, store


@pytest.mark.parametrize("key,value", [
    ("permission.mode", '"bypass"'),
    ("permission.rules", '[{"action": "allow", "tool": "*"}]'),
    ("permission.sandboxRoots", '["/"]'),
    ("interceptor.destructiveAction", '"confirm"'),
    ("interceptor.scanStringLiterals", "false"),
    ("http.host", '"0.0.0.0"'),
    ("http.ssl", "false"),
    ("panel.enabled", "true"),
    ("panel.port", "9999"),
    ("browser.allowPrivate", "true"),
])
def test_set_config_refuses_keys_that_widen_the_session(config_tools, key, value):
    _rc, tools, store = config_tools
    before = store[key]
    out = tools["sassy_set_config"](key, value)
    assert out.startswith("Refused:"), out
    assert "Control Panel" in out and "config.json" in out
    assert store[key] == before


def test_locked_prefixes_cover_auth_keys():
    from sassymcp.modules import runtime_config as rc

    assert "auth.".startswith(rc._SESSION_LOCKED_PREFIXES)
    assert "auth.token".startswith(rc._SESSION_LOCKED_PREFIXES)


def test_blocked_commands_can_only_grow(config_tools):
    _rc, tools, store = config_tools
    assert tools["sassy_set_config"]("blockedCommands", "[]").startswith("Refused:")
    assert tools["sassy_set_config"]("blockedCommands", '["netsh"]').startswith("Refused:")
    assert store["blockedCommands"] == ["netsh", "bcdedit"]
    out = tools["sassy_set_config"]("blockedCommands", '["netsh", "bcdedit", "regedit"]')
    assert json.loads(out)["new"] == ["netsh", "bcdedit", "regedit"]
    assert store["blockedCommands"] == ["netsh", "bcdedit", "regedit"]


@pytest.mark.parametrize("key,value", [
    ("fileReadLineLimit", '"lots"'),
    ("fileReadLineLimit", "true"),
    ("allowedDirectories", '"/tmp"'),
    ("allowedDirectories", "[1, 2]"),
    ("blockedCommands", '{"a": 1}'),
    ("defaultShell", "5"),
    ("browser.idleMinutes", '"never"'),
])
def test_set_config_type_checks_against_the_default(config_tools, key, value):
    _rc, tools, store = config_tools
    before = store[key]
    assert tools["sassy_set_config"](key, value).startswith("Refused:")
    assert store[key] == before


def test_set_config_still_sets_ordinary_keys(config_tools):
    _rc, tools, store = config_tools
    assert json.loads(tools["sassy_set_config"]("fileReadLineLimit", "2000"))["new"] == 2000
    assert store["fileReadLineLimit"] == 2000
    tools["sassy_set_config"]("allowedDirectories", '["/tmp"]')
    assert store["allowedDirectories"] == ["/tmp"]


@pytest.mark.parametrize("action", ["url", "rotate"])
def test_panel_token_is_not_returned_to_the_session(config_tools, monkeypatch, capsys, action):
    _rc, tools, _store = config_tools
    from sassymcp import control_panel as cp

    monkeypatch.setattr(cp, "_token", "panel-secret-token-0123456789")
    monkeypatch.setattr(cp, "_persist_token_file", lambda token: True)
    monkeypatch.setattr(sys, "__stderr__", sys.stderr)
    out = tools["sassy_panel"](action)
    token = cp.panel_token()
    assert token and token not in json.dumps(out)
    assert "token=" not in out["url"]
    assert "server console" in out["note"]
    # The operator still gets the tokenized link, on the server's stderr.
    assert f"?token={token}" in capsys.readouterr().err


# ── 13. sensitive-read denylist ──────────────────────────────────────
def test_sassymcp_home_secrets_are_on_the_read_denylist():
    import sassymcp._paths as paths
    from sassymcp.modules._security import is_sensitive_read_path

    for target in (
        paths.OAUTH_FILE, paths.SSL_KEY, paths.CONFIG_FILE, paths.TOKENS_FILE,
        paths.LICENSE_FILE, paths.HOME / "lemonsqueezy.json",
        paths.HOME / "control_panel.token", paths.HOME / "audit.jsonl",
        paths.HOME / "audit.log", paths.HOME / "audit.jsonl.1",
    ):
        assert is_sensitive_read_path(target)[0], target
    # Not everything in HOME is a secret.
    assert not is_sensitive_read_path(paths.PERSONA_FILE)[0]
    assert not is_sensitive_read_path(paths.SSL_CERT)[0]


def test_sassy_browser_token_file_is_on_the_read_denylist(monkeypatch):
    from sassymcp.modules._security import is_sensitive_read_path

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    home = Path.home()
    assert is_sensitive_read_path(home / ".config" / "SassyBrowser" / "mcp_token.txt")[0]
    assert is_sensitive_read_path(
        home / "Library" / "Application Support" / "SassyBrowser" / "mcp_token.txt")[0]
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    assert is_sensitive_read_path(
        home / "AppData" / "Roaming" / "SassyBrowser" / "mcp_token.txt")[0]
    assert not is_sensitive_read_path(home / ".config" / "SassyBrowser" / "settings.json")[0]


def test_read_file_tool_refuses_the_oauth_store(tmp_path, monkeypatch):
    import sassymcp._paths as paths
    from sassymcp.modules import fileops

    monkeypatch.setattr(paths, "OAUTH_FILE", tmp_path / "oauth.json")
    monkeypatch.setattr(paths, "SSL_KEY", tmp_path / "server.key")
    (tmp_path / "oauth.json").write_text('{"refresh_tokens": {"SECRET_HASH": {}}}')
    (tmp_path / "server.key").write_text("-----BEGIN PRIVATE KEY-----\nSECRET_KEY\n")
    tools = _Tools()
    fileops.register(tools)
    for name in ("oauth.json", "server.key"):
        out = tools.tools["sassy_read_file"](str(tmp_path / name))
        assert "SECRET" not in out, out


# ── 12. audit log: redaction, no confirm tokens, clamped reads ───────
@pytest.fixture
def audit_log(tmp_path, monkeypatch):
    from sassymcp.modules import audit

    monkeypatch.setattr(audit, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(audit, "_LOG_FILE", tmp_path / "audit.log")
    monkeypatch.setattr(audit, "_JSONL_FILE", tmp_path / "audit.jsonl")
    return audit, tmp_path


SECRET_COMMAND = (
    "curl -H 'Authorization: Bearer abc.def.ghi' https://bob:hunter2@example.com "
    "--password s3cret && export API_TOKEN=tok123 && echo ghp_abcdefghijklmnopqrstuvwxyz123456"
)


def test_pattern_and_intercept_events_redact_the_command(audit_log):
    audit, home = audit_log
    audit.log_pattern_event("pattern_block", "sassy_shell", "x", SECRET_COMMAND, {"tier": "high"})
    audit.log_intercept("sassy_shell", "rm", SECRET_COMMAND, ["a"], ["moved"])
    text = (home / "audit.log").read_text() + (home / "audit.jsonl").read_text()
    for secret in ("abc.def.ghi", "hunter2", "s3cret", "tok123", "ghp_abcdef"):
        assert secret not in text, secret
    assert "curl -H" in text and "example.com" in text


def test_confirm_token_is_not_written_to_the_log(audit_log, monkeypatch):
    audit, home = audit_log
    from sassymcp.modules import shell

    out = json.loads(shell._confirm_response(
        "robocopy a b /MIR", "sh", "high", "robocopy /mir", 30, source="sassy_shell"))
    token = out["token"]
    assert token
    assert token not in (home / "audit.log").read_text()
    assert token not in (home / "audit.jsonl").read_text()
    # A caller that still passes one does not get it logged either.
    audit.log_pattern_event("e", "t", "p", "cmd", {"token": "tok-should-not-appear", "tier": "low"})
    assert "tok-should-not-appear" not in (home / "audit.log").read_text()


def test_audit_reads_are_clamped(audit_log):
    audit, home = audit_log
    (home / "audit.log").write_text("".join(f"line {i} needle\n" for i in range(5000)))
    (home / "audit.jsonl").write_text(
        "".join(json.dumps({"event": "pattern_block", "command": str(i)}) + "\n" for i in range(5000)))
    tools = _Tools()
    audit.register(tools)
    for count in (0, -5, 10**9):
        assert len(tools.tools["sassy_audit_log"](count).splitlines()) <= audit._MAX_READ_ROWS
        assert len(tools.tools["sassy_audit_search"]("needle", count).splitlines()) <= audit._MAX_READ_ROWS
        assert len(tools.tools["sassy_audit_false_positives"](count).splitlines()) <= audit._MAX_READ_ROWS
    assert tools.tools["sassy_audit_log"](0) == "line 4999 needle"
    assert len(tools.tools["sassy_audit_log"](50).splitlines()) == 50


@pytest.mark.parametrize("name", [
    "password", "db_pass", "PWD", "userPwd", "github_pat", "GITHUB_PAT", "auth",
    "authToken", "sessionCookie", "credential", "DATABASE_DSN", "api_key", "apiKey",
    "private_key", "confirm_token", "Authorization", "X-Auth-Token",
])
def test_sensitive_names(name):
    from sassymcp.modules.audit import is_sensitive_name
    assert is_sensitive_name(name), name


@pytest.mark.parametrize("name", [
    "path", "pattern", "compat", "key_path", "keyword", "keys", "key", "author",
    "bypass", "allow_pattern", "passed", "name", "timeout_seconds", "patch",
])
def test_ordinary_names_are_not_sensitive(name):
    from sassymcp.modules.audit import is_sensitive_name
    assert not is_sensitive_name(name), name


# ── 14. wildcard-provisioned hosts ───────────────────────────────────
@pytest.fixture
def hosts(tmp_path, monkeypatch):
    import sassymcp._allowed_hosts as ah
    import sassymcp._paths as live_paths

    monkeypatch.setattr(live_paths, "ALLOWED_HOSTS_FILE", tmp_path / "allowed_hosts")
    monkeypatch.delenv("SASSYMCP_ALLOWED_HOSTS", raising=False)
    ah._cache_key, ah._cached = None, []
    ah._provisioned.clear()
    yield ah
    ah._cache_key, ah._cached = None, []
    ah._provisioned.clear()


def test_provisioned_hosts_are_capped(hosts):
    ah = hosts
    ah.add_host("*.trycloudflare.com")
    settings = SimpleNamespace(allowed_hosts=ah.initial_allowed_hosts())
    base = len(settings.allowed_hosts)
    for i in range(1000):
        ah.sync_to_settings(settings)
        assert ah.provision_for_host(f"h{i}.trycloudflare.com", settings)
    cap = 2 * ah._MAX_PROVISIONED_HOSTS
    assert len(ah._provisioned) == cap
    assert len(settings.allowed_hosts) == base + cap
    # Oldest evicted, newest kept; a sync does not bring the evicted back.
    ah.sync_to_settings(settings)
    assert "h0.trycloudflare.com" not in settings.allowed_hosts
    assert "h999.trycloudflare.com" in settings.allowed_hosts
    assert len(settings.allowed_hosts) == base + cap


def test_deny_host_of_the_wildcard_drops_its_provisioned_hosts(hosts):
    ah = hosts
    ah.add_host("*.trycloudflare.com")
    ah.add_host("*.example.net")
    settings = SimpleNamespace(allowed_hosts=ah.initial_allowed_hosts())
    ah.provision_for_host("a.trycloudflare.com", settings)
    ah.provision_for_host("b.example.net", settings)
    ah.remove_host("*.trycloudflare.com")
    ah.sync_to_settings(settings)
    assert "a.trycloudflare.com" not in settings.allowed_hosts
    assert "a.trycloudflare.com:*" not in settings.allowed_hosts
    assert "b.example.net" in settings.allowed_hosts
    assert not any("trycloudflare" in h for h in ah._provisioned)


# ── 15. tokens.json shape, OAuth caps, consent cookie ────────────────
@pytest.mark.parametrize("content", ["[]", '"text"', "7", '{"tokens": {"a": 1}}', '{"tokens": [5, "x"]}'])
def test_token_reload_survives_wrong_shaped_json(tmp_path, monkeypatch, content):
    import sassymcp.auth as auth_mod

    tokens_file = tmp_path / "tokens.json"
    monkeypatch.setattr(auth_mod, "_TOKENS_FILE", tokens_file)
    monkeypatch.setenv("SASSYMCP_AUTH_TOKEN", "test-static-token-0123456789abcdef")
    verifier = auth_mod.SassyTokenVerifier()
    tokens_file.write_text(content)
    if os.name != "nt":
        tokens_file.chmod(0o600)
    verifier._file_stamp = None
    verifier._maybe_reload()  # must not raise
    assert asyncio.run(verifier.verify_token("test-static-token-0123456789abcdef")) is not None


@pytest.fixture
def oauth(tmp_path, monkeypatch):
    monkeypatch.setenv("SASSYMCP_AUTH_TOKEN", "test-static-oauth-token-0123456789ab")
    import sassymcp.auth as auth_mod
    from sassymcp._oauth import SassyOAuthProvider

    monkeypatch.setattr(auth_mod, "_TOKENS_FILE", tmp_path / "tokens.json")

    def make(issuer="http://127.0.0.1:21001"):
        return SassyOAuthProvider(
            verifier=auth_mod.SassyTokenVerifier(), issuer_url=issuer,
            store_path=tmp_path / "oauth.json")
    return make


def _client(i, issued=None):
    from mcp.shared.auth import OAuthClientInformationFull

    return OAuthClientInformationFull(
        client_id=f"client-{i}", redirect_uris=["http://127.0.0.1:8765/cb"],
        client_id_issued_at=int(issued if issued is not None else time.time()) + i)


def test_registered_clients_are_capped(oauth):
    import sassymcp._oauth as oauth_mod

    prov = oauth()
    for i in range(oauth_mod._MAX_CLIENTS * 3):
        asyncio.run(prov.register_client(_client(i)))
    clients = prov._store._data["clients"]
    assert len(clients) <= oauth_mod._MAX_CLIENTS
    assert f"client-{oauth_mod._MAX_CLIENTS * 3 - 1}" in clients and "client-0" not in clients


def test_unused_clients_expire_and_used_ones_are_kept(oauth):
    import sassymcp._oauth as oauth_mod

    prov = oauth()
    old = time.time() - oauth_mod._UNUSED_CLIENT_TTL - 1000
    asyncio.run(prov.register_client(_client(1, issued=old)))
    asyncio.run(prov.register_client(_client(2, issued=old)))
    prov._store._data["refresh_tokens"]["h"] = {"client_id": "client-2"}
    asyncio.run(prov.register_client(_client(3)))
    assert sorted(prov._store._data["clients"]) == ["client-2", "client-3"]


def test_registration_is_refused_when_every_client_is_in_use(oauth, monkeypatch):
    import sassymcp._oauth as oauth_mod
    from mcp.server.auth.provider import RegistrationError

    monkeypatch.setattr(oauth_mod, "_MAX_CLIENTS", 3)
    prov = oauth()
    for i in range(3):
        asyncio.run(prov.register_client(_client(i)))
        prov._store._data["refresh_tokens"][f"h{i}"] = {"client_id": f"client-{i}"}
    with pytest.raises(RegistrationError):
        asyncio.run(prov.register_client(_client(9)))


def test_pending_authorizations_are_capped(oauth):
    import sassymcp._oauth as oauth_mod
    from mcp.server.auth.provider import AuthorizationParams

    prov = oauth()
    client = _client(1)
    asyncio.run(prov.register_client(client))
    params = AuthorizationParams(
        state="s", scopes=["read"], code_challenge="c" * 43,
        redirect_uri="http://127.0.0.1:8765/cb", redirect_uri_provided_explicitly=True)
    last = ""
    for _ in range(oauth_mod._MAX_PENDING * 3):
        last = asyncio.run(prov.authorize(client, params))
    assert len(prov._pending) == oauth_mod._MAX_PENDING
    assert last.rsplit("=", 1)[1] in prov._pending


@pytest.mark.parametrize("issuer,expect_secure", [
    ("https://mcp.example.com", True),
    ("http://127.0.0.1:21001", False),
])
def test_consent_cookie_is_secure_over_tls(oauth, issuer, expect_secure):
    from mcp.server.auth.provider import AuthorizationParams
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from sassymcp._oauth import create_consent_routes

    prov = oauth(issuer)
    client = _client(1)
    asyncio.run(prov.register_client(client))
    url = asyncio.run(prov.authorize(client, AuthorizationParams(
        state="s", scopes=["read"], code_challenge="c" * 43,
        redirect_uri="http://127.0.0.1:8765/cb", redirect_uri_provided_explicitly=True)))
    http = TestClient(Starlette(routes=create_consent_routes(prov)))
    r = http.get("/oauth/consent", params={"request_id": url.rsplit("=", 1)[1]})
    assert r.status_code == 200, r.text
    cookie = r.headers["set-cookie"].lower()
    assert ("secure" in cookie.split("; ")) is expect_secure, cookie
