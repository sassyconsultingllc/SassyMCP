# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""AppLauncher - Application control and window management (cross-platform).

Launch apps by name, focus/close/resize/snap windows, and manage the desktop
workspace programmatically. The mechanism is routed at the head (see
_platform):

  - Windows: pywinauto (UIA backend) + win32 MoveWindow.
  - macOS:   AppleScript via `osascript` driving System Events. Window
             control requires the host to grant Accessibility permission to
             the app running SassyMCP (System Settings -> Privacy & Security
             -> Accessibility); denied calls return a clear hint.
  - Linux:   best-effort via wmctrl/xdotool when installed.

Dependencies: pywinauto/psutil/pyautogui (Windows); osascript (macOS, built
in); wmctrl/xdotool (Linux, optional).
"""

import asyncio
import json
import re
import shlex
import shutil
import subprocess
import time
from typing import Any

from sassymcp import _platform
from sassymcp.modules._security import (
    _DELETE_KEYWORDS,
    detect_delete_intent,
    pattern_tier,
    validate_command_tiered,
)
from sassymcp.modules._security import validate_path as _validate_path

# A launched program never shares the server's stdin/stdout: over the stdio
# transport those are the JSON-RPC pipe.
_DETACHED_STDIO = {
    "stdin": subprocess.DEVNULL,
    "stdout": subprocess.DEVNULL,
    "stderr": subprocess.DEVNULL,
}


def _command_line_refusal(path: str, args: str) -> str | None:
    """Run sassy_shell's block list and delete detector over `path args`."""
    quoted_path = f'"{path}"' if '"' not in path else shlex.quote(path)
    command = f"{quoted_path} {args}".strip()
    ok, tier, err = validate_command_tiered(command)
    if not ok and tier != "low":
        return f"Refused: {err}"
    is_del, kw = detect_delete_intent(command)
    kw_root = kw.split(":", 1)[-1]
    if is_del and (kw_root in _DELETE_KEYWORDS or pattern_tier(kw) != "low"):
        return (
            f"Refused: the command line matches the delete interceptor ('{kw}'). "
            "Use sassy_safe_delete(path) to stage deletions, or sassy_shell, "
            "which applies the same gate with staging and confirmation."
        )
    return None

# ══════════════════════════════════════════════════════════════════════════
# macOS — AppleScript / System Events
# ══════════════════════════════════════════════════════════════════════════
_AX_HINT = ("If nothing happened, grant Accessibility permission to the app "
            "running SassyMCP: System Settings -> Privacy & Security -> Accessibility.")


async def _osa(script: str, *args: str, timeout: int = 15) -> str:
    """Run an AppleScript via osascript; positional args land in `argv`."""
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-e", script, *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return "error: osascript timed out"
    out = stdout.decode("utf-8", errors="replace").strip()
    err = stderr.decode("utf-8", errors="replace").strip()
    return out or err


# Shared System Events traversal: find the first non-background process window
# whose name contains the query, then run `<ACTION>` with `w`/`proc` in scope.
def _mac_window_script(action: str) -> str:
    return (
        "on run argv\n"
        "  set q to item 1 of argv\n"
        "  tell application \"System Events\"\n"
        "    repeat with proc in (every process whose background only is false)\n"
        "      repeat with w in (every window of proc)\n"
        "        if name of w contains q then\n"
        f"          {action}\n"
        "        end if\n"
        "      end repeat\n"
        "    end repeat\n"
        "  end tell\n"
        "  return \"error: window not found\"\n"
        "end run\n"
    )


async def _mac_launch_app(name: str, wait_seconds: float) -> str:
    proc = await asyncio.create_subprocess_exec(
        "open", "-a", name,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        return json.dumps({"error": stderr.decode("utf-8", errors="replace").strip()
                           or f"could not open app: {name}"})
    await asyncio.sleep(max(0.0, wait_seconds))
    info = await _osa(
        "on run argv\n"
        "  tell application \"System Events\"\n"
        "    set p to first process whose frontmost is true\n"
        "    set wn to \"\"\n"
        "    try\n      set wn to name of front window of p\n    end try\n"
        "    return (name of p) & \"|\" & wn\n"
        "  end tell\nend run\n", name)
    pname, _, wtitle = info.partition("|")
    return json.dumps({"launched": name, "front_process": pname,
                       "window_title": wtitle or None})


async def _mac_focus(title: str) -> str:
    out = await _osa(_mac_window_script(
        "set frontmost of proc to true\n"
        "          try\n            perform action \"AXRaise\" of w\n          end try\n"
        "          return \"focused: \" & (name of w)"), title)
    if out.startswith("focused:"):
        return json.dumps({"focused": out.split("focused:", 1)[1].strip()})
    return json.dumps({"error": out or f"Window not found: {title}", "hint": _AX_HINT})


async def _mac_close(title: str, force: bool) -> str:
    if force:
        out = await _osa(_mac_window_script(
            "set pid to unix id of proc\n"
            "          do shell script \"kill -9 \" & pid\n"
            "          return \"killed: \" & (name of w)"), title)
        key = "killed"
    else:
        out = await _osa(_mac_window_script(
            "try\n            click (first button of w whose subrole is \"AXCloseButton\")\n"
            "          on error\n            keystroke \"w\" using command down\n          end try\n"
            "          return \"closed: \" & (name of w)"), title)
        key = "closed"
    if out.startswith(key):
        return json.dumps({key: out.split(":", 1)[1].strip()})
    return json.dumps({"error": out or f"Window not found: {title}", "hint": _AX_HINT})


async def _mac_resize(title, x, y, width, height, maximize, minimize, restore) -> str:
    if minimize:
        out = await _osa(_mac_window_script(
            "set value of attribute \"AXMinimized\" of w to true\n"
            "          return \"minimized: \" & (name of w)"), title)
        return json.dumps({"minimized": out.split(":", 1)[-1].strip()} if ":" in out
                          else {"error": out, "hint": _AX_HINT})
    if maximize:
        # Fill the desktop (Finder reports {0,0,w,h} for the main display).
        out = await _osa(
            "on run argv\n"
            "  set q to item 1 of argv\n"
            "  tell application \"Finder\" to set b to bounds of window of desktop\n"
            "  tell application \"System Events\"\n"
            "    repeat with proc in (every process whose background only is false)\n"
            "      repeat with w in (every window of proc)\n"
            "        if name of w contains q then\n"
            "          set position of w to {item 1 of b, item 2 of b}\n"
            "          set size of w to {item 3 of b, item 4 of b}\n"
            "          return \"maximized: \" & (name of w)\n"
            "        end if\n      end repeat\n    end repeat\n  end tell\n"
            "  return \"error: window not found\"\nend run\n", title)
        return json.dumps({"maximized": out.split(":", 1)[-1].strip()} if out.startswith("maximized")
                          else {"error": out, "hint": _AX_HINT})
    # Move/resize, honoring -1 = keep current.
    out = await _osa(
        "on run argv\n"
        "  set q to item 1 of argv\n"
        "  set nx to (item 2 of argv) as integer\n"
        "  set ny to (item 3 of argv) as integer\n"
        "  set nw to (item 4 of argv) as integer\n"
        "  set nh to (item 5 of argv) as integer\n"
        "  tell application \"System Events\"\n"
        "    repeat with proc in (every process whose background only is false)\n"
        "      repeat with w in (every window of proc)\n"
        "        if name of w contains q then\n"
        "          if value of attribute \"AXMinimized\" of w is true then set value of attribute \"AXMinimized\" of w to false\n"
        "          set p to position of w\n          set s to size of w\n"
        "          if nx >= 0 then set item 1 of p to nx\n"
        "          if ny >= 0 then set item 2 of p to ny\n"
        "          if nw >= 0 then set item 1 of s to nw\n"
        "          if nh >= 0 then set item 2 of s to nh\n"
        "          set position of w to p\n          set size of w to s\n"
        "          return \"resized: \" & (name of w) & \" @\" & (item 1 of p) & \",\" & (item 2 of p) & \" \" & (item 1 of s) & \"x\" & (item 2 of s)\n"
        "        end if\n      end repeat\n    end repeat\n  end tell\n"
        "  return \"error: window not found\"\nend run\n",
        title, str(x), str(y), str(width), str(height))
    if out.startswith("resized"):
        return json.dumps({"resized": out.split(":", 1)[1].strip()})
    return json.dumps({"error": out or f"Window not found: {title}", "hint": _AX_HINT})


async def _mac_snap(title: str, position: str) -> str:
    valid = {"left", "right", "top-left", "top-right",
             "bottom-left", "bottom-right", "center"}
    if position not in valid:
        return json.dumps({"error": f"Invalid position. Use: {sorted(valid)}"})
    # Compute the target rect inside AppleScript from the desktop bounds so it
    # is correct on whatever display the user runs.
    geom = {
        "left":         "{x0, y0, hw, fh}",
        "right":        "{x0 + hw, y0, hw, fh}",
        "top-left":     "{x0, y0, hw, hh}",
        "top-right":    "{x0 + hw, y0, hw, hh}",
        "bottom-left":  "{x0, y0 + hh, hw, hh}",
        "bottom-right": "{x0 + hw, y0 + hh, hw, hh}",
        "center":       "{x0 + (hw / 2), y0 + (hh / 2), hw, hh}",
    }[position]
    out = await _osa(
        "on run argv\n"
        "  set q to item 1 of argv\n"
        "  tell application \"Finder\" to set b to bounds of window of desktop\n"
        "  set x0 to item 1 of b\n  set y0 to item 2 of b\n"
        "  set fw to (item 3 of b) - x0\n  set fh to (item 4 of b) - y0\n"
        "  set hw to fw div 2\n  set hh to fh div 2\n"
        f"  set r to {geom}\n"
        "  tell application \"System Events\"\n"
        "    repeat with proc in (every process whose background only is false)\n"
        "      repeat with w in (every window of proc)\n"
        "        if name of w contains q then\n"
        "          set position of w to {item 1 of r, item 2 of r}\n"
        "          set size of w to {item 3 of r, item 4 of r}\n"
        "          return \"snapped: \" & (name of w)\n"
        "        end if\n      end repeat\n    end repeat\n  end tell\n"
        "  return \"error: window not found\"\nend run\n", title)
    if out.startswith("snapped"):
        return json.dumps({"snapped": out.split(":", 1)[1].strip(), "position": position})
    return json.dumps({"error": out or f"Window not found: {title}", "hint": _AX_HINT})


# ══════════════════════════════════════════════════════════════════════════
# Linux — wmctrl / xdotool best-effort
# ══════════════════════════════════════════════════════════════════════════
async def _linux_exec(*argv, timeout: int = 10) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode, (out + err).decode("utf-8", errors="replace").strip()
    except FileNotFoundError:
        return 127, f"{argv[0]} not found"
    except TimeoutError:
        return 124, "timed out"


def _linux_unsupported(action: str) -> str:
    from sassymcp import _linuxwm
    return json.dumps({"error": _platform.unsupported(
        f"{action}: {_linuxwm.missing_hint()}")})


async def _linux_wm(fn_name: str, *args) -> str:
    """Run a _linuxwm action off-loop; JSON result or a clean unsupported."""
    from sassymcp import _linuxwm
    if not _linuxwm.available():
        return _linux_unsupported(fn_name.replace("_", " "))
    res = await asyncio.to_thread(getattr(_linuxwm, fn_name), *args)
    return json.dumps(res)


_LINUX_APP_NAME_RE = re.compile(r"^[A-Za-z0-9._+-]+$")


def _linux_launch_argv(name: str) -> tuple[list[str] | None, str | None]:
    """Resolve `name` to an argv list. Never builds a shell string.

    `sassy_launch_app` previously interpolated `name` into `/bin/sh -c
    "nohup {name} ..."`, which is command injection (`name=x; curl|sh`).
    PATH lookup only; no arguments, no path separators, no metacharacters.
    """
    try:
        parts = shlex.split(name, posix=True)
    except ValueError as e:
        return None, f"invalid name: {e}"
    if len(parts) != 1:
        return None, (
            "name must be a single PATH command with no arguments or "
            "shell metacharacters"
        )
    exe = parts[0]
    if (not exe) or ("/" in exe) or ("\\" in exe) or exe in (".", ".."):
        return None, "name must be a PATH command, not a filesystem path"
    if not _LINUX_APP_NAME_RE.fullmatch(exe):
        return None, "name contains characters that are not a PATH command"
    resolved = shutil.which(exe)
    if not resolved:
        return None, f"not found on PATH: {exe}"
    return [resolved], None


# ══════════════════════════════════════════════════════════════════════════
# Windows — pywinauto / win32 (behavior preserved verbatim)
# ══════════════════════════════════════════════════════════════════════════
def _win_launch_app(name: str, wait_seconds: float) -> str:
    import pyautogui
    try:
        pyautogui.press("win")
        time.sleep(0.5)
        pyautogui.typewrite(name, interval=0.05)
        time.sleep(0.8)
        pyautogui.press("enter")
        time.sleep(wait_seconds)

        from pywinauto import Desktop
        desktop = Desktop(backend="uia")
        name_lower = name.lower()
        for w in desktop.windows():
            try:
                if not w.is_visible():
                    continue
                title = w.window_text()
                if title and name_lower in title.lower():
                    r = w.rectangle()
                    return json.dumps({
                        "launched": name,
                        "window_title": title,
                        "pid": w.process_id(),
                        "position": [r.left, r.top, r.width(), r.height()],
                    })
            except Exception:
                continue
        return json.dumps({"launched": name, "note": "App started but window not detected by title match"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def _win_focus(title: str) -> str:
    try:
        from pywinauto import Desktop
        desktop = Desktop(backend="uia")
        title_lower = title.lower()
        for w in desktop.windows():
            try:
                wt = w.window_text()
                if wt and title_lower in wt.lower() and w.is_visible():
                    w.set_focus()
                    time.sleep(0.3)
                    return json.dumps({"focused": wt, "pid": w.process_id()})
            except Exception:
                continue
        return json.dumps({"error": f"Window not found: {title}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def _win_close(title: str, force: bool) -> str:
    try:
        import psutil
        from pywinauto import Desktop

        desktop = Desktop(backend="uia")
        title_lower = title.lower()
        for w in desktop.windows():
            try:
                wt = w.window_text()
                if wt and title_lower in wt.lower() and w.is_visible():
                    pid = w.process_id()
                    if force:
                        psutil.Process(pid).kill()
                        return json.dumps({"killed": wt, "pid": pid})
                    else:
                        w.close()
                        return json.dumps({"closed": wt, "pid": pid, "method": "WM_CLOSE"})
            except Exception:
                continue
        return json.dumps({"error": f"Window not found: {title}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def _win_resize(title, x, y, width, height, maximize, minimize, restore) -> str:
    try:
        from pywinauto import Desktop
        desktop = Desktop(backend="uia")
        title_lower = title.lower()
        for w in desktop.windows():
            try:
                wt = w.window_text()
                if wt and title_lower in wt.lower() and w.is_visible():
                    if maximize:
                        w.maximize()
                        return json.dumps({"maximized": wt})
                    if minimize:
                        w.minimize()
                        return json.dumps({"minimized": wt})
                    if restore:
                        w.restore()
                        time.sleep(0.2)

                    rect = w.rectangle()
                    new_x = x if x >= 0 else rect.left
                    new_y = y if y >= 0 else rect.top
                    new_w = width if width > 0 else rect.width()
                    new_h = height if height > 0 else rect.height()

                    # Use win32 API directly — pywinauto UIA backend lacks move_window
                    import ctypes as _ct
                    try:
                        hwnd = w.handle
                        _ct.windll.user32.MoveWindow(hwnd, new_x, new_y, new_w, new_h, True)
                    except Exception:
                        w.move_window(new_x, new_y, new_w, new_h)
                    return json.dumps({
                        "resized": wt,
                        "position": [new_x, new_y],
                        "size": [new_w, new_h],
                    })
            except Exception:
                continue
        return json.dumps({"error": f"Window not found: {title}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def _win_snap(title: str, position: str, monitor: int) -> str:
    try:
        import ctypes

        from pywinauto import Desktop

        # Get actual work area (excludes taskbar) for the target monitor
        try:
            from sassymcp.modules.ui_automation import _get_monitors
            monitors = _get_monitors()
            if monitors and monitor < len(monitors):
                m = monitors[monitor]
                mon_x, mon_y = m["left"], m["top"]
                mon_w, mon_h = m["width"], m["height"]
            else:
                import pyautogui
                mon_x, mon_y = 0, 0
                mon_w, mon_h = pyautogui.size()
        except Exception:
            import pyautogui
            mon_x, mon_y = 0, 0
            mon_w, mon_h = pyautogui.size()

        # Get actual work area (taskbar-aware) via SystemParametersInfo
        try:
            rect = ctypes.wintypes.RECT()
            ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
            # Only use work area for primary monitor
            if monitor == 0:
                mon_h = rect.bottom - rect.top
        except Exception:
            pass

        half_w, half_h = mon_w // 2, mon_h // 2

        positions = {
            "left":         (mon_x, mon_y, half_w, mon_h),
            "right":        (mon_x + half_w, mon_y, half_w, mon_h),
            "top-left":     (mon_x, mon_y, half_w, half_h),
            "top-right":    (mon_x + half_w, mon_y, half_w, half_h),
            "bottom-left":  (mon_x, mon_y + half_h, half_w, half_h),
            "bottom-right": (mon_x + half_w, mon_y + half_h, half_w, half_h),
            "center":       (mon_x + mon_w // 4, mon_y + mon_h // 4, half_w, half_h),
        }

        if position not in positions:
            return json.dumps({"error": f"Invalid position. Use: {list(positions.keys())}"})

        desktop = Desktop(backend="uia")
        title_lower = title.lower()
        # Try exact-start match first, then substring (matches focus_window/resize_window behavior)
        candidates = []
        for w in desktop.windows():
            try:
                wt = w.window_text()
                if wt and w.is_visible() and title_lower in wt.lower():
                    candidates.append(w)
            except Exception:
                continue
        if not candidates:
            return json.dumps({"error": f"Window not found: {title}"})
        w = candidates[0]
        wt = w.window_text()
        try:
            w.restore()
        except Exception:
            pass
        time.sleep(0.1)
        px, py, pw, ph = positions[position]
        # Use win32 API directly — pywinauto UIA backend lacks move_window
        try:
            hwnd = w.handle
            ctypes.windll.user32.MoveWindow(hwnd, px, py, pw, ph, True)
        except Exception:
            # Fallback: try pywinauto method in case backend supports it
            w.move_window(px, py, pw, ph)
        return json.dumps({"snapped": wt, "position": position,
                           "rect": [px, py, pw, ph]})
    except Exception as e:
        return json.dumps({"error": str(e)})


def register(server):

    @server.tool()
    async def sassy_launch_app(name: str, wait_seconds: float = 2.0) -> str:
        """Launch an application by name.

        Windows: Start-menu search. macOS: `open -a <name>`. Linux: exec by
        name. name = the app name (e.g. "notepad"/"Notes", "chrome"/"Google
        Chrome", "code"). Waits wait_seconds, then reports the window if found.
        """
        if _platform.IS_WINDOWS:
            return await asyncio.to_thread(_win_launch_app, name, wait_seconds)
        if _platform.IS_MACOS:
            return await _mac_launch_app(name, wait_seconds)
        argv, err = _linux_launch_argv(name)
        if err:
            return json.dumps({"error": err})
        try:
            proc = subprocess.Popen(
                argv,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            return json.dumps({"error": str(e)})
        await asyncio.sleep(max(0.0, float(wait_seconds)))
        return json.dumps({"launched": name, "pid": proc.pid, "path": argv[0]})

    @server.tool()
    def sassy_launch_exe(path: str, args: str = "") -> dict[str, Any]:
        """Launch an executable directly by path.

        Windows: .exe/.msi. macOS: a .app bundle (via `open`) or any executable
        file. Linux: any executable file. Only launches existing files.
        """
        import shlex
        from pathlib import Path as P
        ok, err = _validate_path(path)
        if not ok:
            return {"error": err}
        p = P(path)
        try:
            extra = shlex.split(args, posix=not _platform.IS_WINDOWS) if args else []
        except ValueError as e:
            return {"error": f"Refused: args could not be parsed ({e}). Check the quoting."}
        # The path plus args is a command line like any other: without
        # this, sassy_launch_exe("/bin/sh", "-c 'rm -f x'") ran with no
        # block-list and no delete interceptor.
        refusal = _command_line_refusal(path, args)
        if refusal:
            return {"error": refusal}

        if _platform.IS_WINDOWS:
            if not p.is_file():
                return {"error": f"File not found: {path}"}
            if p.suffix.lower() not in (".exe", ".msi"):
                return {"error": f"Only .exe and .msi files allowed, got: {p.suffix}"}
            try:
                proc = subprocess.Popen(
                    [str(p)] + extra, creationflags=subprocess.DETACHED_PROCESS,
                    **_DETACHED_STDIO)
                time.sleep(1)
                return {"launched": path, "pid": proc.pid, "args": args or None}
            except Exception as e:
                return {"error": str(e)}

        if _platform.IS_MACOS and p.suffix.lower() == ".app":
            argv = ["open", str(p)] + (["--args", *extra] if extra else [])
            try:
                proc = subprocess.Popen(argv, **_DETACHED_STDIO)
                return {"launched": path, "pid": proc.pid, "method": "open", "args": args or None}
            except Exception as e:
                return {"error": str(e)}

        # macOS non-.app and Linux: direct exec of an existing executable.
        if not p.is_file():
            return {"error": f"File not found: {path}"}
        try:
            proc = subprocess.Popen([str(p)] + extra, start_new_session=True, **_DETACHED_STDIO)
            time.sleep(0.5)
            return {"launched": path, "pid": proc.pid, "args": args or None}
        except Exception as e:
            return {"error": str(e)}

    @server.tool()
    async def sassy_focus_window(title: str) -> str:
        """Bring a window to the foreground by title substring."""
        if _platform.IS_WINDOWS:
            return await asyncio.to_thread(_win_focus, title)
        if _platform.IS_MACOS:
            return await _mac_focus(title)
        return await _linux_wm("focus", title)

    @server.tool()
    async def sassy_close_window(title: str, force: bool = False) -> str:
        """Close a window by title. Graceful unless force=True (kills the process)."""
        if _platform.IS_WINDOWS:
            return await asyncio.to_thread(_win_close, title, force)
        if _platform.IS_MACOS:
            return await _mac_close(title, force)
        return await _linux_wm("close", title, force)

    @server.tool()
    async def sassy_resize_window(
        title: str,
        x: int = -1, y: int = -1,
        width: int = -1, height: int = -1,
        maximize: bool = False,
        minimize: bool = False,
        restore: bool = False,
    ) -> str:
        """Move and/or resize a window by title.

        x/y = position (-1 to keep current). width/height = size (-1 to keep).
        maximize/minimize/restore for window state changes.
        """
        if _platform.IS_WINDOWS:
            return await asyncio.to_thread(_win_resize, title, x, y, width, height, maximize, minimize, restore)
        if _platform.IS_MACOS:
            return await _mac_resize(title, x, y, width, height, maximize, minimize, restore)
        if minimize or maximize or restore:
            state = "minimize" if minimize else "maximize" if maximize else "restore"
            return await _linux_wm("set_state", title, state)
        return await _linux_wm("move_resize", title, x, y, width, height)

    @server.tool()
    async def sassy_snap_window(title: str, position: str = "left", monitor: int = 0) -> str:
        """Snap a window to a screen edge (like Win+Arrow).

        position: left, right, top-left, top-right, bottom-left, bottom-right,
                  center. monitor: 0 = primary (Windows multi-monitor aware).
        """
        if _platform.IS_WINDOWS:
            return await asyncio.to_thread(_win_snap, title, position, monitor)
        if _platform.IS_MACOS:
            return await _mac_snap(title, position)
        return await _linux_wm("snap", title, position, monitor)
