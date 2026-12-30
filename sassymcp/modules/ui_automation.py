# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""UIAutomation - UI control with lean output (cross-platform).

IMPORTANT: sassy_type_text clears the field with ctrl-a + backspace before
typing unless clear=False is passed. Mouse/keyboard
and screenshots go through pyautogui, which works on Windows, macOS, and
Linux (macOS requires Accessibility + Screen Recording permission for the
app running SassyMCP).

Multi-monitor and DPI-aware: sassy_screen_info reports all monitors with
resolution, position, scaling, and primary status — via win32 on Windows,
AppKit (NSScreen) on macOS, with a pyautogui single-monitor fallback.
"""

import asyncio
import json
import shutil
import subprocess
import sys
import time
from typing import Any

from sassymcp import _desktop, _platform
from sassymcp.modules._security import is_protected_path as _is_protected_path
from sassymcp.modules._security import validate_path as _validate_path


def _gui():
    """pyautogui, set up for the desktop in use.

    Its fail-safe raises once the pointer is in a screen corner, so that a
    person can stop a runaway script by throwing the mouse there. On the
    isolated desktop nobody holds that mouse: one click at (0, 0) would make
    every later call fail, with nothing able to move the pointer away.
    """
    import pyautogui
    pyautogui.FAILSAFE = not _desktop.active()
    return pyautogui


def _type(pyautogui, text: str, interval: float) -> str:
    """Type text, and say what could not be typed. pyautogui presses one key
    per character and silently skips those with no key on a US layout."""
    if all(pyautogui.isValidKey(c) for c in text):
        pyautogui.typewrite(text, interval=interval)
        return ""
    xdotool = shutil.which("xdotool") if sys.platform.startswith("linux") else None
    if xdotool:
        done = subprocess.run(
            [xdotool, "type", "--clearmodifiers", "--delay", str(int(max(0.0, interval) * 1000)),
             "--", text], capture_output=True, text=True, timeout=30 + len(text), check=False)
        if done.returncode == 0:
            return ""
    else:
        try:
            import pyperclip
            before = pyperclip.paste()
            pyperclip.copy(text)
            pyautogui.hotkey("command" if _platform.IS_MACOS else "ctrl", "v")
            time.sleep(0.2)
            pyperclip.copy(before)
            return ""
        except Exception:
            pass
    # Neither way worked: type what has a key and report the rest.
    missed = [c for c in text if not pyautogui.isValidKey(c)]
    pyautogui.typewrite(text, interval=interval)
    return "".join(dict.fromkeys(missed))


def _get_monitors():
    """Get all monitors with position, size, and DPI scaling, host-appropriate.
    Returns a list of dicts, or None to signal the pyautogui fallback."""
    if _platform.IS_WINDOWS:
        return _win_monitors()
    if _platform.IS_MACOS:
        return _mac_monitors()
    from sassymcp import _linuxwm
    return _linuxwm.monitors()


def _mac_monitors():
    """macOS monitors via AppKit NSScreen (needs pyobjc). None if unavailable."""
    try:
        from AppKit import NSScreen
        mons = []
        for i, s in enumerate(NSScreen.screens()):
            f = s.frame()
            try:
                scale = round(float(s.backingScaleFactor()) * 100)
            except Exception:
                scale = 100
            left, top = int(f.origin.x), int(f.origin.y)
            w, h = int(f.size.width), int(f.size.height)
            mons.append({
                "left": left, "top": top, "right": left + w, "bottom": top + h,
                "width": w, "height": h, "scale_percent": scale, "primary": i == 0,
            })
        return mons or None
    except Exception:
        return None


def _win_monitors():
    """Get all monitors with position, size, DPI scaling via ctypes.
    Returns list of dicts. Falls back to pyautogui single-monitor if ctypes fails."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        shcore = ctypes.windll.shcore

        # Enable DPI awareness so we get real coordinates
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        except Exception:
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass

        monitors = []

        def _callback(hMonitor, hdcMonitor, lprcMonitor, dwData):
            info = wintypes.RECT()
            ctypes.memmove(ctypes.byref(info), lprcMonitor, ctypes.sizeof(wintypes.RECT))
            # Get DPI
            dpi_x = ctypes.c_uint()
            dpi_y = ctypes.c_uint()
            try:
                shcore.GetDpiForMonitor(hMonitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
                scale = round(dpi_x.value / 96.0 * 100)
            except Exception:
                scale = 100

            monitors.append({
                "left": info.left,
                "top": info.top,
                "right": info.right,
                "bottom": info.bottom,
                "width": info.right - info.left,
                "height": info.bottom - info.top,
                "scale_percent": scale,
                "primary": info.left == 0 and info.top == 0,
            })
            return True

        MONITORENUMPROC = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.POINTER(wintypes.RECT), ctypes.c_double)
        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_callback), 0)

        return monitors if monitors else None
    except Exception:
        return None


async def _mac_desktop_state():
    """Enumerate visible app windows on macOS via System Events (osascript)."""
    script = (
        "set out to \"\"\n"
        "tell application \"System Events\"\n"
        "  repeat with proc in (every process whose background only is false)\n"
        "    repeat with w in (every window of proc)\n"
        "      try\n"
        "        set p to position of w\n        set s to size of w\n"
        "        set out to out & (name of w) & \"\\t\" & (item 1 of p) & \"\\t\" & (item 2 of p) & \"\\t\" & (item 1 of s) & \"\\t\" & (item 2 of s) & linefeed\n"
        "      end try\n"
        "    end repeat\n"
        "  end repeat\n"
        "end tell\n"
        "return out\n"
    )
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-e", script,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
    raw = stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        # Empty output from System Events is the Accessibility-denial
        # symptom: wrap it in the same clean unsupported-style message as
        # the Linux path, naming the permission requirement explicitly.
        return json.dumps({"error": (
            f"{_platform.unsupported('desktop window enumeration')} — "
            "grant Accessibility permission to the app running SassyMCP "
            "(System Settings → Privacy & Security → Accessibility), "
            "then retry.")})
    windows = []
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) != 5 or not parts[0].strip():
            continue
        try:
            windows.append({"title": parts[0], "left": int(parts[1]), "top": int(parts[2]),
                            "width": int(parts[3]), "height": int(parts[4])})
        except ValueError:
            continue
    return json.dumps(windows, indent=2)


def register(server):
    @server.tool()
    def sassy_screen_info() -> dict[str, Any]:
        """Get display configuration: all monitors with resolution, position,
        DPI scaling, and which is primary. Essential for multi-monitor setups."""
        monitors = _get_monitors()
        if monitors:
            return {"monitors": monitors, "count": len(monitors)}
        # Fallback
        import pyautogui
        w, h = pyautogui.size()
        note = "single-monitor fallback"
        if _platform.IS_MACOS:
            # _mac_monitors() silently downgrades to this fallback when
            # pyobjc is missing (audit F-7) — say so in the note field.
            try:
                import AppKit  # noqa: F401
            except ImportError:
                note = ("single-monitor fallback: pyobjc is not installed, so "
                        "native multi-monitor info is unavailable "
                        "(pip install pyobjc to enable it)")
        return {"monitors": [{"left": 0, "top": 0, "width": w, "height": h,
            "scale_percent": 100, "primary": True, "note": note}],
            "count": 1}

    @server.tool()
    async def sassy_desktop_state(include_taskbar: bool = False) -> str:
        """Get desktop state: open windows and positions. Lean output.
        Coordinates are absolute across all monitors. Windows: pywinauto.
        macOS: System Events (needs Accessibility permission)."""
        if _platform.IS_MACOS:
            return await _mac_desktop_state()
        if not _platform.IS_WINDOWS:
            from sassymcp import _linuxwm
            wins = await asyncio.to_thread(_linuxwm.list_windows)
            if isinstance(wins, str):
                return json.dumps({"error": _platform.unsupported(
                    f"desktop window enumeration: {wins}")})
            return json.dumps([{"title": w["title"], "left": w["left"], "top": w["top"],
                                "width": w["width"], "height": w["height"]} for w in wins],
                              indent=2)
        try:
            from pywinauto import Desktop
        except ImportError:
            return "Error: pywinauto not installed"
        desktop = Desktop(backend="uia")
        windows = []
        for w in desktop.windows():
            try:
                if not w.is_visible(): continue
                title = w.window_text()
                if not title: continue
                if not include_taskbar and "taskbar" in title.lower(): continue
                rect = w.rectangle()
                windows.append({"title": title, "left": rect.left, "top": rect.top,
                                "width": rect.width(), "height": rect.height()})
            except Exception: continue
        return json.dumps(windows, indent=2)

    @server.tool()
    def sassy_click(x: int, y: int, button: str = "left", clicks: int = 1) -> str:
        """Click at absolute screen coordinates (works across multiple monitors).
        Use sassy_screen_info to find monitor positions first."""
        _gui().click(x, y, clicks=clicks, button=button)
        return f"Clicked ({x}, {y}) {button} x{clicks}"

    @server.tool()
    def sassy_mouse_move(x: int, y: int, duration: float = 0.0) -> str:
        """Move the pointer to absolute screen coordinates without clicking (hover)."""
        _gui().moveTo(x, y, duration=max(0.0, min(duration, 5.0)))
        return f"Pointer at ({x}, {y})"

    @server.tool()
    def sassy_scroll(x: int, y: int, amount: int, horizontal: bool = False) -> str:
        """Turn the mouse wheel at a point. amount > 0 scrolls up (or right), < 0 down (or left)."""
        gui = _gui()
        amount = max(-100, min(amount, 100))
        gui.moveTo(x, y)
        (gui.hscroll if horizontal else gui.scroll)(amount)
        return f"Scrolled {amount} {'horizontally ' if horizontal else ''}at ({x}, {y})"

    @server.tool()
    def sassy_drag(from_x: int, from_y: int, to_x: int, to_y: int,
                   button: str = "left", duration: float = 0.5) -> str:
        """Press a mouse button at one point, move to another, and release there."""
        gui = _gui()
        gui.moveTo(from_x, from_y)
        gui.mouseDown(button=button)
        try:
            # In steps: apps start a drag only once they see the pointer move.
            gui.moveTo(to_x, to_y, duration=max(0.2, min(duration, 10.0)))
        finally:
            gui.mouseUp(button=button)
        return f"Dragged ({from_x}, {from_y}) to ({to_x}, {to_y}) with {button}"

    @server.tool()
    def sassy_type_text(text: str, target_x: int | None = None, target_y: int | None = None,
                        interval: float = 0.02, clear: bool = True) -> str:
        """Type text into a field. Clears the field first with ctrl-a + backspace
        unless clear=False. If target_x/target_y provided, clicks the field first."""
        pyautogui = _gui()
        if target_x is not None and target_y is not None:
            pyautogui.click(target_x, target_y)
            time.sleep(0.1)
        if clear:
            pyautogui.hotkey("ctrl", "a")
            time.sleep(0.05)
            pyautogui.press("backspace")
            time.sleep(0.05)
        missed = _type(pyautogui, text, interval)
        how = "field cleared first" if clear else "added to what was there"
        if missed:
            return (f"Typed {len(text) - sum(text.count(c) for c in missed)} of {len(text)} chars "
                    f"({how}). Could NOT type: {missed!r}. Install xdotool (Linux) or pyperclip "
                    "to type characters that have no key on a US keyboard.")
        return f"Typed {len(text)} chars ({how})"

    @server.tool()
    def sassy_hotkey(keys: str) -> str:
        """Press keyboard shortcut. Keys separated by +, e.g. ctrl+c."""
        key_list = [k.strip() for k in keys.split("+")]
        _gui().hotkey(*key_list)
        return f"Pressed {keys}"

    @server.tool()
    def sassy_screenshot(path: str = "", region: str = "", monitor: int = -1) -> str:
        """Take screenshot. Optional region as x,y,w,h. monitor=-1 for all, 0 for primary, 1+ for others."""
        from pathlib import Path

        if not path:
            path = str(Path.home() / "sassymcp_screenshot.png")
        ok, err = _validate_path(path)
        if not ok:
            return f"Error: {err}"
        prot, reason = _is_protected_path(Path(path).absolute())
        if prot:
            return f"Refused: path is protected ({reason})"
        kwargs = {}
        if region:
            try:
                parts = [int(x) for x in region.split(",")]
            except ValueError:
                return (f"Error: invalid region {region!r}: expected four "
                        "integers as 'x,y,w,h'")
            if len(parts) != 4:
                return (f"Error: invalid region {region!r}: expected four "
                        f"integers as 'x,y,w,h', got {len(parts)} parts")
            kwargs["region"] = tuple(parts)
        elif monitor >= 0:
            monitors = _get_monitors()
            if monitors and monitor < len(monitors):
                m = monitors[monitor]
                kwargs["region"] = (m["left"], m["top"], m["width"], m["height"])
        img = _desktop.screenshot(**kwargs)
        img.save(path)
        return f"Screenshot saved to {path} ({img.size[0]}x{img.size[1]})"
