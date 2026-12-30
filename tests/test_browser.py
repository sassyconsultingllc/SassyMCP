# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""sassy_browser_* against a real browser and a local site.

Runs wherever a Chromium-family browser is installed, which includes the
Linux, Windows and macOS CI runners.
"""
import http.server
import os
import threading

import pytest
from mcp.server.fastmcp import FastMCP

from sassymcp import _cdp
from sassymcp.modules import browser as b

EXE = _cdp.find_browser()
needs_browser = pytest.mark.skipif(not EXE, reason="needs Chrome, Chromium, Brave or Edge")

PAGES = {
    "/": """<title>Home</title><h1>Hello</h1>
<label>Name <input id=n value=old></label>
<input type=password aria-label=Password>
<select aria-label=Color><option>Red<option value=g>Green</select>
<button onclick="document.title=document.querySelector('#n').value+'/'+document.querySelector('select').value">Go</button>
<button onclick="document.title='answer '+confirm('Delete it?')">Ask</button>
<a href=/two>Second</a> <a href=/two target=_blank>Popup</a>
<form action=/two><input aria-label=Query name=q></form>
<input type=file aria-label=File style="display:none" onchange="document.title=this.files[0].name">
<div style="position:relative;width:200px"><button>Under</button>
<div style="position:absolute;inset:0;background:red">Cover</div></div>
<iframe src=/frame></iframe><div id=h></div>
<script>h.attachShadow({mode:'open'}).innerHTML='<button>Shadow</button>';
h.shadowRoot.firstChild.onclick=()=>document.title='shadow'</script>""",
    "/two": "<title>Two</title><p>second page",
    "/frame": "<button onclick=\"parent.document.title='frame'\">Framed</button>",
}


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0], "").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def tools(monkeypatch, tmp_path):
    settings = {"browser.allowPrivate": True, "browser.profile": "test"}
    monkeypatch.setattr(b, "_cfg", lambda key, default: settings.get(key, default))
    monkeypatch.setattr(b, "BROWSER_DIR", tmp_path / "browser")
    monkeypatch.setattr(b, "BROWSER_DOWNLOADS", tmp_path / "downloads")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        monkeypatch.setattr(b, "_EXTRA_ARGS", ("--no-sandbox",))  # Chrome refuses root otherwise
    ctl = b.Controller()
    monkeypatch.setattr(b, "_ctl", ctl)
    server = FastMCP("t-browser")
    b.register(server)
    fns = {k.removeprefix("sassy_browser_"): t.fn for k, t in server._tool_manager._tools.items()}
    fns["settings"] = settings
    fns["ctl"] = ctl
    yield fns
    ctl.stop()


@pytest.fixture(scope="module")
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def _refs(tools):
    return {e["name"]: e["ref"] for e in tools["snapshot"]()["elements"]}


@needs_browser
def test_fill_and_click(tools, site):
    assert tools["open"](url=site + "/")["title"] == "Home"
    r = _refs(tools)
    tools["type"](ref=r["Name"], text="Zo\u00eb \u4e2d")
    tools["type"](ref=r["Color"], text="Green")
    assert tools["click"](ref=r["Go"])["title"] == "Zo\u00eb \u4e2d/g"
    assert tools["click"](ref=r["Shadow"])["title"] == "shadow"
    assert tools["click"](ref=r["Framed"])["title"] == "frame"
    assert tools["type"](ref=r["Query"], text="hi", submit=True)["url"].endswith("/two?q=hi")
    with pytest.raises(b.BrowserError, match="stale"):
        tools["click"](ref=r["Go"])


@needs_browser
def test_passwords_need_the_redacted_parameter(tools, site):
    tools["open"](url=site + "/")
    r = _refs(tools)
    with pytest.raises(b.BrowserError, match="secret"):
        tools["type"](ref=r["Password"], text="hunter2")
    tools["type"](ref=r["Password"], secret="hunter2")
    snap = tools["snapshot"]()
    assert "hunter2" not in str(snap)
    assert next(e for e in snap["elements"] if e["name"] == "Password")["value"] == "(set)"


@needs_browser
def test_confirmations_are_declined_unless_accepted(tools, site):
    tools["open"](url=site + "/")
    ref = _refs(tools)["Ask"]
    out = tools["click"](ref=ref)
    assert out["title"] == "answer false" and "dismissed" in out["notes"][0]
    assert "Delete it?" in out["page_said_untrusted"][0]
    assert tools["click"](ref=ref, accept_dialog=True)["title"] == "answer true"


@needs_browser
def test_covered_control_is_not_clicked(tools, site):
    tools["open"](url=site + "/")
    with pytest.raises(b.BrowserError, match="covered"):
        tools["click"](ref=_refs(tools)["Under"])


@needs_browser
def test_popup_becomes_active_and_tabs_close(tools, site):
    tools["open"](url=site + "/")
    assert tools["click"](ref=_refs(tools)["Popup"])["title"] == "Two"
    tabs = tools["tabs"]()["tabs"]
    assert len(tabs) == 2
    popup = next(t for t in tabs if t["active"])
    left = tools["tabs"](action="close", tab_id=popup["tab_id"])["tabs"]
    assert [t["title"] for t in left] == ["Home"]


@needs_browser
def test_private_addresses_are_blocked_on_every_navigation(tools, site):
    tools["open"](url=site + "/")
    refs = _refs(tools)
    tools["settings"]["browser.allowPrivate"] = False
    with pytest.raises(b.BrowserError, match="allowPrivate"):
        tools["open"](url=site + "/two")
    out = tools["click"](ref=refs["Second"])  # a link, not a URL we were given
    assert "blocked" in out["notes"][0]
    assert "second page" not in tools["snapshot"]()["text"]
    with pytest.raises(b.BrowserError):
        tools["open"](url="file:///etc/passwd")


@needs_browser
def test_upload_and_screenshot(tools, site, tmp_path):
    tools["open"](url=site + "/")
    ref = _refs(tools)["File"]
    f = tmp_path / "app.txt"
    f.write_text("x")
    assert tools["upload"](ref=ref, path=str(f))["title"] == "app.txt"
    with pytest.raises(b.BrowserError, match="refused"):
        tools["upload"](ref=ref, path=os.path.expanduser("~/.ssh/id_ed25519"))
    shot = tmp_path / "s.jpg"
    out = tools["screenshot"](save_path=str(shot))
    from PIL import Image
    assert list(Image.open(shot).size) == out["size"]


@needs_browser
def test_cookies_survive_a_restart_and_no_port_is_open(tools, site):
    import psutil
    tools["open"](url=site + "/")
    ctl = tools["ctl"]
    proc = psutil.Process(ctl.browser.proc.pid)
    listening = [c for p in [proc, *proc.children(recursive=True)]
                 for c in p.net_connections(kind="tcp") if c.status == psutil.CONN_LISTEN]
    assert not listening
    ctl.call(ctl.tab(), "Runtime.evaluate",
             {"expression": "document.cookie='who=me; max-age=9999'"})
    assert tools["stop"]() == {"stopped": True}
    tools["open"](url=site + "/")
    got = ctl.call(ctl.tab(), "Runtime.evaluate", {"expression": "document.cookie"})
    assert got["result"]["value"] == "who=me"


@needs_browser
def test_profile_in_use_is_explained(tools, site, monkeypatch):
    tools["open"](url=site + "/")
    second = b.Controller()
    monkeypatch.setattr(b, "_ctl", second)
    try:
        with pytest.raises(b.BrowserError, match="in use"):
            tools["open"](url=site + "/")
    finally:
        second.stop()


def test_browser_profiles_are_unreadable_to_file_tools():
    from sassymcp._paths import BROWSER_DIR, BROWSER_DOWNLOADS
    from sassymcp.modules._security import is_sensitive_read_path
    assert is_sensitive_read_path(BROWSER_DIR / "default" / "Default" / "Cookies")[0]
    assert not is_sensitive_read_path(BROWSER_DOWNLOADS / "report.pdf")[0]


@pytest.mark.parametrize("name", ["../x", "", "a/b", ".hidden"])
def test_profile_name_cannot_leave_its_directory(monkeypatch, name):
    monkeypatch.setattr(b, "_cfg", lambda key, default: name)
    with pytest.raises(b.BrowserError):
        b.Controller._profile_dir()


@pytest.mark.parametrize("cut", [None, -6])
def test_secret_inside_a_batch_stays_out_of_the_audit_log(cut):
    import json

    from sassymcp.modules.audit import _mask_args
    ops = json.dumps([{"tool": "sassy_browser_type", "args": {"ref": "e1", "secret": 'hun"ter2-long'}}])
    masked = _mask_args({"operations": ops[:cut]})["operations"]
    assert "ter2" not in masked and "sassy_browser_type" in masked
