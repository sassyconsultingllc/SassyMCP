# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Clipboard - Cross-device clipboard (host <-> Android).

The host clipboard is read/written via the OS-native tool resolved at the
head (see _platform): Get-Clipboard/Set-Clipboard on Windows, pbpaste/pbcopy
on macOS, xclip/xsel on Linux.

Security:
- ADB device identifiers validated
- Android clipboard uses base64 encoding only (no shell escaping fallback)
- Host clipboard uses stdin piping (no string interpolation)
"""

import asyncio
import base64
import re

from sassymcp import _platform
from sassymcp.modules._security import validate_adb_device


async def _kill_and_reap(proc) -> None:
    """Kill a still-running child and wait for it, so nothing is leaked."""
    if proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except (TimeoutError, asyncio.CancelledError, Exception):
        pass


async def _safe_wait(proc, timeout=10):
    """Wait for process with timeout; kill AND reap on timeout or cancel."""
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        await _kill_and_reap(proc)
        raise


async def _safe_wait_stdin(proc, data, timeout=10):
    """Wait for process with stdin input and timeout; kill and reap on timeout."""
    try:
        return await asyncio.wait_for(
            proc.communicate(input=data), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        await _kill_and_reap(proc)
        raise


def _validated_device_args(device: str) -> list[str] | str:
    """Return device args or error string."""
    if not device:
        return []
    ok, err = validate_adb_device(device)
    if not ok:
        return err
    return ["-s", device]


def register(server):
    @server.tool()
    async def sassy_clipboard_get() -> str:
        """Get the system clipboard text."""
        proc = await asyncio.create_subprocess_exec(
            *_platform.clipboard_get_argv(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, _ = await _safe_wait(proc)
            return stdout.decode("utf-8", errors="replace").strip()
        except TimeoutError:
            return "Timed out after 10s"

    @server.tool()
    async def sassy_clipboard_set(text: str) -> str:
        """Set the system clipboard text."""
        proc = await asyncio.create_subprocess_exec(
            *_platform.clipboard_set_argv(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await _safe_wait_stdin(proc, text.encode("utf-8"))
            return f"Clipboard set ({len(text)} chars)"
        except TimeoutError:
            return "Timed out after 10s"

    @server.tool()
    async def sassy_clipboard_to_android(device: str = "") -> str:
        """Send the host clipboard to Android via base64 encoding."""
        dev = _validated_device_args(device)
        if isinstance(dev, str):
            return f"Error: {dev}"

        proc = await asyncio.create_subprocess_exec(
            *_platform.clipboard_get_argv(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, _ = await _safe_wait(proc)
        except TimeoutError:
            return "Timed out reading clipboard"
        text = stdout.decode("utf-8", errors="replace").strip()
        if not text:
            return "Host clipboard is empty"

        # Base64 encode — safe for shell interpolation (alphanumeric + /+=)
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        if not re.match(r'^[A-Za-z0-9+/=]+$', b64):
            return "Error: unexpected base64 output"

        args = ["adb"] + dev
        args.extend(["shell", f"echo {b64} | base64 -d | am broadcast -a clipper.set -e text -"])
        proc2 = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await _safe_wait(proc2)
        except TimeoutError:
            return "Timed out sending to Android"
        return f"Sent to Android: {text[:50]}..."

    @server.tool()
    async def sassy_clipboard_from_android(device: str = "") -> str:
        """Get Android clipboard to the host."""
        dev = _validated_device_args(device)
        if isinstance(dev, str):
            return f"Error: {dev}"

        args = ["adb"] + dev + ["shell", "am broadcast -a clipper.get"]
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, _ = await _safe_wait(proc)
            return stdout.decode("utf-8", errors="replace").strip()[:200]
        except TimeoutError:
            return "Timed out after 10s"
