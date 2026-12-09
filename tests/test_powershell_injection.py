"""PowerShell sinks must never parse tool input as script text.

PowerShell ends a single-quoted string at ', U+2018, U+2019, U+201A and
U+201B, so doubling only ASCII ' is not escaping: a title such as
"done’; calc; ’" used to run `calc`. Covered here:

- sassy_toast (Windows): title/message now travel only via $env:.
- sassy_file_permissions (Windows): path now travels only via $env:.
- offline handoff: _ps_quote doubles every quote character and refuses
  control characters; the tool refuses control characters in `channel`.

The pwsh tests run the real tool code against PowerShell 7 when it is on
PATH (the script semantics are the same as Windows PowerShell's).
"""
import asyncio
import shutil
import subprocess

import pytest

from sassymcp import _platform
from sassymcp.modules import offline, security_audit, utility

PS_SINGLE_QUOTES = ["'", "\u2018", "\u2019", "\u201a", "\u201b"]
HAS_PWSH = shutil.which("pwsh") is not None


def _register(module):
    tools = {}

    class _Server:
        def tool(self, *a, **k):
            def deco(fn):
                tools[fn.__name__] = fn
                return fn
            return deco

    module.register(_Server())
    return tools


class _Recorder:
    """Stands in for asyncio.create_subprocess_exec: records argv + env and
    returns a process that exits 1, so the toast walks every fallback."""

    def __init__(self):
        self.calls = []

    async def __call__(self, *argv, **kw):
        self.calls.append((argv, kw.get("env")))

        class _Proc:
            returncode = 1

            async def communicate(self):
                return b"", b""

            def kill(self):
                pass

        return _Proc()


def _ps_scripts(calls):
    return [(argv[3], env) for argv, env in calls
            if argv and argv[0] == "powershell.exe" and argv[2] == "-Command"]


# ── sassy_toast ───────────────────────────────────────────────────────────
def test_toast_keeps_text_out_of_the_script(monkeypatch):
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    rec = _Recorder()
    monkeypatch.setattr(utility.asyncio, "create_subprocess_exec", rec)
    title = "done\u2019; calc; \u2019 and 'also' this"
    message = "x'; calc; ' <b>&\"q\""
    asyncio.run(_register(utility)["sassy_toast"](title, message, "short"))

    scripts = _ps_scripts(rec.calls)
    assert len(scripts) == 2          # BurntToast, then the .NET fallback
    for script, env in scripts:
        assert "calc" not in script
        assert env["SASSYMCP_TOAST_TITLE"] == title
        assert env["SASSYMCP_TOAST_MESSAGE"] == message
        assert "$env:SASSYMCP_TOAST_TITLE" in script


def test_toast_xml_values_escape_quotes(monkeypatch):
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    rec = _Recorder()
    monkeypatch.setattr(utility.asyncio, "create_subprocess_exec", rec)
    asyncio.run(_register(utility)["sassy_toast"]("a'b\"c<d>&", "m", "long"))
    _, env = _ps_scripts(rec.calls)[1]
    assert env["SASSYMCP_TOAST_TITLE_XML"] == "a&apos;b&quot;c&lt;d&gt;&amp;"


def test_toast_bad_duration_is_pinned(monkeypatch):
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    rec = _Recorder()
    monkeypatch.setattr(utility.asyncio, "create_subprocess_exec", rec)
    asyncio.run(_register(utility)["sassy_toast"]("t", "m", "short'; calc; '"))
    script, _ = _ps_scripts(rec.calls)[1]
    assert "calc" not in script
    assert 'duration="short"' in script


# ── sassy_file_permissions ────────────────────────────────────────────────
def test_file_permissions_path_only_via_env(monkeypatch):
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    rec = _Recorder()
    monkeypatch.setattr(security_audit.asyncio, "create_subprocess_exec", rec)
    path = "C:\\Users\\me\\report\u2019; calc; \u2019 [1].txt"
    asyncio.run(_register(security_audit)["sassy_file_permissions"](path))

    (script, env), = _ps_scripts(rec.calls)
    assert "calc" not in script
    assert "-LiteralPath $env:SASSYMCP_ACL_PATH" in script
    assert env["SASSYMCP_ACL_PATH"] == path


# ── offline handoff ───────────────────────────────────────────────────────
@pytest.mark.parametrize("q", PS_SINGLE_QUOTES)
def test_ps_quote_doubles_every_single_quote(q):
    assert offline._ps_quote(f"a{q}b") == f"'a{q}{q}b'"


@pytest.mark.parametrize("bad", ["a\nb", "a\rb", "a\x00b", "a\x7fb"])
def test_ps_quote_refuses_control_characters(bad):
    with pytest.raises(ValueError):
        offline._ps_quote(bad)


def test_offline_handoff_refuses_control_characters_in_channel():
    res = asyncio.run(_register(offline)["sassy_offline_handoff"](
        task="t", channel="joint\n$(calc)", start_node=True))
    assert "control characters" in res["error"]


# ── PowerShell itself (pwsh) ──────────────────────────────────────────────
def _payloads(marker):
    cmd = f"New-Item -ItemType File -Path {marker} | Out-Null"
    return [f"x{q}; {cmd}; {q}" for q in PS_SINGLE_QUOTES]


@pytest.mark.skipif(not HAS_PWSH, reason="pwsh not installed")
def test_ps_quote_round_trips_in_pwsh(tmp_path):
    marker = tmp_path / "pwned"
    for value in _payloads(marker) + ["plain", "it''s", "\u2019\u2019"]:
        script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                  f"$v = {offline._ps_quote(value)}; [Console]::Out.Write($v)")
        out = subprocess.run(["pwsh", "-NoProfile", "-Command", script],
                             capture_output=True, timeout=60, check=False)
        assert out.stdout.decode("utf-8") == value
    assert not marker.exists()


@pytest.fixture
def _pwsh_as_windows(monkeypatch):
    """Run the Windows branches for real, with powershell.exe -> pwsh and
    msg.exe neutralised (it does not exist off Windows)."""
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    real = asyncio.create_subprocess_exec

    async def swap(*argv, **kw):
        if argv and argv[0] == "powershell.exe":
            argv = ("pwsh",) + argv[1:]
        elif argv and argv[0] == "msg.exe":
            argv = ("true",)
        return await real(*argv, **kw)

    monkeypatch.setattr(utility.asyncio, "create_subprocess_exec", swap)
    monkeypatch.setattr(security_audit.asyncio, "create_subprocess_exec", swap)


@pytest.mark.skipif(not HAS_PWSH, reason="pwsh not installed")
def test_toast_payloads_are_inert_in_pwsh(_pwsh_as_windows, tmp_path):
    marker = tmp_path / "pwned"
    toast = _register(utility)["sassy_toast"]
    for p in (_payloads(marker)[0], _payloads(marker)[2]):   # ' and U+2019
        asyncio.run(toast(p, p, "short"))
    assert not marker.exists()


@pytest.mark.skipif(not HAS_PWSH, reason="pwsh not installed")
def test_file_permissions_payloads_are_inert_in_pwsh(_pwsh_as_windows, tmp_path):
    marker = tmp_path / "pwned"
    perms = _register(security_audit)["sassy_file_permissions"]
    for p in _payloads(marker):
        asyncio.run(perms(p))
    assert not marker.exists()
