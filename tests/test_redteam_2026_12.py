# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the December 2026 red-team findings.

Each test pins one confirmed issue:
  1. SSRF: validate_url accepted 0.0.0.0, IPv4-mapped / NAT64 / 6to4 IPv6,
     CGNAT (incl. Tailscale 100.64/10) and multicast targets.
  2. SSRF: web/http tools followed redirects without re-validating the hop.
  3. GitHub confused deputy: dot segments in tool arguments were normalized
     by httpx into a different endpoint (e.g. gh_delete_file path=".." became
     DELETE /repos/{owner}/{repo}).
  4. Crosslink: read receipts matched by substring ("a" counted as read once
     "ab" read a message); unauthenticated non-loopback bind was allowed.
  5. Memory search: '%' / '_' in queries acted as wildcards; tag filters
     matched substrings.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from sassymcp.modules import _security
from sassymcp.modules._github_client import GitHubAPIError, _safe_api_path


# ── 1. private address classification ──────────────────────────────────
@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:8080/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:7f00:1]/",
        "http://[64:ff9b::a9fe:a9fe]/",  # NAT64 -> 169.254.169.254
        "http://[2002:7f00:1::]/",  # 6to4 -> 127.0.0.1
        "http://100.99.213.97/",  # CGNAT / Tailscale
        "http://224.0.0.1/",
        "http://[::]/",
        "http://198.18.0.1/",
    ],
)
def test_validate_url_blocks_embedded_and_special_ranges(url):
    ok, err = _security.validate_url(url)
    assert not ok, url
    assert "private" in (err or "")


@pytest.mark.parametrize("url", ["http://1.1.1.1/", "https://[2606:4700:4700::1111]/"])
def test_validate_url_allows_public_literals(url):
    assert _security.validate_url(url) == (True, None)


# ── 2. redirects are re-validated ───────────────────────────────────────
def test_safe_async_client_blocks_redirect_into_private_space():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "1.1.1.1":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, text="metadata!")

    async def run():
        async with _security.safe_async_client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            await c.get("http://1.1.1.1/")

    with pytest.raises(_security.BlockedURLError):
        asyncio.run(run())


def test_safe_async_client_allows_public_redirect():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "http://1.0.0.1/end"})
        return httpx.Response(200, text="ok")

    async def run():
        async with _security.safe_async_client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await c.get("http://1.1.1.1/start")

    r = asyncio.run(run())
    assert r.status_code == 200 and str(r.url) == "http://1.0.0.1/end"


def test_safe_urlopen_rejects_blocked_initial_url():
    import urllib.request

    with pytest.raises(_security.BlockedURLError):
        _security.safe_urlopen(urllib.request.Request("http://127.0.0.1:1/"), timeout=1)


# ── 3. GitHub path segments ────────────────────────────────────────────
@pytest.mark.parametrize(
    "path",
    [
        "repos/o/r/contents/..",
        "repos/o/r/branches/x/../../../protection",
        "repos/o/r/labels/%2e%2e",
        "repos/o/r/git/refs/tags/./x",
    ],
)
def test_github_dot_segments_rejected(path):
    with pytest.raises(GitHubAPIError):
        _safe_api_path(path)


def test_github_path_encodes_query_and_fragment_chars():
    assert _safe_api_path("repos/o/r/contents/src/a#b?.py") == "repos/o/r/contents/src/a%23b%3F.py"
    assert _safe_api_path("repos/o/r/labels/bug fix") == "repos/o/r/labels/bug%20fix"
    assert _safe_api_path("repos/o/r/git/refs/heads/feature/x") == "repos/o/r/git/refs/heads/feature/x"


# ── 4. crosslink ───────────────────────────────────────────────────────
@pytest.fixture()
def xl(tmp_path, monkeypatch):
    from sassymcp.modules import crosslink

    monkeypatch.setattr(crosslink, "DB_PATH", tmp_path / "crosslink.db")
    return crosslink


def test_crosslink_read_receipts_are_exact(xl):
    xl._post_message("sender", "chan", "hello")
    assert len(xl._read_messages("ab", "chan")) == 1
    # "a" is a substring of "ab" but a different reader: it must still see the message
    assert len(xl._read_messages("a", "chan")) == 1
    assert len(xl._read_messages("a", "chan")) == 0
    # LIKE wildcards in a reader id never reach the query: name
    # validation (PR #65) refuses "%" as a session_id outright
    from sassymcp._names import InvalidNameError

    with pytest.raises(InvalidNameError):
        xl._read_messages("%", "chan")


def test_crosslink_limit_is_bounded_and_parsed(xl):
    for i in range(3):
        xl._post_message("s", "c", f"m{i}")
    assert len(xl._read_messages("r", "c", limit="2")) == 2
    assert len(xl._read_messages("r2", "c", limit="not-a-number")) == 3


def test_crosslink_refuses_unauthenticated_lan_bind(xl, monkeypatch):
    monkeypatch.delenv("SASSYMCP_CROSSLINK_TOKEN", raising=False)

    class _S:
        def __init__(self):
            self.tools = {}

        def tool(self, *a, **k):
            def deco(fn):
                self.tools[fn.__name__] = fn
                return fn

            return deco

    s = _S()
    xl.register(s)
    r = s.tools["sassy_crosslink_start"](port=0, bind="0.0.0.0", token="")
    assert "error" in r and "without a token" in r["error"]
    r = s.tools["sassy_crosslink_start"](port=0, bind="0.0.0.0", token="short")
    assert "error" in r and "16" in r["error"]


# ── 5. memory search ───────────────────────────────────────────────────
@pytest.fixture()
def mem(tmp_path, monkeypatch):
    from sassymcp.modules import memory

    monkeypatch.setattr(memory, "MEMORY_DB", tmp_path / "memory.db")
    return memory.MemoryStore()


def test_memory_search_wildcards_are_literal(mem):
    mem.remember("a", "100% done", tags=["tls"])
    mem.remember("b", "nothing here", tags=["mtls", "tls-old"])
    assert [m["key"] for m in mem.search(query="%")] == ["a"]
    assert mem.search(query="_") == []


def test_memory_tag_filter_is_exact(mem):
    mem.remember("a", "x", tags=["tls"])
    mem.remember("b", "y", tags=["mtls", "tls-old"])
    assert [m["key"] for m in mem.search(tags=["tls"])] == ["a"]
