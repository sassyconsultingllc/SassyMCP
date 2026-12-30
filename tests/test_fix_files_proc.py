# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the process / subprocess audit findings.

Covers: sassy_linux_exec timeout, pipe deadlock, long lines, output cap and
ssh option injection; sassy_env_set / sassy_env_get guards; children leaked
on timeout and inheriting stdin; host validation; return shapes through a
real FastMCP; kill guards; per-platform Hermes launch; combo grep parsing.

The "ssh client" is a local stand-in script, so nothing leaves the machine.
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import time

import psutil
import pytest
from mcp.server.fastmcp import FastMCP

from sassymcp.modules import (
    combos,
    linux,
    network_audit,
    offline,
    process_manager,
    security_audit,
    state_manager,
    utility,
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


def _live_children() -> list[psutil.Process]:
    return [c for c in psutil.Process().children(recursive=True)
            if c.is_running() and c.status() != psutil.STATUS_ZOMBIE]


# ── 3. sassy_linux_exec ───────────────────────────────────────────────

_FAKE_SSH = r'''
import json, os, sys, time
mode = os.environ.get("FAKE_SSH_MODE", "")
if mode == "sleep":
    print("started", flush=True)
    time.sleep(8)
elif mode == "stderr":
    sys.stderr.write("e" * 300_000 + "\n")
    sys.stderr.flush()
    print("done")
elif mode == "longline":
    sys.stdout.write("x" * 200_000 + "\nend\n")
elif mode == "flood":
    sys.stdout.write(("y" * 99 + "\n") * 30_000)
else:
    marker = os.environ.get("FAKE_SSH_MARKER")
    if marker:
        open(marker, "w").write("ran")
    print(json.dumps(sys.argv[1:]))
'''


@pytest.fixture()
def ssh(tmp_path, monkeypatch):
    """Point sassy_linux_exec at a local stand-in for the ssh client."""
    script = tmp_path / "fakessh"
    script.write_text(f"#!{sys.executable}\n{_FAKE_SSH}")
    script.chmod(0o755)
    monkeypatch.setattr(linux, "PLINK_PATH", str(script))
    monkeypatch.setattr(linux._platform, "IS_WINDOWS", False)
    for name in ("SSH_SESSION", "SSH_PASS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SSH_HOST", "h.example")
    monkeypatch.setenv("SSH_USER", "u")
    monkeypatch.setenv("SSH_KEY", str(tmp_path / "id_key"))
    monkeypatch.setenv("FAKE_SSH_MARKER", str(tmp_path / "ran.marker"))
    exec_tool = _tools(linux)["sassy_linux_exec"]

    def run(mode: str, timeout_seconds: int = 20) -> str:
        monkeypatch.setenv("FAKE_SSH_MODE", mode)
        return asyncio.run(asyncio.wait_for(exec_tool("uptime", timeout_seconds), 30))

    run.marker = tmp_path / "ran.marker"
    run.setenv = monkeypatch.setenv
    return run


@pytest.mark.skipif(os.name == "nt", reason="stand-in ssh client is a POSIX script")
class TestLinuxExec:
    def test_timeout_covers_the_whole_command_and_kills_it(self, ssh):
        t0 = time.monotonic()
        out = ssh("sleep", timeout_seconds=1)
        elapsed = time.monotonic() - t0
        assert elapsed < 5, f"timeout_seconds=1 took {elapsed:.1f}s"
        assert "timed out after 1s" in out
        assert "started" in out, "output captured before the timeout is still returned"
        assert _live_children() == []

    def test_large_stderr_does_not_deadlock(self, ssh):
        out = ssh("stderr")
        assert out.splitlines()[0] == "done"
        assert "STDERR: " + "e" * 100 in out

    def test_line_longer_than_64k_is_returned(self, ssh):
        out = ssh("longline")
        assert "x" * 200_000 in out and out.rstrip().endswith("end")

    def test_output_is_capped_and_reports_what_was_dropped(self, ssh):
        out = ssh("flood")  # 3,000,000 bytes
        assert len(out) < 1_100_000
        assert "2000000 bytes" in out and "dropped" in out

    def test_double_dash_precedes_the_destination(self, ssh):
        argv = json.loads(ssh("argv").splitlines()[0])
        assert argv[-3:] == ["--", "u@h.example", "uptime"]

    @pytest.mark.parametrize("name,value", [
        ("SSH_HOST", "-oProxyCommand=touch /tmp/pwned"),
        ("SSH_USER", "-oProxyCommand=x"),
        ("SSH_SESSION", "-oProxyCommand=x"),
    ])
    def test_option_like_values_are_rejected(self, ssh, name, value):
        ssh.setenv(name, value)
        out = ssh("argv")
        assert out.startswith("ERROR") and name in out
        assert not ssh.marker.exists(), "the client must not be started"


# ── 3. environment variable tools ─────────────────────────────────────

@pytest.fixture()
def env_tools():
    return _tools(utility)


@pytest.mark.parametrize("name", [
    "SSH_SESSION", "SSH_HOST", "ssh_pass", "GIT_SSH", "GIT_SSH_COMMAND", "PATH", "Path",
    "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "PYTHONSTARTUP",
    "SASSYMCP_HOME", "HOME", "A=B", "1ABC", "", "A B", "X\nY",
])
def test_env_set_refuses_dangerous_and_malformed_names(env_tools, monkeypatch, name):
    monkeypatch.setattr(utility.os, "environ", dict(os.environ))  # never the real one
    before = dict(utility.os.environ)
    r = env_tools["sassy_env_set"](name, "attacker")
    assert "error" in r
    assert utility.os.environ == before


def test_env_set_still_sets_ordinary_names(env_tools, monkeypatch):
    monkeypatch.setattr(utility.os, "environ", dict(os.environ))
    assert env_tools["sassy_env_set"]("MY_APP_MODE", "dev")["set"] == "MY_APP_MODE"
    assert utility.os.environ["MY_APP_MODE"] == "dev"


@pytest.mark.parametrize("name", ["GH_PAT", "DB_PASS", "MY_PWD", "X_AUTH", "PGPASSWORD",
                                  "SSH_PASS", "API_TOKEN", "AWS_SECRET_ACCESS_KEY"])
def test_env_get_masks_secret_names(env_tools, monkeypatch, name):
    monkeypatch.setenv(name, "s3cr3t-value-123456")
    r = env_tools["sassy_env_get"](name)
    assert "s3cr3t-value-123456" not in json.dumps(r)
    assert "s3cr3t-value-123456" not in json.dumps(env_tools["sassy_env_list"](name))


@pytest.mark.parametrize("name,value", [("PATH", "/usr/local/bin:/usr/bin"),
                                        ("AUTHOR_NAME", "someone"),
                                        ("COMPAT_MODE", "1"), ("LANG", "C.UTF-8")])
def test_env_get_does_not_mask_ordinary_names(env_tools, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert env_tools["sassy_env_get"](name) == {"name": name, "value": value}


def test_env_get_masks_credentials_inside_url_values(env_tools, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://admin:hunter2@db.internal:5432/app")
    r = env_tools["sassy_env_get"]("DATABASE_URL")
    assert "hunter2" not in r["value"] and "db.internal:5432/app" in r["value"]
    listed = env_tools["sassy_env_list"]("DATABASE_URL")["variables"]["DATABASE_URL"]
    assert "hunter2" not in listed


# ── 4. timeouts kill the child; stdin is not inherited ────────────────

def test_audit_tool_timeout_kills_child_and_returns_a_message(monkeypatch):
    tools = _tools(security_audit)
    monkeypatch.setattr(security_audit._platform, "pick",
                        lambda **_kw: [sys.executable, "-c", "import time; time.sleep(60)"])
    real_wait_for = asyncio.wait_for
    # The tool's own budget is 15 s; shrink every wait so the test is fast.
    monkeypatch.setattr(asyncio, "wait_for", lambda aw, timeout=None: real_wait_for(aw, timeout=1))

    async def go():
        out = await tools["sassy_firewall_status"]()
        return out, _live_children()

    out, alive = asyncio.run(go())
    assert "timed out" in out
    assert alive == [], "the timed-out child must be killed and reaped"


@pytest.mark.skipif(os.name == "nt", reason="fd-level stdin swap is POSIX-only here")
@pytest.mark.parametrize("mod,tool", [(security_audit, "sassy_firewall_status"),
                                      (network_audit, "sassy_arp_table")])
def test_children_do_not_inherit_the_servers_stdin(monkeypatch, mod, tool):
    """Over stdio the server's stdin IS the MCP channel: a child that reads
    it swallows protocol bytes. Children must get /dev/null."""
    probe = ("import os; s = os.fstat(0); n = os.stat(os.devnull); "
             "print('devnull' if (s.st_dev, s.st_ino) == (n.st_dev, n.st_ino) else 'inherited')")
    monkeypatch.setattr(mod._platform, "pick", lambda **_kw: [sys.executable, "-c", probe])
    tools = _tools(mod)
    r, w = os.pipe()
    saved = os.dup(0)
    try:
        os.dup2(r, 0)  # make fd 0 something that is definitely not /dev/null
        out = asyncio.run(tools[tool]())
    finally:
        os.dup2(saved, 0)
        for fd in (saved, r, w):
            os.close(fd)
    assert out == "devnull"


@pytest.mark.parametrize("bad", ["-", "-oNfile", "-iL/etc/passwd", "--script=x", ".", ""])
def test_host_validation_rejects_option_like_values(bad):
    with pytest.raises(ValueError):
        network_audit._validate_host(bad)


@pytest.mark.parametrize("good", ["example.com", "1.1.1.1", "::1", "2606:4700::1111", "a-b.example"])
def test_host_validation_accepts_real_hosts(good):
    assert network_audit._validate_host(good) == good


def test_cert_check_rejects_option_like_target():
    out = asyncio.run(_tools(security_audit)["sassy_cert_check"]("-x.example"))
    assert out.startswith("Error: invalid target")


def test_port_scan_separates_target_with_double_dash(monkeypatch):
    seen = {}

    async def fake_run(*args, timeout=30):
        seen["argv"] = list(args)
        return "ok"

    monkeypatch.setattr(network_audit, "_run_exec", fake_run)
    monkeypatch.setattr(network_audit.shutil, "which", lambda _n: "/usr/bin/nmap")
    asyncio.run(_tools(network_audit)["sassy_port_scan"]("example.com", "80"))
    assert seen["argv"] == ["nmap", "-p", "80", "--", "example.com"]


# ── 6. return shapes validated by a real FastMCP ──────────────────────

def _call(server: FastMCP, name: str, args: dict):
    return asyncio.run(server._tool_manager.call_tool(name, args, convert_result=True))


def test_sassy_processes_passes_fastmcp_output_validation():
    server = FastMCP("t-fix-proc")
    process_manager.register(server)
    _content, structured = _call(server, "sassy_processes", {"sort_by": "name"})
    assert structured["shown"] == len(structured["processes"]) <= 50
    assert structured["count"] >= structured["shown"] >= 1
    assert {"pid", "name", "cpu", "mem_mb"} <= set(structured["processes"][0])


@pytest.mark.parametrize("stored", ["a string", ["a", "list"], {"a": "dict"}, 5, None])
def test_sassy_state_get_passes_fastmcp_output_validation(tmp_path, monkeypatch, stored):
    monkeypatch.setattr(state_manager, "STATE_DB", tmp_path / "state.db")
    monkeypatch.setattr(state_manager, "_state_manager", state_manager.ToolStateManager())
    server = FastMCP("t-fix-state")
    state_manager.register(server)
    state_manager._state_manager.set("t", "k", stored)
    _content, structured = _call(server, "sassy_state_get", {"tool_name": "t", "key": "k"})
    assert structured == {"tool": "t", "key": "k", "found": True, "value": stored}
    _content, missing = _call(server, "sassy_state_get", {"tool_name": "t", "key": "nope"})
    assert missing == {"tool": "t", "key": "nope", "found": False, "value": None}


# ── 6. kill guards ────────────────────────────────────────────────────

class _Proc:
    def __init__(self, pid, name, cmdline):
        self.info = {"pid": pid, "name": name, "cmdline": cmdline}
        self.pid = pid
        self.signals: list[str] = []

    def kill(self):
        self.signals.append("kill")

    def terminate(self):
        self.signals.append("terminate")


def _kill_all(monkeypatch, procs, **kw):
    monkeypatch.setattr(process_manager.psutil, "process_iter", lambda _attrs=None: iter(procs))
    return asyncio.run(_tools(process_manager)["sassy_kill_all_sassymcp"](**kw))


@pytest.mark.parametrize("name,cmdline", [
    ("code", ["code", "/home/u/src/sassymcp"]),
    ("vim", ["vim", "/home/u/sassymcp/server.py"]),
    ("grep", ["grep", "-r", "sassymcp", "."]),
    ("bash", ["bash", "-c", "cd /srv/sassymcp && make"]),
    ("python3", ["python3", "/home/u/sassymcp/tools/report.py"]),
    ("python3", ["python3", "-m", "pytest", "tests/test_sassymcp.py"]),
    ("python3", ["python3", "-c", "print('sassymcp')"]),
    ("uv", ["uv", "pip", "install", "sassymcp"]),
    ("tail", ["tail", "-f", "/home/u/.sassymcp/audit.jsonl"]),
])
def test_kill_all_ignores_processes_that_only_mention_sassymcp(monkeypatch, name, cmdline):
    bystander = _Proc(424242, name, cmdline)
    for force in (False, True):
        r = _kill_all(monkeypatch, [bystander], force=force)
        assert r["count"] == 0
    assert bystander.signals == []


@pytest.mark.parametrize("name,cmdline", [
    ("sassymcp", ["/opt/venv/bin/sassymcp", "--http"]),
    ("sassymcp.exe", ["C:\\Program Files\\SassyMCP\\sassymcp.exe"]),
    ("python3.12", ["/usr/bin/python3.12", "-m", "sassymcp"]),
    ("python", ["python", "-X", "utf8", "-m", "sassymcp.supervisor", "--http"]),
    ("python3", ["/opt/venv/bin/python3", "/opt/venv/bin/sassymcp", "--stdio"]),
    ("python.exe", ["C:\\py\\python.exe", "C:\\py\\Scripts\\sassymcp-script.py"]),
    ("uv", ["uv", "run", "--quiet", "sassymcp"]),
])
def test_kill_all_matches_real_server_processes(monkeypatch, name, cmdline):
    server = _Proc(424243, name, cmdline)
    r = _kill_all(monkeypatch, [server])
    assert r["count"] == 1 and server.signals == ["terminate"]


def test_kill_all_spares_self_and_ancestors(monkeypatch):
    argv = ["python", "-m", "sassymcp"]
    me = _Proc(os.getpid(), "python", argv)
    parent = _Proc(os.getppid(), "python", ["python", "-m", "sassymcp.supervisor"])
    other = _Proc(424244, "python", argv)
    r = _kill_all(monkeypatch, [me, parent, other], force=True)
    assert me.signals == [] and parent.signals == []
    assert other.signals == ["kill"] and r["count"] == 1


@pytest.mark.parametrize("pid", [1, 0, -1, "self", "parent"])
def test_kill_process_refuses_init_self_and_parent(monkeypatch, pid):
    target = {"self": os.getpid(), "parent": os.getppid()}.get(pid, pid)
    touched: list[int] = []

    class _Recorder:
        def __init__(self, p=None):
            self.pid = p if p is not None else os.getpid()

        def name(self):
            return "recorded"

        def parents(self):
            return []

        def kill(self):
            touched.append(self.pid)

        terminate = kill

    monkeypatch.setattr(process_manager.psutil, "Process", _Recorder)
    kill = _tools(process_manager)["sassy_kill_process"]
    for force in (False, True):
        assert kill(target, force).startswith("Refused")
    assert touched == []


def test_kill_process_still_kills_an_ordinary_child():
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        msg = _tools(process_manager)["sassy_kill_process"](child.pid, True)
        assert msg.startswith("Terminated")
        assert child.wait(timeout=10) != 0
    finally:
        if child.poll() is None:
            child.kill()


# ── 9. Hermes node launch line per platform ───────────────────────────

def test_offline_start_node_sends_the_sessions_own_shell_syntax(tmp_path, monkeypatch):
    from sassymcp.modules import crosslink, memory, session

    monkeypatch.setattr(crosslink, "DB_PATH", tmp_path / "crosslink.db")
    monkeypatch.setattr(memory, "MEMORY_DB", tmp_path / "memory.db")
    monkeypatch.setattr(memory, "_memory", memory.MemoryStore())
    monkeypatch.setattr(offline._netstate, "snapshot", lambda: {"link": "offline"})
    monkeypatch.setattr(offline._netstate, "fallback_ready", lambda: {
        "ready": True, "reason": "", "chosen": {"model": "qwen2.5 coder:7b", "backend": "ollama"}})
    monkeypatch.setattr(offline, "_hermes_paths", lambda: {
        "interpreter": "/opt/my venv/bin/python", "node_script": "/srv/sassy mcp/hermes_node.py",
        "node_exists": True})
    sent = {}

    async def fake_start(name, shell="", command=""):
        sent.update(name=name, shell=shell, command=command)
        return {"status": "started"}

    monkeypatch.setattr(session, "start_session_impl", fake_start)
    tools = _tools(offline)
    r = asyncio.run(tools["sassy_offline_handoff"](task="t", channel="joint", start_node=True))
    assert r["started"] == {"status": "started"}
    cmd = sent["command"]
    if os.name == "nt":
        assert sent["shell"] == "powershell" and cmd.startswith("$env:JOINT_CHANNEL=")
        return
    assert "$env:" not in cmd and "& '" not in cmd, f"PowerShell syntax sent to a POSIX shell: {cmd}"
    assert shlex.split(cmd) == [
        "JOINT_CHANNEL=joint", "HERMES_MODEL=qwen2.5 coder:7b",
        "SASSYMCP_GROUPS=" + ",".join(offline.OFFLINE_GROUPS),
        "/opt/my venv/bin/python", "/srv/sassy mcp/hermes_node.py",
    ]


# ── 10. combo grep on Windows paths ───────────────────────────────────

def test_combo_grep_parses_windows_drive_paths(monkeypatch):
    lines = ["C:\\proj\\a.py:12: hit one", "C:\\proj\\a.py:40: hit two",
             "D:\\x y\\b.py:7: third", "/srv/app/c.py:3: posix", "No matches found"]

    async def fake_search(**_kw):
        return "\n".join(lines)

    class _Srv(_Fake):
        pass

    srv = _Srv()
    combos.register(srv)

    class _Tool:
        fn = staticmethod(fake_search)

    srv._tool_manager = type("TM", (), {"_tools": {"sassy_search_files": _Tool}})()
    out = asyncio.run(srv.tools["sassy_combo_codebase_grep"](pattern="hit", path="C:\\proj"))
    data = json.loads(out) if isinstance(out, str) else out
    blob = json.dumps(data)
    assert "C:\\\\proj\\\\a.py" in blob and "D:\\\\x y\\\\b.py" in blob and "/srv/app/c.py" in blob
    assert combos._parse_grep_line("C:\\proj\\a.py:12: hit") == ("C:\\proj\\a.py", 12)
    assert combos._parse_grep_line("/srv/a:b.py:3: x") == ("/srv/a:b.py", 3)
    assert combos._parse_grep_line("no line number here") is None
