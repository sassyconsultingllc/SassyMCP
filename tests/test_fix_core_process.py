# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Child processes: whole-tree kill on timeout / cancel / session stop,
bounded output, and session input the shell would join across sends.

Run: pytest tests/test_fix_core_process.py
"""
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psutil
import pytest

from sassymcp.modules import session, shell
from sassymcp.modules.session import incomplete_input

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")


def _running(marker: str) -> list[int]:
    """PIDs of `sleep <marker>` processes still alive (not zombies)."""
    found = []
    for p in psutil.process_iter(["cmdline", "status"]):
        try:
            if p.info["cmdline"] == ["sleep", marker] and p.info["status"] != psutil.STATUS_ZOMBIE:
                found.append(p.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return found


def _marker() -> str:
    # A sleep duration no other test uses, so the process is ours.
    return str(100000 + uuid.uuid4().int % 800000)


async def _gone(marker: str, seconds: float = 3.0) -> bool:
    for _ in range(int(seconds / 0.1)):
        if not _running(marker):
            return True
        await asyncio.sleep(0.1)
    return False


def test_timeout_kills_grandchildren_and_reaps():
    marker = _marker()

    async def run():
        out = await shell._run_subprocess("sh", f"sleep {marker} & sleep {marker}", 1)
        assert out == "Timed out after 1s"
        assert await _gone(marker), f"survivors: {_running(marker)}"
        # Reaped: no zombie child of this process is left behind.
        assert not [c for c in psutil.Process().children() if c.status() == psutil.STATUS_ZOMBIE]

    asyncio.run(run())


def test_cancellation_kills_the_process_group():
    marker = _marker()

    async def run():
        task = asyncio.create_task(
            shell._run_subprocess("sh", f"sleep {marker} & sleep {marker}", 60))
        for _ in range(50):
            if len(_running(marker)) == 2:
                break
            await asyncio.sleep(0.1)
        assert len(_running(marker)) == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _gone(marker), f"survivors: {_running(marker)}"

    asyncio.run(run())


def test_output_is_capped_with_head_and_tail_kept():
    async def run():
        # 30 MB of 'a' between two markers.
        cmd = "echo HEAD_MARK; head -c 30000000 /dev/zero | tr '\\0' a; echo; echo TAIL_MARK"
        return await shell._run_subprocess("sh", cmd, 60)

    out = asyncio.run(run())
    assert len(out) < shell._MAX_OUTPUT_BYTES + 1000
    assert out.startswith("[exit: 0]\nHEAD_MARK")
    assert out.rstrip().endswith("TAIL_MARK")
    assert "bytes of output dropped" in out


def test_small_output_is_unchanged():
    out = asyncio.run(shell._run_subprocess("sh", "echo hi; echo err >&2; exit 3", 10))
    assert out == "[exit: 3]\nhi\nSTDERR: err"


def test_child_stdin_is_not_the_servers():
    out = asyncio.run(shell._run_subprocess("sh", "cat; echo done", 10))
    assert out == "[exit: 0]\ndone"


def test_session_stop_kills_children_and_reaps():
    marker = _marker()
    name = f"t-{marker}"

    async def run():
        started = await session.start_session_impl(name, "sh", f"sleep {marker}")
        assert started.get("status") == "started", started
        for _ in range(50):
            if _running(marker):
                break
            await asyncio.sleep(0.1)
        assert _running(marker)
        sess = session._sessions.pop(name)
        await sess.stop()
        assert sess.proc.returncode is not None, "stop() must wait for the shell"
        assert await _gone(marker), f"survivors: {_running(marker)}"

    asyncio.run(run())


def test_dead_sessions_are_pruned(monkeypatch):
    class _Dead:
        _reader_task = None

        def is_alive(self):
            return False

    fake = {f"dead-{i}": _Dead() for i in range(session._MAX_DEAD_SESSIONS + 10)}
    monkeypatch.setattr(session, "_sessions", fake)
    session._prune_dead_sessions()
    assert len(fake) == session._MAX_DEAD_SESSIONS
    assert "dead-0" not in fake and f"dead-{session._MAX_DEAD_SESSIONS + 9}" in fake


# ── input the shell would join with the next send ────────────────────
@pytest.mark.parametrize("text,shell_name", [
    ("r\\", "bash"),
    ("echo 'a", "bash"),
    ('echo "a', "sh"),
    ("cat <<EOF", "bash"),
    ("cat <<EOF\nline", "bash"),
    ("python3 <<'PY'", "bash"),
    ("echo a`", "powershell"),
    ("echo a^", "cmd"),
])
def test_incomplete_input_is_detected(text, shell_name):
    assert incomplete_input(text, shell_name), (text, shell_name)


@pytest.mark.parametrize("text,shell_name", [
    ("ls -la", "bash"),
    ("echo 'a b' \"c\"", "bash"),
    ("cat <<EOF\nx\nEOF", "bash"),
    ("cat <<< hi", "bash"),
    ("echo a\\\\", "bash"),
    ('echo "see <<EOF"', "bash"),
    ("echo it\\'s", "bash"),
    ("cd C:\\Users\\", "cmd"),
    ("cd C:\\Users\\", "powershell"),
    ("echo don't", "cmd"),
])
def test_complete_input_is_accepted(text, shell_name):
    assert incomplete_input(text, shell_name) is None, (text, shell_name)


def test_session_send_refuses_a_command_split_across_sends(tmp_path, monkeypatch):
    class _Tools:
        def __init__(self):
            self.tools = {}

        def tool(self, *_a, **_k):
            def deco(fn):
                self.tools[fn.__name__] = fn
                return fn
            return deco

    tools = _Tools()
    session.register(tools)
    send = tools.tools["sassy_session_send"]
    monkeypatch.setattr(session._audit, "log_intercept", lambda *a, **k: None)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    name = f"t-{_marker()}"

    async def run():
        started = await session.start_session_impl(name, "sh")
        assert started.get("status") == "started", started
        try:
            first = await send(name, "r\\")
            assert "error" in first and "line continuation" in first["error"]
            # The second half alone is harmless: `m` is not a command.
            await send(name, f"m {victim}")
            await asyncio.sleep(0.3)
            assert victim.exists()
            assert "unclosed" in (await send(name, "echo 'r"))["error"]
            assert "here-document" in (await send(name, "sh <<EOF"))["error"]
        finally:
            await session._sessions.pop(name).stop()

    asyncio.run(run())


def test_session_start_refuses_incomplete_initial_command():
    out = asyncio.run(session.start_session_impl(f"t-{_marker()}", "sh", "echo 'open"))
    assert "error" in out and "unclosed" in out["error"]
