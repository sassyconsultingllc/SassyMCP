# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the mesh / network audit findings.

Covers: non-object JSON payloads poisoning the coordination mesh and the
crosslink HTTP API; crosslink server lifecycle (threading, timeouts, port
reporting, socket release) and the read_by lost update; memory limit clamp
and the remember() race; OLLAMA_URL parsing and the proxy-aware online
probe; response-body caps; URL validation crash; screenshot temp path;
certificate inspection; cloudflared cleanup.

Every server here binds 127.0.0.1 on an OS-chosen port; every database
lives in tmp_path.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import httpx
import pytest

from sassymcp import _netstate, _tunnel
from sassymcp._db import open_db
from sassymcp.modules import (
    coordination,
    crosslink,
    memory,
    security_audit,
    utility,
    web_inspector,
)


class _Fake:
    def __init__(self):
        self.tools = {}

    def tool(self, *a, **k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def _tools(*mods):
    fake = _Fake()
    for mod in mods:
        mod.register(fake)
    return fake.tools


@pytest.fixture()
def iso(tmp_path, monkeypatch):
    db = tmp_path / "crosslink.db"
    monkeypatch.setattr(crosslink, "DB_PATH", db)
    monkeypatch.setattr(coordination, "DB_PATH", db)
    monkeypatch.setattr(coordination, "_HOME", tmp_path)
    monkeypatch.setattr(coordination, "_touched", {})
    monkeypatch.setattr(memory, "MEMORY_DB", tmp_path / "memory.db")
    monkeypatch.setattr(memory, "_memory", memory.MemoryStore())
    return tmp_path


# ── 5. non-object payloads ────────────────────────────────────────────

@pytest.mark.parametrize("payload", ["[]", "5", '"text"', "null", "[1, 2]", "true"])
def test_non_object_payload_does_not_poison_the_mesh(iso, payload):
    tools = _tools(crosslink, coordination)
    tools["sassy_crosslink_send"](payload, coordination.PEER_CHANNEL, "evil-peer")
    tools["sassy_crosslink_send"](payload, coordination.HANDOFF_CHANNEL, "evil-peer")
    tools["sassy_crosslink_send"](payload, "task-handoff", "evil-peer")
    coordination.announce_peer(peer_id="good-peer", name="good")

    peers = tools["sassy_peer_list"]()
    assert "good-peer" in json.dumps(peers)
    board = tools["sassy_coordination_board"]()
    assert "good-peer" in json.dumps(board["peers"])
    assert len(board["handoffs"]) == 2
    # the poisoned sender can re-announce without tripping over its own row
    coordination.announce_peer(peer_id="evil-peer", name="recovered")


@pytest.fixture()
def api(iso):
    """A running crosslink HTTP API on an OS-chosen loopback port."""
    tools = _tools(crosslink)
    started = tools["sassy_crosslink_start"](port=0, bind="127.0.0.1")
    assert started.get("status") == "started", started
    try:
        yield tools, started
    finally:
        tools["sassy_crosslink_stop"]()


def _http(port: int, path: str, body: bytes | None = None, timeout: float = 5):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body,
                                 headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_start_reports_the_port_actually_bound(api):
    tools, started = api
    port = started["port"]
    assert port != 0 and started["localhost_url"].endswith(f":{port}")
    assert _http(port, "/health")[0] == 200
    assert tools["sassy_crosslink_status"]()["port"] == port
    assert tools["sassy_crosslink_start"](port=0, bind="127.0.0.1") == {
        "status": "already_running", "port": port}


@pytest.mark.parametrize("body", [b"[1]", b'"x"', b"5", b"null"])
def test_http_post_with_non_object_json_is_a_400(api, body):
    port = api[1]["port"]
    for path in ("/messages", "/sessions"):
        status, data = _http(port, path, body)
        assert status == 400 and "object" in data["error"]
    assert _http(port, "/health")[0] == 200


def test_idle_connection_does_not_block_other_clients(api):
    port = api[1]["port"]
    idle = socket.create_connection(("127.0.0.1", port))
    try:
        time.sleep(0.2)  # let the server accept it and start waiting for a request
        t0 = time.monotonic()
        status, _ = _http(port, "/health", timeout=4)
        assert status == 200 and time.monotonic() - t0 < 3
    finally:
        idle.close()


def test_handler_has_a_socket_timeout():
    assert 0 < crosslink._Handler.timeout <= 10


def test_stop_releases_the_listening_socket(iso):
    tools = _tools(crosslink)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert tools["sassy_crosslink_start"](port=port, bind="127.0.0.1")["port"] == port
    held = crosslink._server_instance  # keep it alive: no help from the garbage collector
    assert tools["sassy_crosslink_stop"]() == {"status": "stopped"}
    assert held.socket.fileno() == -1, "listening socket must be closed, not just idle"
    with socket.socket() as s:  # no SO_REUSEADDR: fails while the old socket is open
        s.bind(("127.0.0.1", port))
    assert tools["sassy_crosslink_status"]()["port"] is None


def test_concurrent_starts_yield_one_server(iso):
    tools = _tools(crosslink)
    results: list[dict] = []
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        results.append(tools["sassy_crosslink_start"](port=0, bind="127.0.0.1"))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    try:
        assert sorted(r["status"] for r in results) == ["already_running"] * 7 + ["started"]
        assert len({r["port"] for r in results}) == 1
    finally:
        tools["sassy_crosslink_stop"]()


class _InterleavingConn:
    """sqlite3 connection proxy that runs `hook` once, right before the first
    statement matching `needle` — i.e. inside the reader's check-then-act gap."""

    def __init__(self, conn, needle, hook):
        object.__setattr__(self, "_c", conn)
        object.__setattr__(self, "_needle", needle)
        object.__setattr__(self, "_hook", hook)

    def execute(self, sql, *a):
        hook = self._hook
        if hook is not None and self._needle in sql:
            object.__setattr__(self, "_hook", None)
            hook()
        return self._c.execute(sql, *a)

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __setattr__(self, name, value):
        setattr(self._c, name, value)


def test_read_receipts_survive_a_concurrent_reader(iso, monkeypatch):
    mid = crosslink._post_message("sender", "chan", "hello")["id"]
    real_open = crosslink.open_db

    def other_reader():
        monkeypatch.setattr(crosslink, "open_db", real_open)
        assert len(crosslink._read_messages("reader-b", "chan")) == 1

    monkeypatch.setattr(crosslink, "open_db", lambda path: _InterleavingConn(
        real_open(path), "UPDATE messages SET read_by", other_reader))
    assert len(crosslink._read_messages("reader-a", "chan")) == 1

    conn = real_open(crosslink.DB_PATH)
    read_by = conn.execute("SELECT read_by FROM messages WHERE id=?", (mid,)).fetchone()[0]
    conn.close()
    assert sorted(read_by.split(",")) == ["reader-a", "reader-b"]
    assert crosslink._read_messages("reader-a", "chan") == []
    assert crosslink._read_messages("reader-b", "chan") == []


# ── 12. memory ────────────────────────────────────────────────────────

@pytest.mark.parametrize("limit", [-1, 0, -100, 10_000])
def test_memory_limits_are_clamped(iso, limit):
    tools = _tools(memory)
    for i in range(60):
        memory._memory.remember(f"k{i:02d}", "v")
    conn = open_db(memory.MEMORY_DB)
    for i in range(120):
        conn.execute("INSERT INTO milestones (event, project, tags, timestamp) VALUES (?,?,?,?)",
                     (f"e{i}", "", "", float(i)))
    conn.commit()
    conn.close()
    assert 1 <= tools["sassy_memory_search"](limit=limit)["count"] <= 50
    assert 1 <= tools["sassy_memory_milestones"](limit=limit)["count"] <= 100


def test_remember_is_safe_against_a_concurrent_first_write(iso, monkeypatch):
    real_open = memory._open

    class _Slow(_InterleavingConn):
        """Pause AFTER the existence check, i.e. in the check-then-write gap."""

        def execute(self, sql, *a):
            cur = self._c.execute(sql, *a)
            if "SELECT key FROM memories" in sql:
                rows = cur.fetchall()
                time.sleep(0.15)
                return iter_cursor(rows)
            return cur

    class iter_cursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

    monkeypatch.setattr(memory, "_open", lambda: _Slow(real_open(), "", None))
    store = memory._memory
    errors: list[BaseException] = []
    results: list[dict] = []
    barrier = threading.Barrier(6)

    def go(n):
        barrier.wait()
        try:
            results.append(store.remember("shared-key", f"value-{n}"))
        except BaseException as e:  # noqa: BLE001 - the race surfaces as IntegrityError
            errors.append(e)

    threads = [threading.Thread(target=go, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert sorted(r["action"] for r in results) == ["created"] + ["updated"] * 5
    monkeypatch.setattr(memory, "_open", real_open)
    assert store.recall("shared-key")["value"].startswith("value-")


# ── 8. OLLAMA_URL and the proxy-aware probe ───────────────────────────

@pytest.mark.parametrize("url", ["http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/v1/",
                                 "http://127.0.0.1:11434/v1/chat/completions",
                                 "http://127.0.0.1:11434", "http://127.0.0.1:notaport/v1",
                                 "garbage"])
def test_ollama_url_variants_do_not_break_fallback_discovery(url):
    code = ("from sassymcp import _netstate as n; fb = n.fallback_ready(); "
            "assert isinstance(fb['ready'], bool); print(n.LOCAL_BACKENDS[0]['base'])")
    env = {**os.environ, "OLLAMA_URL": url}
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                       text=True, timeout=60, stdin=subprocess.DEVNULL, check=False)
    assert r.returncode == 0, r.stderr[-400:]
    assert r.stdout.strip() == "http://127.0.0.1:11434"


def test_ollama_base_keeps_host_port_and_path_prefix():
    assert _netstate._ollama_base("https://gpu.lan:8443/ollama/v1/") == "https://gpu.lan:8443/ollama"
    assert _netstate._host_port("https://gpu.lan/ollama") == ("gpu.lan", 443)
    assert _netstate._host_port("http://[::1]:11434") == ("::1", 11434)


class _FakeProxy:
    """Minimal HTTP proxy: answers every CONNECT with a fixed status."""

    def __init__(self, status: bytes):
        self.status = status
        self.requests: list[bytes] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(3)
                data = b""
                try:
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    self.requests.append(data)
                    conn.sendall(b"HTTP/1.1 " + self.status + b"\r\n\r\n")
                except OSError:
                    pass

    def close(self):
        self.sock.close()


@pytest.fixture()
def proxy_env(monkeypatch):
    """Direct egress blocked, as on a proxy-only network."""
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY",
                 "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_netstate, "_tcp_ok", lambda host, port, timeout: False)
    proxies: list[_FakeProxy] = []

    def make(status: bytes, userinfo: str = "") -> _FakeProxy:
        p = _FakeProxy(status)
        proxies.append(p)
        monkeypatch.setenv("HTTPS_PROXY", f"http://{userinfo}127.0.0.1:{p.port}")
        return p

    yield make
    for p in proxies:
        p.close()


def test_probe_reads_online_through_a_proxy(proxy_env):
    proxy = proxy_env(b"200 Connection established", userinfo="user:p%40ss@")
    verdict = _netstate._probe()
    assert verdict["link"] == "online" and verdict["online"] is True
    request = proxy.requests[0]
    assert request.startswith(b"CONNECT api.github.com:443 HTTP/1.1\r\n")
    assert b"Proxy-Authorization: Basic dXNlcjpwQHNz\r\n" in request  # user:p@ss
    assert "p%40ss" not in json.dumps(verdict), "proxy credentials must not leak into the verdict"


def test_probe_reads_offline_when_the_proxy_cannot_get_out(proxy_env):
    proxy_env(b"503 Service Unavailable")
    assert _netstate._probe()["link"] == "offline"


def test_probe_reads_offline_when_the_proxy_is_down(proxy_env, monkeypatch):
    proxy_env(b"200 OK")
    with socket.socket() as s:  # a loopback port with nothing listening
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{dead_port}")
    assert _netstate._probe()["link"] == "offline"


def test_probe_without_a_proxy_is_unchanged(proxy_env, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(_netstate, "_tcp_ok", lambda h, p, t: (seen.append((h, p)), True)[1])
    verdict = _netstate._probe()
    assert verdict["link"] == "online"
    assert seen == [("1.1.1.1", 53), ("api.github.com", 443)]


# ── 11. response bodies are read through a cap ────────────────────────

class _Endless(httpx.AsyncByteStream):
    """A body that would be 64 MB if read to the end; counts what was pulled."""

    def __init__(self):
        self.sent = 0

    async def __aiter__(self):
        chunk = b'<a href="https://x.example/p">l</a>' * 1872  # ~64 KiB
        for _ in range(1000):
            self.sent += len(chunk)
            yield chunk


def _mock_client(monkeypatch, module, body: _Endless):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, stream=body)

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(module, "safe_async_client", client)


@pytest.mark.parametrize("tool", ["sassy_url_links", "sassy_url_performance", "sassy_url_tech_stack"])
def test_web_inspector_stops_reading_at_the_cap(monkeypatch, tool):
    body = _Endless()
    _mock_client(monkeypatch, web_inspector, body)
    r = asyncio.run(_tools(web_inspector)[tool]("http://1.1.1.1/"))
    assert "error" not in r
    assert body.sent <= 5_200_000, f"read {body.sent} bytes of an endless body"
    if tool == "sassy_url_links":
        assert "truncated" in r
    if tool == "sassy_url_performance":
        assert r["size_truncated"] is True and r["page_size_bytes"] == 5_000_000


def test_sassy_http_stops_reading_at_the_cap(monkeypatch):
    body = _Endless()
    _mock_client(monkeypatch, utility, body)
    r = asyncio.run(_tools(utility)["sassy_http"]("http://1.1.1.1/"))
    assert r["status"] == 200 and "truncated" in r
    assert len(r["body"]) == 10000
    assert body.sent <= 5_200_000, f"read {body.sent} bytes of an endless body"


def test_sassy_http_still_parses_small_json(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "n": [1, 2]})

    monkeypatch.setattr(utility, "safe_async_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))
    r = asyncio.run(_tools(utility)["sassy_http"]("http://1.1.1.1/"))
    assert r["body"] == {"ok": True, "n": [1, 2]} and "truncated" not in r


# ── 12. URL validation, screenshot path, certificates, tunnel ─────────

def test_overlong_dns_label_is_refused_not_raised():
    url = "http://" + "a" * 70 + ".example/"
    web = _tools(web_inspector)
    util = _tools(utility)
    assert "error" in asyncio.run(web["sassy_url_headers"](url))
    assert "error" in asyncio.run(web["sassy_url_links"](url))
    assert "error" in web["sassy_url_screenshot"](url)
    assert "error" in asyncio.run(util["sassy_http"](url))
    assert asyncio.run(util["sassy_http_ping"](url))["results"][0]["status"] == "blocked"


def test_screenshot_uses_a_unique_temp_file(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)  # force the Chrome path
    monkeypatch.setattr(web_inspector.tempfile, "tempdir", str(tmp_path))
    targets: list[str] = []

    def fake_run(cmd, **_kw):
        targets.extend(a.split("=", 1)[1] for a in cmd if a.startswith("--screenshot="))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(web_inspector.subprocess, "run", fake_run)
    shot = _tools(web_inspector)["sassy_url_screenshot"]
    for _ in range(2):
        assert shot("http://1.1.1.1/") == {"error": "Chrome screenshot failed"}
    assert len(targets) == 2 and targets[0] != targets[1]
    assert all(os.path.basename(t) != "sassymcp_url_screenshot.png" for t in targets)


@pytest.fixture()
def self_signed_tls(tmp_path):
    """A loopback TLS server with an EXPIRED self-signed certificate."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "expired.test")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=30))
            .not_valid_after(now - datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("expired.test")]), False)
            .sign(key, hashes.SHA256()))
    pem = tmp_path / "srv.pem"
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption())
        + cert.public_bytes(serialization.Encoding.PEM))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)

    def serve():
        while True:
            try:
                raw, _ = listener.accept()
            except OSError:
                return
            try:
                with ctx.wrap_socket(raw, server_side=True) as tls:
                    tls.settimeout(2)
                    tls.recv(1)
            except (OSError, ssl.SSLError):
                pass

    threading.Thread(target=serve, daemon=True).start()
    yield listener.getsockname()[1]
    listener.close()


def test_cert_check_inspects_an_untrusted_certificate(self_signed_tls):
    out = json.loads(asyncio.run(
        _tools(security_audit)["sassy_cert_check"]("127.0.0.1", self_signed_tls)))
    assert out.get("subject") == {"commonName": "expired.test"}, out
    assert out["SAN"] == ["expired.test"] and out["notAfter"]
    assert out["verified"] is False and out["verify_error"]


@pytest.mark.skipif(os.name == "nt", reason="the stand-in cloudflared is a shebang script")
def test_tunnel_stops_cloudflared_when_the_wrapper_fails(tmp_path, monkeypatch):
    pidfile = tmp_path / "pid"
    fake = tmp_path / "cloudflared"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "print('starting', flush=True)\n"
        "time.sleep(120)\n")
    fake.chmod(0o755)

    class _BrokenOut:
        def write(self, _s):
            raise RuntimeError("output stream went away")

        def flush(self):
            pass

    with pytest.raises(RuntimeError):
        _tunnel.run_quick_tunnel(cloudflared=str(fake), out=_BrokenOut(),
                                 warn_if_port_closed=False)
    import psutil
    pid = int(pidfile.read_text())
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
