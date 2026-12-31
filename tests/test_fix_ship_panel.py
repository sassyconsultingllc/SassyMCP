# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Control panel HTTP hardening, exercised against a live loopback server."""
from __future__ import annotations

import http.client
import json
import re
import socket

import pytest

from sassymcp import control_panel as cp

TOKEN = "panel-test-token-abc123"
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@pytest.fixture
def panel(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cp.stop_panel()
    monkeypatch.setattr(cp, "_token", TOKEN)
    info = cp.start_panel(port=port)
    try:
        yield info["port"]
    finally:
        cp.stop_panel()


def _request(port, method, path, *, headers=None, body=None, host=None, raw_headers=None):
    """One request on a fresh connection. `raw_headers` bypass http.client's
    own Content-Length/Host handling."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host or f"127.0.0.1:{port}")
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        for k, v in (raw_headers or {}).items():
            conn.putheader(k, v)
        if body is not None and "Content-Length" not in (raw_headers or {}):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def _auth(extra=None):
    return {"X-Panel-Token": TOKEN, "Content-Type": "application/json", **(extra or {})}


# --- token comparison ------------------------------------------------------

@pytest.mark.parametrize("value", ["t\u00f6k\u00e9n", "\u20ac\u20ac", "\udcff", "x" * 5000])
def test_non_ascii_token_is_rejected_not_raised(monkeypatch, value):
    monkeypatch.setattr(cp, "_token", TOKEN)
    assert cp._token_ok(value) is False
    assert cp._token_ok(TOKEN) is True


def test_non_ascii_token_header_gets_a_clean_403(panel):
    status, _h, body = _request(panel, "GET", "/api/status",
                                headers={"X-Panel-Token": "t\u00f6k\u00e9n"})
    assert status == 403
    assert json.loads(body)["error"] == "missing or bad token"


# --- Content-Length --------------------------------------------------------

@pytest.mark.parametrize("length,expected", [("-1", 400), ("-999999", 400), ("abc", 400),
                                             (str(10 ** 12), 413), (str((1 << 20) + 1), 413)])
def test_bad_content_length_is_refused_without_reading(panel, length, expected):
    # The 5 s socket timeout in _request is the assertion that nothing blocks.
    status, headers, _b = _request(panel, "POST", "/api/nope", headers=_auth(),
                                   raw_headers={"Content-Length": length})
    assert status == expected
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_non_object_body_is_refused(panel):
    status, _h, body = _request(panel, "POST", "/api/settings", headers=_auth(), body=b"[1,2]")
    assert status == 400 and "object" in json.loads(body)["error"]


# --- response headers and CSP ---------------------------------------------

@pytest.mark.parametrize("method,path,headers", [
    ("GET", "/", None),
    ("GET", "/api/status", None),            # 403
    ("GET", "/nope", None),                  # 404
    ("PUT", "/api/settings", None),          # stdlib 501
    ("POST", "/api/nope", "auth"),           # routed 404
])
def test_security_headers_on_every_response(panel, method, path, headers):
    _status, got, _b = _request(panel, method, path, headers=_auth() if headers else None,
                                body=b"{}" if method == "POST" else None)
    for name, value in SECURITY_HEADERS.items():
        assert got.get(name) == value, f"{method} {path}: {name}"
    csp = got["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp


def test_page_csp_uses_a_fresh_nonce_that_matches_the_page(panel):
    nonces = []
    for _ in range(2):
        status, headers, body = _request(panel, "GET", "/")
        assert status == 200
        csp = headers["Content-Security-Policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
        assert f"style-src 'nonce-{nonce}'" in csp
        page = body.decode("utf-8")
        assert f'<script nonce="{nonce}">' in page
        assert f'<style nonce="{nonce}">' in page
        assert "__CSP_NONCE__" not in page
        assert len(re.findall(r"<script\b", page)) == 1 and len(re.findall(r"<style\b", page)) == 1
        nonces.append(nonce)
    assert nonces[0] != nonces[1]


def test_page_has_nothing_the_csp_would_block():
    page = cp.INDEX_HTML
    assert not re.search(r"\sstyle\s*=", page), "inline style attributes need 'unsafe-inline'"
    assert not re.search(r"\son[a-z]+\s*=\s*[\"']", page), "inline event handlers need 'unsafe-inline'"
    assert not re.search(r"(src|href)\s*=\s*[\"']?https?:", page), "no external resources"


# --- Host / Origin ---------------------------------------------------------

@pytest.mark.parametrize("host", ["evil.example", "evil.example:{port}", "127.0.0.1:1",
                                  "127.0.0.1.evil.example:{port}", "10.0.0.5:{port}"])
def test_foreign_host_header_is_refused(panel, host):
    host = host.format(port=panel)
    for method, path in (("GET", "/"), ("GET", "/api/status"), ("POST", "/api/nope")):
        status, _h, _b = _request(panel, method, path, host=host, headers=_auth(),
                                  body=b"{}" if method == "POST" else None)
        assert status == 403, f"{method} {path} with Host: {host}"


@pytest.mark.parametrize("host", ["127.0.0.1:{port}", "localhost:{port}", "LOCALHOST:{port}", "[::1]:{port}"])
def test_loopback_host_header_is_accepted(panel, host):
    status, _h, _b = _request(panel, "GET", "/api/status", host=host.format(port=panel),
                              headers=_auth())
    assert status == 200


@pytest.mark.parametrize("extra", [
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Origin": "http://127.0.0.1:1"},
])
def test_cross_site_post_is_refused_even_with_the_token(panel, extra):
    status, _h, body = _request(panel, "POST", "/api/nope", headers=_auth(extra), body=b"{}")
    assert status == 403
    assert json.loads(body)["error"] == "cross-site request refused"


def test_same_origin_and_non_browser_posts_pass_the_guards(panel):
    for extra in ({}, {"Origin": f"http://127.0.0.1:{panel}", "Sec-Fetch-Site": "same-origin"}):
        status, _h, body = _request(panel, "POST", "/api/nope", headers=_auth(extra), body=b"{}")
        assert status == 404 and "no route" in json.loads(body)["error"]  # reached the router


# --- token out of the URL, human confirmation ------------------------------

def test_page_loads_without_a_token_and_never_contains_it(panel):
    status, _h, body = _request(panel, "GET", "/")
    assert status == 200 and TOKEN not in body.decode("utf-8")
    assert _request(panel, "GET", "/api/status")[0] == 403  # the API is still gated


def test_page_moves_the_token_out_of_the_url():
    page = cp.INDEX_HTML
    assert "sessionStorage.setItem(TOKEN_KEY" in page
    assert "history.replaceState" in page and "qs.delete('token')" in page
    # the token goes out in the header only: no request URL is built with it
    assert not re.search(r"fetch\([^)]*token=", page)
    assert "'X-Panel-Token':TOKEN" in page


def test_page_only_sends_confirm_after_a_typed_confirmation():
    page = re.sub(r"^\s*//.*$", "", cp.INDEX_HTML, flags=re.M)  # code, not its comments
    assert "confirm:'YES'" not in page, "confirm must not be part of the default request body"
    sends = [m.start() for m in re.finditer(r"body\.confirm='YES'", page)]
    assert len(sends) == 2  # bypass mode, profile escalation
    for pos in sends:
        asked = page.rfind("await askYes(", 0, pos)
        assert asked != -1 and pos - asked < 400, "confirm is set without asking the human"
        assert "return;" in page[asked:pos], "a declined confirmation must abort the request"
    assert "inp.value==='YES'" in page and "id=confirminput" in page
