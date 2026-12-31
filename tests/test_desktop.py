# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""The isolated desktop: GUI tools never reach the user's own display.

Real X servers are started where Xvnc or Xvfb is installed. Each case runs in
its own process, because pyautogui binds to $DISPLAY once per process.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from sassymcp import _desktop

LINUX = sys.platform.startswith("linux")
BACKENDS = [b for b in ("xvnc", "xvfb") if LINUX and shutil.which(_desktop.BACKENDS[b])]
needs_x = pytest.mark.skipif(
    not (BACKENDS and shutil.which("dbus-daemon")), reason="needs Xvnc or Xvfb, and dbus-daemon")


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SASSYMCP_")}
    env.update(SASSYMCP_HOME=str(tmp_path / "home"), TMPDIR=str(tmp_path), XDG_RUNTIME_DIR="",
               SASSYMCP_DESKTOP="isolated", DISPLAY=":4242", XAUTHORITY="/nonexistent",
               WAYLAND_DISPLAY="wayland-user", DBUS_SESSION_BUS_ADDRESS="unix:path=/user/bus")
    env.update(extra)
    return env


def _config(tmp_path, **values):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "config.json").write_text(json.dumps(values))


def _run(tmp_path, code, **extra):
    out = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=_env(tmp_path, **extra),
                         capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@needs_x
@pytest.mark.parametrize("backend", BACKENDS)
def test_input_and_screenshots_stay_on_the_private_display(tmp_path, backend):
    _config(tmp_path, **{"desktop.backend": backend, "desktop.size": "800x600"})
    r = _run(tmp_path, """
        import json, os
        from sassymcp import _desktop as d
        ok = d.start()
        import pyautogui
        pyautogui.moveTo(321, 123)
        img = d.screenshot(region=(0, 0, 50, 40))
        env = {k: os.environ.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
        host = d.host_env()
        run_dir = d._state.dir
        modes = [oct(os.stat(p).st_mode & 0o777) for p in (run_dir, run_dir / "Xauthority")]
        out = dict(ok=ok, pos=list(pyautogui.position()), size=list(pyautogui.size()), img=list(img.size),
                   env=env, host=[host["DISPLAY"], host["WAYLAND_DISPLAY"]], modes=modes, status=d.status())
        d.stop()
        out["after"] = [os.environ["DISPLAY"], os.environ["WAYLAND_DISPLAY"], run_dir.exists()]
        print(json.dumps(out))
    """)
    assert r["ok"] and r["status"]["active"] and r["status"]["backend"] == backend
    assert r["pos"] == [321, 123] and r["size"] == [800, 600] and r["img"] == [50, 40]
    assert r["env"]["DISPLAY"] not in (":0", ":4242") and r["env"]["WAYLAND_DISPLAY"] is None
    assert "/user/bus" not in r["env"]["DBUS_SESSION_BUS_ADDRESS"]
    assert r["host"] == [":4242", "wayland-user"]
    assert r["modes"] == ["0o700", "0o600"]
    assert r["after"] == [":4242", "wayland-user", False]


@needs_x
def test_display_rejects_clients_without_the_cookie(tmp_path):
    r = _run(tmp_path, """
        import json, os
        from sassymcp import _desktop as d
        d.start()
        os.environ["XAUTHORITY"] = "/dev/null"
        from Xlib import display
        try:
            display.Display(); refused = False
        except Exception:
            refused = True
        d.stop(); print(json.dumps(refused))
    """)
    assert r is True


@needs_x
def test_nothing_outlives_a_killed_server(tmp_path):
    p = subprocess.Popen(
        [sys.executable, "-c",
         "import time\nfrom sassymcp import _desktop as d\nd.start()\n"
         "print(*[q.pid for _, q in d._state.procs], flush=True)\ntime.sleep(60)"],
        env=_env(tmp_path), stdout=subprocess.PIPE, text=True)
    pids = [int(x) for x in p.stdout.readline().split()]
    assert len(pids) >= 2
    p.send_signal(signal.SIGKILL)
    p.wait()

    def running(pid):
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False
    deadline = time.monotonic() + 5
    while any(map(running, pids)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not [q for q in pids if running(q)]
    # The leftover directory goes the next time anything looks.
    assert list(tmp_path.glob("sassymcp-desktop-*"))
    _run(tmp_path, "import json\nfrom sassymcp import _desktop as d\nprint(json.dumps(d.running_desktops()))")
    assert not list(tmp_path.glob("sassymcp-desktop-*"))


@pytest.mark.skipif(not LINUX, reason="clears X11 variables")
def test_failure_leaves_no_way_to_the_real_display(tmp_path):
    r = _run(tmp_path, """
        import json, os
        from sassymcp import _desktop as d
        ok = d.start()
        print(json.dumps([ok, os.environ.get("DISPLAY"), os.environ.get("WAYLAND_DISPLAY"), d.refusal()]))
    """, PATH="/nonexistent")
    assert r[:3] == [False, None, None]
    assert "Refusing to use your real desktop" in r[3]


def test_server_refuses_gui_tools_when_isolation_failed(tmp_path):
    """Through the real dispatch path, on every platform."""
    r = _run(tmp_path, """
        import asyncio, json
        from sassymcp import _desktop as d, server
        from sassymcp.modules import ui_automation, desktop_session
        ui_automation.register(server.mcp); desktop_session.register(server.mcp)
        server._wrap_all_tools()
        d._state.requested, d._state.error = True, "test"
        async def call(name, args):
            try:
                await server.mcp._tool_manager.call_tool(name, args)
                return "ran"
            except Exception as e:
                return str(e)
        async def main():
            return [await call("sassy_click", {"x": 1, "y": 1}), await call("sassy_desktop_status", {})]
        print(json.dumps(asyncio.run(main())))
    """, SASSYMCP_NO_UPDATE_CHECK="1")
    assert "Refusing to use your real desktop" in r[0]
    assert r[1] == "ran"


def test_typo_in_mode_is_not_shared(monkeypatch):
    monkeypatch.setenv("SASSYMCP_DESKTOP", "isolatd")
    with pytest.raises(_desktop.DesktopError):
        _desktop.configured_mode()


def test_shared_mode_changes_nothing(monkeypatch):
    monkeypatch.setenv("SASSYMCP_DESKTOP", "shared")
    before = dict(os.environ)
    assert _desktop.start() is True
    assert _desktop.refusal() is None and _desktop.status()["mode"] == "shared"
    assert dict(os.environ) == before


@pytest.mark.parametrize("size", ["", "1600", "10x10", "99999x900", "1600x900 -ac"])
def test_bad_size_is_refused(monkeypatch, size):
    monkeypatch.setattr(_desktop, "_cfg", lambda key, default: size)
    with pytest.raises(_desktop.DesktopError):
        _desktop._pick_size()


def test_viewer_never_opens_a_tcp_port(tmp_path):
    argv = _desktop._server_argv("xvnc", "800x600", tmp_path / "a", tmp_path / "vnc", 90, 5)
    assert argv[argv.index("-rfbport") + 1] == "-1"
    assert argv[argv.index("-rfbunixmode") + 1] == "0600"
    assert "-SendCutText=0" in argv and "-AcceptCutText=0" in argv
