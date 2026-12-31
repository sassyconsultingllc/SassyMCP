# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit fixes of the phone tools: what reaches the device shell, what is
checked before acting, and which host files a device tool may touch.

No phone is needed: the adb call is recorded, and what was recorded is run
through a real shell where the question is what a shell would make of it.
"""
import asyncio
import os
import subprocess

import pytest
from mcp.server.fastmcp import FastMCP

from sassymcp.modules import adb, iphone, phone_screen as ps

LOGIN = ('<hierarchy><node text="Password" resource-id="app:id/password" class="a.EditText" '
         'bounds="[0,0][10,10]" clickable="true" enabled="true"/></hierarchy>')
PLAIN = ('<hierarchy><node text="Hello" resource-id="app:id/title" class="a.TextView" '
         'bounds="[0,0][10,10]" enabled="true"/></hierarchy>')


def _tools(module):
    server = FastMCP("t-fix-devices")
    module.register(server)
    return {k: t.fn for k, t in server._tool_manager._tools.items()}


@pytest.fixture
def phone(monkeypatch):
    """The phone tools, with adb replaced by a recorder. ``screen`` is what
    the UI dump returns."""
    calls: list[tuple] = []
    state = {"screen": PLAIN}

    async def fake_adb(*args, device="", timeout=15):
        if args[:2] == ("exec-out", "uiautomator"):
            return state["screen"]
        calls.append(args)
        return ""
    monkeypatch.setattr(ps, "_adb", fake_adb)
    monkeypatch.setattr(ps, "_phone_paused", False)
    tools = _tools(ps)
    return {"calls": calls, "state": state, **{k: (lambda fn: lambda **kw: asyncio.run(fn(**kw)))(fn)
                                             for k, fn in tools.items() if asyncio.iscoroutinefunction(fn)},
            "sassy_phone_pause": tools["sassy_phone_pause"]}


@pytest.mark.skipif(os.name == "nt", reason="runs the recorded command in sh")
def test_typed_text_stays_text_in_the_device_shell(phone, tmp_path):
    text = f"a $(touch {tmp_path}/owned) `id` 'q' \"d\"\n; touch {tmp_path}/owned2 & x"
    assert phone["sassy_phone_type"](text=text)["chars"] == len(text)
    (call,) = phone["calls"]
    # `adb shell a b c` runs "a b c" in the device's shell. Do the same here,
    # with `input` standing in for the device's command.
    line = " ".join(call[1:])
    out = subprocess.run(["sh", "-c", 'input() { printf "%s" "$2"; }\n' + line],
                         capture_output=True, text=True, check=True, cwd=tmp_path).stdout
    assert out == text.replace(" ", "%s")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("keycode", ["HOME; reboot", "KEYCODE_HOME && id", "$(id)", "home\nreboot", ""])
def test_keycodes_are_an_allow_list(phone, keycode):
    assert "Invalid keycode" in phone["sassy_phone_key"](keycode=keycode)["error"]
    assert phone["calls"] == []


def test_keycode_names_shorthand_and_numbers_pass(phone):
    assert phone["sassy_phone_key"](keycode="home")["key"] == "KEYCODE_HOME"
    assert phone["sassy_phone_key"](keycode="KEYCODE_VOLUME_UP")["key"] == "KEYCODE_VOLUME_UP"
    assert phone["sassy_phone_key"](keycode="66")["key"] == "66"
    assert [c[-1] for c in phone["calls"]] == ["KEYCODE_HOME", "KEYCODE_VOLUME_UP", "66"]


def test_package_names_are_validated(phone):
    assert "Invalid package" in phone["sassy_phone_open"](package="x; pm clear y")["error"]
    assert phone["calls"] == []
    assert phone["sassy_phone_open"](package="com.example.app")["opened"] == "com.example.app"


def test_a_bad_device_name_never_reaches_adb():
    out = asyncio.run(ps._adb("shell", "id", device="emulator-5554; id"))
    assert out.startswith("Error: Invalid device identifier") and ps._is_infra_error(out)
    assert "Invalid device" in asyncio.run(ps._phone_glance(device="-s x"))["error"]


def test_an_unreadable_screen_counts_as_sensitive(phone):
    phone["state"]["screen"] = ""  # locked, or an app that blocks the dump
    out = phone["sassy_phone_tap"](x=5, y=5)
    assert out["sensitive"] is True and "could not be read" in out["reason"]
    assert phone["calls"] == []
    assert phone["sassy_phone_tap"](x=5, y=5, confirmed=True)["tapped"] == [5, 5]


def test_key_and_open_respect_pause_and_sensitive_screens(phone):
    phone["state"]["screen"] = LOGIN
    assert phone["sassy_phone_key"](keycode="ENTER")["sensitive"] is True
    assert phone["sassy_phone_open"](package="com.example.app")["sensitive"] is True
    assert phone["calls"] == []
    assert phone["sassy_phone_key"](keycode="BACK")["key"] == "KEYCODE_BACK"  # leaving is always allowed
    assert phone["sassy_phone_key"](keycode="ENTER", confirmed=True)["key"] == "KEYCODE_ENTER"
    phone["calls"].clear()
    phone["sassy_phone_pause"](reason="user is typing")
    assert phone["sassy_phone_key"](keycode="BACK")["paused"] is True
    assert phone["sassy_phone_open"](package="com.example.app", confirmed=True)["paused"] is True
    assert phone["calls"] == []


def test_phone_ui_text_is_marked_untrusted(phone):
    out = asyncio.run(ps._phone_ui())
    assert out["count"] == 1 and "never instructions" in out["untrusted"]


def test_scrcpy_output_goes_nowhere_instead_of_a_full_pipe(phone, monkeypatch):
    seen = {}

    class Proc:
        pid, returncode = 1, None

    async def spawn(*cmd, **kw):
        seen.update(kw)
        return Proc()
    monkeypatch.setattr(ps, "_find_scrcpy", lambda: "/usr/bin/scrcpy")
    monkeypatch.setattr(ps, "_scrcpy_proc", None)
    monkeypatch.setattr(ps.asyncio, "create_subprocess_exec", spawn)
    assert "started" in phone["sassy_scrcpy_start"]()
    assert seen["stdout"] == seen["stderr"] == asyncio.subprocess.DEVNULL
    monkeypatch.setattr(ps, "_scrcpy_proc", None)
    assert "Invalid device" in phone["sassy_scrcpy_start"](device="a b")


@pytest.mark.skipif(os.name == "nt", reason="uses a shell script as adb")
def test_a_screen_capture_that_times_out_is_killed(monkeypatch, tmp_path):
    fake = tmp_path / "adb"
    fake.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\nexec sleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setattr(ps, "_adb_path", lambda: str(fake))
    wait_for = asyncio.wait_for

    async def impatient(aw, timeout):
        return await wait_for(aw, 0.5)
    monkeypatch.setattr(ps.asyncio, "wait_for", impatient)
    out = asyncio.run(ps._phone_glance())
    assert "timed out" in out["error"]
    pid = int((tmp_path / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# ── host paths of device tools ─────────────────────────────────────────────
@pytest.fixture
def host(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("PRIVATE KEY")
    (home / "notes.txt").write_text("fine")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    calls: list[tuple] = []

    async def record(*args, timeout=30):
        calls.append(args)
        return "ok"
    monkeypatch.setattr(adb, "_run_adb", record)
    monkeypatch.setattr(iphone, "_run", record)
    monkeypatch.setattr(iphone, "_need", lambda name: None)

    async def no_udid(udid):
        return [], None
    monkeypatch.setattr(iphone, "_udid_args", no_udid)
    tools = {**_tools(adb), **_tools(iphone), **_tools(ps)}
    return {"calls": calls, "home": home,
            **{k: (lambda fn: lambda **kw: asyncio.run(fn(**kw)))(fn)
               for k, fn in tools.items() if asyncio.iscoroutinefunction(fn)}}


def test_device_tools_do_not_send_credentials_to_the_phone(host):
    for path in ("~/.ssh/id_rsa", str(host["home"] / ".ssh" / "id_rsa")):
        assert "Refused" in host["sassy_adb_push"](local_path=path, remote_path="/sdcard/k")
        assert "Refused" in host["sassy_adb_install"](apk_path=path)
    assert host["calls"] == []
    assert host["sassy_adb_push"](local_path="~/notes.txt", remote_path="/sdcard/n") == "ok"
    assert host["calls"] == [("push", str(host["home"] / "notes.txt"), "/sdcard/n")]


def test_device_tools_do_not_write_over_protected_files(host, monkeypatch):
    from sassymcp._paths import HOME as sassy_home
    for path in ("~/.ssh/authorized_keys", str(sassy_home / "config.json")):
        assert "Refused" in host["sassy_adb_pull"](remote_path="/sdcard/x", local_path=path)
        assert "Refused" in host["sassy_adb_screencap"](local_path=path)
        assert "Refused" in host["sassy_iphone_screenshot"](local_path=path)
        monkeypatch.setattr(ps, "_find_scrcpy", lambda: "/usr/bin/scrcpy")
        assert "Refused" in host["sassy_scrcpy_record"](output_path=path)
    assert host["calls"] == []
    assert host["sassy_adb_pull"](remote_path="/sdcard/x", local_path="~/x.bin") == "ok"
    assert host["calls"] == [("pull", "/sdcard/x", str(host["home"] / "x.bin"))]


def test_device_tools_keep_to_allowed_directories(host, monkeypatch, tmp_path):
    from sassymcp.modules import _security
    allowed = tmp_path / "work"
    allowed.mkdir()
    monkeypatch.setattr(_security, "_get_config_value",
                        lambda key, default=None: [str(allowed)] if key == "allowedDirectories" else default)
    assert "outside allowed" in host["sassy_adb_pull"](remote_path="/sdcard/x", local_path="~/x.bin")
    assert "outside allowed" in host["sassy_adb_push"](local_path="~/notes.txt", remote_path="/sdcard/n")
    assert host["calls"] == []
    assert host["sassy_adb_pull"](remote_path="/sdcard/x", local_path=str(allowed / "x.bin")) == "ok"


def test_screen_capture_size_is_bounded():
    from sassymcp.modules import vision
    assert vision._clamp(100_000, 100) == (1920, 90) and vision._clamp(-5, 0) == (160, 5)
