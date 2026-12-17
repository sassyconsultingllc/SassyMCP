"""Name allowlist for project / channel / session id / memory key, and the
crosslink sender-id contract.

Regression for a channel persisted as "joint\\n$(calc)" via the offline
handoff, and for handoff paths that posted under a hard-coded sender instead
of the caller's session_id. All DBs live under tmp_path.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer

import pytest

from sassymcp import _names
from sassymcp._db import open_db
from sassymcp.modules import coordination, crosslink, memory, offline

BAD_NAMES = [
    "joint\n$(calc)",          # the record seen in the wild
    "joint\n",                 # trailing newline ($ would match before it)
    "$(calc)",
    "`id`",
    "a;rm -rf ~",
    "a b",
    "a|b",
    "a&b",
    "a'b",
    'a"b',
    "a\x00b",
    "a\rb",
    "a\x1b[31m",
    "../etc",
    "a/b",
    "a\\b",
    "Joint",                   # uppercase refused, not folded
    "-leading-dash",
    "_leading_underscore",
    "",
    "a" * 65,
    "café",               # non-ASCII
    "a’b",                # smart quote (PowerShell string terminator)
    "ａ",                  # fullwidth 'a'
]

GOOD_NAMES = ["joint", "task-handoff", "default", "coordination",
              "claude-project-sassytalk", "sassymcp-1a2b3c", "a", "0",
              "w0", "sender_1", "a" * 64]


# ── the validator itself ──────────────────────────────────────────────

@pytest.mark.parametrize("bad", BAD_NAMES)
def test_validate_name_rejects(bad):
    with pytest.raises(_names.InvalidNameError):
        _names.validate_name(bad, "channel")


@pytest.mark.parametrize("good", GOOD_NAMES)
def test_validate_name_accepts(good):
    assert _names.validate_name(good) == good


def test_validate_name_rejects_non_str():
    for v in (None, 1, b"joint", ["joint"]):
        with pytest.raises(_names.InvalidNameError):
            _names.validate_name(v)


def test_allow_empty_only_when_asked():
    assert _names.validate_name("", allow_empty=True) == ""
    with pytest.raises(_names.InvalidNameError):
        _names.validate_name("")


def test_error_message_escapes_control_chars():
    with pytest.raises(_names.InvalidNameError) as ei:
        _names.validate_name("joint\n$(calc)", "channel")
    msg = str(ei.value)
    assert "\n" not in msg and "\\n" in msg


def test_error_message_is_bounded():
    with pytest.raises(_names.InvalidNameError) as ei:
        _names.validate_name("A" * 1_000_000)
    assert len(str(ei.value)) < 400


def test_validate_key():
    for good in ("task_offline_joint_state", "pattern_tls_native_certs",
                 "task_v1.2_upgrade_state", "a" * 128):
        assert _names.validate_key(good) == good
    for bad in ("task_offline_joint\n$(calc)_state", "Task", "a" * 129, "",
                "k ey", "k/ey", ".hidden"):
        with pytest.raises(_names.InvalidNameError):
            _names.validate_key(bad)


def test_slugify_always_yields_valid_fragment():
    for text in ("Fix the $(calc) bug\nnow", "   ", "", "!!!", "Ünïcödé",
                 "a" * 500, "_x_"):
        s = _names.slugify(text)
        assert _names.validate_key(s) == s
        assert len(s) <= 40


# ── fixtures ──────────────────────────────────────────────────────────

@pytest.fixture()
def iso(tmp_path, monkeypatch):
    db = tmp_path / "crosslink.db"
    monkeypatch.setattr(crosslink, "DB_PATH", db)
    monkeypatch.setattr(coordination, "DB_PATH", db)
    monkeypatch.setattr(memory, "MEMORY_DB", tmp_path / "memory.db")
    return tmp_path


class _FakeServer:
    """Captures @server.tool() registrations so tools can be called directly."""

    def __init__(self):
        self.tools = {}

    def tool(self, *a, **k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture()
def tools(iso, monkeypatch):
    srv = _FakeServer()
    monkeypatch.setattr(memory, "_memory", memory.MemoryStore())
    crosslink.register(srv)
    memory.register(srv)
    offline.register(srv)
    return srv.tools


def _rows(db):
    conn = open_db(db)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM messages ORDER BY id")]
    conn.close()
    return rows


# ── crosslink store layer ─────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["joint\n$(calc)", "$(calc)", "Joint", "a" * 65])
def test_post_message_refuses_bad_channel_and_writes_nothing(iso, bad):
    with pytest.raises(ValueError):
        crosslink._post_message("ok-sender", bad, "x")
    with pytest.raises(ValueError):
        crosslink._post_message(bad, "default", "x")
    crosslink._ensure_db()
    assert _rows(iso / "crosslink.db") == []


def test_register_and_read_refuse_bad_ids(iso):
    with pytest.raises(ValueError):
        crosslink._register_session("x\n$(id)")
    with pytest.raises(ValueError):
        crosslink._read_messages("ok", "joint\n$(calc)")
    with pytest.raises(ValueError):
        crosslink._read_messages("o'k", "default")


# ── crosslink_send honors the caller's session_id ─────────────────────

def test_crosslink_send_uses_passed_session_id(tools, iso):
    r = tools["sassy_crosslink_send"](payload="hi", channel="coordination",
                                      session_id="claude-project-sassytalk")
    assert r["session_id"] == "claude-project-sassytalk"
    rows = _rows(iso / "crosslink.db")
    assert [m["session_id"] for m in rows] == ["claude-project-sassytalk"]


def test_crosslink_send_generates_only_when_empty(tools, iso):
    r = tools["sassy_crosslink_send"](payload="hi")
    assert r["session_id"].startswith("sassymcp-")
    assert _names.is_valid_name(r["session_id"])


@pytest.mark.parametrize("bad", ["Claude Desktop", "x\n$(id)", "a" * 65])
def test_crosslink_send_refuses_invalid_id_instead_of_replacing(tools, iso, bad):
    with pytest.raises(ValueError):
        tools["sassy_crosslink_send"](payload="hi", session_id=bad)
    crosslink._ensure_db()
    assert _rows(iso / "crosslink.db") == []


def test_crosslink_recv_marks_read_for_passed_session(tools, iso):
    tools["sassy_crosslink_send"](payload="hi", channel="c1", session_id="sender-a")
    got = tools["sassy_crosslink_recv"](session_id="reader-b", channel="c1")
    assert got["count"] == 1 and got["messages"][0]["session_id"] == "sender-a"
    assert tools["sassy_crosslink_recv"](session_id="reader-b", channel="c1")["count"] == 0


def test_broadcast_skips_legacy_junk_channel(tools, iso):
    crosslink._ensure_db()
    conn = open_db(iso / "crosslink.db")
    conn.execute("INSERT INTO messages (session_id,channel,payload,created_at) "
                 "VALUES ('legacy','joint\n$(calc)','old','2026-12-09T00:00:00+00:00')")
    conn.commit()
    conn.close()
    tools["sassy_crosslink_send"](payload="x", channel="ok-chan", session_id="s1")
    r = tools["sassy_crosslink_broadcast"](payload="all", session_id="s1")
    assert r["broadcast_to"] == ["ok-chan"]
    assert r["skipped_invalid_channels"] == ["joint\n$(calc)"]


# ── memory ────────────────────────────────────────────────────────────

def test_remember_refuses_bad_key_and_project(iso):
    store = memory.MemoryStore()
    with pytest.raises(ValueError):
        store.remember("task_offline_joint\n$(calc)_state", "v")
    with pytest.raises(ValueError):
        store.remember("ok_key", "v", project="sassy talk")
    assert store.search() == []


def test_project_filters_validated(iso):
    store = memory.MemoryStore()
    for call in (lambda: store.search(project="$(calc)"),
                 lambda: store.get_milestones(project="a\nb"),
                 lambda: store.log_milestone("e", project="A"),
                 lambda: store.context_load(project="x y")):
        with pytest.raises(ValueError):
            call()
    store.remember("k1", "v", project="sassytalk")
    assert [m["key"] for m in store.search(project="sassytalk")] == ["k1"]


def test_legacy_junk_key_still_recallable_and_forgettable(iso):
    """recall/forget stay permissive so a pre-validation record can be removed."""
    junk = "task_offline_joint\n$(calc)_state"
    store = memory.MemoryStore()
    conn = open_db(memory.MEMORY_DB)
    conn.execute("INSERT INTO memories (key,value,created_at,updated_at) VALUES (?,?,0,0)",
                 (junk, "{}"))
    conn.commit()
    conn.close()
    assert store.recall(junk)["key"] == junk
    assert store.forget(junk) is True


def test_memory_handoff_validates_and_honors_session_id(tools, iso):
    r = tools["sassy_memory_handoff"](task="Fix $(calc) in\nhandoff", project="sassytalk",
                                      session_id="claude-project-sassytalk")
    assert r["memory_key"] == "task_fix_calc_in_handoff_sassytalk_state"
    assert r["crosslink_posted"] is True
    rows = _rows(iso / "crosslink.db")
    assert rows[-1]["session_id"] == "claude-project-sassytalk"
    assert rows[-1]["channel"] == "task-handoff"
    assert json.loads(rows[-1]["payload"])["session_id"] == "claude-project-sassytalk"


def test_memory_handoff_default_sender_unchanged(tools, iso):
    tools["sassy_memory_handoff"](task="t", project="sassytalk")
    assert _rows(iso / "crosslink.db")[-1]["session_id"] == "memory"


@pytest.mark.parametrize("kw", [{"project": "joint\n$(calc)"},
                                {"project": "Sassy Talk"},
                                {"session_id": "x;id"}])
def test_memory_handoff_refuses_before_writing(tools, iso, kw):
    with pytest.raises(ValueError):
        tools["sassy_memory_handoff"](task="t", **kw)
    assert memory._memory.search() == []
    crosslink._ensure_db()
    assert _rows(iso / "crosslink.db") == []


# ── offline handoff ───────────────────────────────────────────────────

@pytest.fixture()
def no_models(monkeypatch):
    monkeypatch.setattr(offline._netstate, "fallback_ready",
                        lambda: {"ready": False, "chosen": None, "reason": "none"})
    monkeypatch.setattr(offline._netstate, "snapshot", lambda: {"link": "offline"})


@pytest.mark.parametrize("bad", ["joint\n$(calc)", "$(calc)", "joint;calc", "Joint"])
def test_offline_handoff_refuses_bad_channel(tools, iso, no_models, bad):
    r = asyncio.run(tools["sassy_offline_handoff"](task="t", channel=bad))
    assert "error" in r and "channel" in r["error"]
    assert memory.MemoryStore().search() == []
    crosslink._ensure_db()
    assert _rows(iso / "crosslink.db") == []


def test_offline_handoff_honors_session_id_and_quotes_env(tools, iso, no_models, monkeypatch):
    monkeypatch.setattr(offline._netstate, "fallback_ready", lambda: {
        "ready": True, "reason": "", "chosen": {"model": "evil$(id):7b", "backend": "ollama"}})
    r = asyncio.run(tools["sassy_offline_handoff"](task="t", channel="joint",
                                                   session_id="claude-project-sassytalk"))
    assert r["crosslink_posted"] and r["memory_written"]
    rows = _rows(iso / "crosslink.db")
    assert rows[-1]["session_id"] == "claude-project-sassytalk"
    assert rows[-1]["channel"] == "joint"
    assert "HERMES_MODEL='evil$(id):7b'" in r["launch"]["env"]


def test_offline_handoff_bad_session_id(tools, iso, no_models):
    r = asyncio.run(tools["sassy_offline_handoff"](task="t", session_id="a b"))
    assert "session_id" in r["error"]


# ── coordination + HTTP API ───────────────────────────────────────────

def test_delegate_refuses_bad_peer(iso):
    with pytest.raises(ValueError):
        coordination.delegate_task("peer\n$(id)", "t")
    with pytest.raises(ValueError):
        coordination.delegate_task("peer-1", "t", channel="x y")


@pytest.fixture()
def http_api(iso, monkeypatch):
    monkeypatch.setattr(crosslink, "_auth_token", None)
    srv = HTTPServer(("127.0.0.1", 0), crosslink._Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_http_api_returns_400_on_bad_names(http_api, iso):
    code, body = _post(http_api + "/messages",
                       {"session_id": "s1", "channel": "joint\n$(calc)", "payload": "x"})
    assert code == 400 and "channel" in body["error"]
    code, body = _post(http_api + "/sessions", {"session_id": "Bad Id"})
    assert code == 400
    code, body = _post(http_api + "/messages",
                       {"session_id": "s1", "channel": "ok", "payload": "x"})
    assert code == 201 and body["session_id"] == "s1"
    try:
        urllib.request.urlopen(http_api + "/messages?channel=a%0Ab", timeout=5)
        raise AssertionError("expected 400")
    except urllib.error.HTTPError as e:
        assert e.code == 400
