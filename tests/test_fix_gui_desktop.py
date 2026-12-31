# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit fixes and added controls of the isolated desktop and its input tools.

As in tests/test_desktop.py, real X servers are started where Xvnc or Xvfb is
installed, and each case runs in its own process.
"""
import json
import os
import shutil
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

# The input tools on the isolated desktop, and a window over the whole screen
# that records the mouse buttons it is sent.
TOOLS = """
    import json, os, sys, time
    from sassymcp import _desktop as d
    assert d.start(), d.status()
    from mcp.server.fastmcp import FastMCP
    from sassymcp.modules import ui_automation
    server = FastMCP("t-fix-desktop")
    ui_automation.register(server)
    T = {k.removeprefix("sassy_"): t.fn for k, t in server._tool_manager._tools.items()}
    import pyautogui
    from Xlib import X, display
    dpy = display.Display()
    screen = dpy.screen()
    win = screen.root.create_window(
        0, 0, 800, 600, 0, screen.root_depth, override_redirect=True,
        event_mask=X.ButtonPressMask | X.ButtonReleaseMask)
    win.map(); dpy.sync(); time.sleep(0.3)
    def buttons():
        time.sleep(0.2); dpy.sync(); out = []
        while dpy.pending_events():
            e = dpy.next_event()
            if e.type in (X.ButtonPress, X.ButtonRelease):
                out.append(["press" if e.type == X.ButtonPress else "release", e.detail, e.event_x, e.event_y])
        return out
"""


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
    (home / "config.json").write_text(json.dumps({"desktop.size": "800x600", **values}))


def _run(tmp_path, code, **extra):
    out = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=_env(tmp_path, **extra),
                         capture_output=True, text=True, timeout=90, check=False)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


USER = dict(XDG_CONFIG_HOME="/user/config", XDG_CACHE_HOME="/user/cache", XDG_DATA_HOME="/user/data",
            PULSE_SERVER="unix:/user/pulse", PIPEWIRE_REMOTE="pipewire-user", PIPEWIRE_LATENCY="1/2")
ENV_PROBE = """
    import json, os
    from sassymcp import _desktop as d
    d.start()
    keys = ["XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
            "PULSE_SERVER", "PIPEWIRE_REMOTE", "PIPEWIRE_LATENCY"]
    run = str(d._state.dir)
    out = dict(env={k: os.environ.get(k) for k in keys}, run=run, base=str(d._runtime_base()),
               host={k: d.host_env().get(k) for k in keys},
               modes=[oct(os.stat(os.environ[k]).st_mode & 0o777) for k in keys[:4] if os.path.isdir(os.environ.get(k, ""))])
    d.stop()
    out["after"] = {k: os.environ.get(k) for k in keys}
    print(json.dumps(out))
"""


# ── 3: an app started here must not find the user's running copy ───────────
@needs_x
def test_apps_get_their_own_profile_runtime_and_no_sound(tmp_path):
    _config(tmp_path)
    r = _run(tmp_path, ENV_PROBE, **USER)
    for key in ("XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        assert r["env"][key].startswith(r["run"] + "/"), key
    assert r["modes"] == ["0o700"] * 4
    assert [r["env"][k] for k in ("PULSE_SERVER", "PIPEWIRE_REMOTE", "PIPEWIRE_LATENCY")] == [None] * 3
    # The user's own session is still known, and put back afterwards.
    assert r["host"] == {"XDG_RUNTIME_DIR": "", **USER} == r["after"]
    assert r["base"] == str(tmp_path)  # run directories stay where `sassymcp desktop` looks


@needs_x
def test_share_profile_keeps_the_users_settings_but_not_their_sound(tmp_path):
    _config(tmp_path, **{"desktop.shareProfile": True})
    r = _run(tmp_path, ENV_PROBE, **USER)
    assert r["env"]["XDG_CONFIG_HOME"] == "/user/config" and r["env"]["XDG_DATA_HOME"] == "/user/data"
    assert r["env"]["PULSE_SERVER"] is None and r["env"]["PIPEWIRE_REMOTE"] is None


# ── 4: input tools ─────────────────────────────────────────────────────────
@needs_x
def test_a_click_in_the_corner_does_not_end_all_input(tmp_path):
    _config(tmp_path)
    r = _run(tmp_path, TOOLS + """
    T["click"](x=0, y=0)
    T["click"](x=50, y=60)
    T["type_text"](text="a", target_x=0, target_y=7, clear=False)
    print(json.dumps(dict(seen=buttons(), failsafe=pyautogui.FAILSAFE)))
    """)
    presses = [e[2:] for e in r["seen"] if e[0] == "press"]
    assert presses == [[0, 0], [50, 60], [0, 7]]  # the last one: 0 is a coordinate, not "none"
    assert r["failsafe"] is False


def test_the_fail_safe_stays_on_for_the_users_own_desktop(monkeypatch):
    pyautogui = pytest.importorskip("pyautogui", exc_type=Exception)
    from sassymcp.modules import ui_automation
    monkeypatch.setattr(_desktop, "active", lambda: False)
    monkeypatch.setattr(pyautogui, "FAILSAFE", False)
    assert ui_automation._gui().FAILSAFE is True


@needs_x
@pytest.mark.skipif(not (shutil.which("xterm") and shutil.which("xdotool")), reason="needs xterm and xdotool")
def test_text_beyond_ascii_is_typed_and_a_document_can_be_kept(tmp_path):
    _config(tmp_path)
    out = tmp_path / "typed.txt"
    r = _run(tmp_path, TOOLS + f"""
    import subprocess
    win.unmap(); dpy.sync()
    term = subprocess.Popen(["xterm", "-u8", "-geometry", "80x24+0+0", "-e", "sh", "-c", "cat > {out}"],
                            env={{**os.environ, "LC_ALL": "C.UTF-8"}})
    time.sleep(2.0)
    said = [T["type_text"](text="first", target_x=200, target_y=150, clear=False),
            T["type_text"](text=" h\\u00e9llo \\u4e2d\\n", clear=False)]
    time.sleep(0.5)
    T["hotkey"](keys="ctrl+d")
    time.sleep(0.5)
    term.kill()
    print(json.dumps(said))
    """)
    assert out.read_text(encoding="utf-8") == "first h\u00e9llo \u4e2d\n"
    assert r == ["Typed 5 chars (added to what was there)", "Typed 9 chars (added to what was there)"]


@needs_x
def test_untypable_characters_are_reported_not_dropped(tmp_path):
    _config(tmp_path)
    r = _run(tmp_path, TOOLS + """
    ui_automation.shutil.which = lambda name: None
    sys.modules["pyperclip"] = None
    print(json.dumps(T["type_text"](text="h\\u00e9llo", clear=False)))
    """)
    assert "Typed 4 of 5 chars" in r and "Could NOT type: '\u00e9'" in r


# ── F: scroll, drag, move ──────────────────────────────────────────────────
@needs_x
def test_scroll_drag_and_move_on_the_private_display(tmp_path):
    _config(tmp_path)
    r = _run(tmp_path, TOOLS + """
    T["mouse_move"](x=321, y=123)
    moved = list(pyautogui.position())
    T["scroll"](x=100, y=110, amount=-3)
    down = buttons()
    T["scroll"](x=100, y=110, amount=2)
    up = buttons()
    T["drag"](from_x=10, from_y=20, to_x=200, to_y=150, duration=0.2)
    drag = buttons()
    print(json.dumps(dict(moved=moved, down=down, up=up, drag=drag, at=list(pyautogui.position()))))
    """)
    assert r["moved"] == [321, 123]
    assert [e for e in r["down"] if e[0] == "press"] == [["press", 5, 100, 110]] * 3  # button 5: wheel down
    assert [e for e in r["up"] if e[0] == "press"] == [["press", 4, 100, 110]] * 2
    assert r["drag"] == [["press", 1, 10, 20], ["release", 1, 200, 150]] and r["at"] == [200, 150]


# ── 10: helpers that die, and directories nobody owns ──────────────────────
@needs_x
def test_status_reports_helpers_that_died(tmp_path):
    _config(tmp_path)
    r = _run(tmp_path, """
        import json, time
        from sassymcp import _desktop as d
        d.start()
        before = d.status()
        procs = dict(d._state.procs)
        if "wm" in procs:
            procs["wm"].kill(); procs["wm"].wait()
        after_wm = d.status()
        wm_alive = any(n == "wm" and p.poll() is None for n, p in d._state.procs)
        procs["dbus"].kill(); procs["dbus"].wait()
        after_bus = d.status()
        d.stop()
        print(json.dumps(dict(before=before, had_wm="wm" in procs, after_wm=after_wm,
                              wm_alive=wm_alive, after_bus=after_bus)))
    """)
    assert "degraded" not in r["before"]
    if r["had_wm"]:
        assert "started again" in r["after_wm"]["degraded"][0] and r["wm_alive"]
        assert r["after_wm"]["window_manager"] == r["before"]["window_manager"]
    assert r["after_bus"]["active"] is True and "session bus exited" in r["after_bus"]["degraded"][0]


@pytest.mark.skipif(not LINUX, reason="the isolated desktop is Linux-only")
def test_run_directories_without_a_server_are_removed(tmp_path):
    stale, fresh = tmp_path / "sassymcp-desktop-stale", tmp_path / "sassymcp-desktop-fresh"
    for d in (stale, fresh):
        d.mkdir(mode=0o700)
        (d / "xserver.log").write_text("killed before state.json was written")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    _run(tmp_path, "import json\nfrom sassymcp import _desktop as d\nprint(json.dumps(d.running_desktops()))")
    assert not stale.exists()
    assert fresh.exists()  # may be a desktop that is starting right now
