# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""ProcessManager - Windows + Android process control.

Updated with:
- sassy_kill_all_sassymcp (one-click SassyMCP zombie killer for Grok/Claude Desktop lock issues)
- Graceful shutdown support (SIGINT/SIGTERM handling + cleanup)
"""

import asyncio
import os
import platform
import time
from typing import Any

import psutil

_PY_NAME_PREFIXES = ("python", "pypy")


def _basename(token: str) -> str:
    """Lower-cased file name of an argv token, without .exe / -script.py."""
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", "-script.py", "-script.pyw"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


def _is_sassymcp_server(name: str, cmdline: list[str]) -> bool:
    """True only for a real SassyMCP server process.

    A substring test on the command line also matched an editor with the
    repository open, a shell whose cwd argument mentions the project, or a
    `grep sassymcp`. Recognised forms:
      - the frozen exe / console script itself   (sassymcp, sassymcp.exe)
      - python -m sassymcp[.submodule] ...
      - python /path/to/bin/sassymcp ...         (pip console script)
      - uv run [options] sassymcp ...
    """
    argv = [str(a) for a in (cmdline or []) if a]
    if not argv:
        return _basename(name or "") == "sassymcp"
    exe = _basename(argv[0])
    if exe == "sassymcp":
        return True
    if exe.startswith(_PY_NAME_PREFIXES):
        skip = False
        for i, tok in enumerate(argv[1:], start=1):
            if skip:  # the value of a preceding -X / -W
                skip = False
                continue
            if tok in ("-X", "-W"):
                skip = True
                continue
            if tok == "-m":
                mod = argv[i + 1] if i + 1 < len(argv) else ""
                return mod == "sassymcp" or mod.startswith("sassymcp.")
            if tok == "-c":
                return False
            if not tok.startswith("-"):
                return _basename(tok) == "sassymcp"  # the script being run
        return False
    if exe == "uv" and len(argv) > 2 and argv[1] == "run":
        return any(_basename(t) == "sassymcp" for t in argv[2:] if not t.startswith("-"))
    return False


def _own_lineage() -> set[int]:
    """PIDs of this process and all of its ancestors (parent, supervisor,
    the MCP client that launched it, ...)."""
    pids = {os.getpid(), os.getppid()}
    try:
        pids.update(p.pid for p in psutil.Process().parents())
    except psutil.Error:
        pass
    return pids


def register(server):

    @server.tool()
    def sassy_processes(filter_str: str = "", sort_by: str = "cpu") -> dict[str, Any]:
        """List running processes. sort_by: cpu, memory, name.

        Returns {"count": <matching>, "shown": <n>, "processes": [...]} with
        the top 50 by the sort key.
        """
        procs = []
        for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
            try:
                info = p.info
                if filter_str and filter_str.lower() not in info["name"].lower():
                    continue
                procs.append({
                    "pid": info["pid"],
                    "name": info["name"],
                    "cpu": info["cpu_percent"] or 0,
                    "mem_mb": round((info["memory_info"].rss if info["memory_info"] else 0) / 1048576, 1)
                })
            except Exception:
                continue
        key = {"cpu": "cpu", "memory": "mem_mb", "name": "name"}.get(sort_by, "cpu")
        procs.sort(key=lambda x: x[key], reverse=(key != "name"))
        # A dict, as annotated: a bare list fails FastMCP output validation.
        return {"count": len(procs), "shown": min(len(procs), 50), "processes": procs[:50]}

    @server.tool()
    def sassy_kill_process(pid: int, force: bool = False) -> str:
        """Kill a process by PID.

        Refuses PID 0/1 (and negative values, which signal whole process
        groups), this server itself, and its ancestors (parent / supervisor
        / the MCP client that launched it).
        """
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
            return f"Refused: PID {pid} is not a killable process (PID must be > 1)"
        if pid == os.getpid():
            return "Refused: that is this SassyMCP server's own PID"
        if pid in _own_lineage():
            return (f"Refused: PID {pid} is an ancestor of this server (its parent, "
                    "supervisor or the MCP client that launched it)")
        try:
            p = psutil.Process(pid)
            name = p.name()
            p.kill() if force else p.terminate()
            return f"Terminated {name} (PID: {pid})"
        except psutil.NoSuchProcess:
            return f"Error: No process with PID {pid}"
        except psutil.AccessDenied:
            return f"Error: Access denied to kill PID {pid}"
        except Exception as e:
            return f"Error: {e}"

    @server.tool()
    async def sassy_android_processes(device: str = "") -> str:
        """List running processes on Android device."""
        if device:
            from sassymcp.modules._security import validate_adb_device
            ok, err = validate_adb_device(device)
            if not ok:
                return f"Error: {err}"
        args = ["adb"] + (["-s", device] if device else []) + ["shell", "ps -A -o PID,NAME,%CPU,RSS"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            return stdout.decode("utf-8", errors="replace").strip()
        except TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return "Timed out after 15s"
        except FileNotFoundError:
            return "Error: adb not found"
        except Exception as e:
            return f"Error: {e}"

    @server.tool()
    def sassy_system_info() -> dict[str, Any]:
        """Get system resource summary."""
        cpu = psutil.cpu_percent(interval=1)
        mem = psutil.virtual_memory()
        disk_path = "C:\\" if os.name == "nt" else "/"
        disk = psutil.disk_usage(disk_path)
        uptime = time.time() - psutil.boot_time()
        return {
            "hostname": platform.node(),
            "os": f"{platform.system()} {platform.release()}",
            "cpu_percent": cpu,
            "cpu_cores": psutil.cpu_count(),
            "ram_total_gb": round(mem.total / 1073741824, 1),
            "ram_used_gb": round(mem.used / 1073741824, 1),
            "ram_percent": mem.percent,
            "disk_total_gb": round(disk.total / 1073741824, 1),
            "disk_percent": disk.percent,
            "uptime": f"{int(uptime//3600)}h {int((uptime%3600)//60)}m",
        }

    @server.tool()
    async def sassy_kill_all_sassymcp(force: bool = False) -> dict[str, Any]:
        """One-click nuclear option: kill every OTHER SassyMCP server process.

        Fixes the "another program is currently using this process" lock that
        any MCP client (Claude Desktop, Cursor, Windsurf, Cline, Grok) can
        leave behind when its prior connection didn't shut down cleanly.

        Only real server processes match: the sassymcp executable / console
        script, `python -m sassymcp...`, and `uv run sassymcp`. A process that
        merely mentions "sassymcp" in its arguments (an editor with the repo
        open, a grep) is never touched, and neither is this server or any of
        its ancestors (parent, supervisor, the launching MCP client).

        force=True sends kill() instead of a graceful terminate().
        """
        protected = _own_lineage()

        killed = []
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                info = proc.info
                if info["pid"] in protected or info["pid"] <= 1:
                    continue  # Never kill ourselves or what keeps us running

                argv = info.get("cmdline") or []
                cmdline = " ".join(argv).lower()
                matched = _is_sassymcp_server(info.get("name") or "", argv)
                if matched:
                    try:
                        proc.kill() if force else proc.terminate()
                        killed.append({
                            "pid": info["pid"],
                            "name": info.get("name"),
                            "cmdline": cmdline[:120]
                        })
                    except Exception:
                        pass
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        await asyncio.sleep(0.5)  # Give Windows time to release file locks

        return {
            "status": "killed",
            "count": len(killed),
            "processes": killed,
            "note": "Other SassyMCP server processes terminated (this server and its ancestors were left running). You can now safely restart the MCP client / SassyMCP."
        }


# Shutdown is handled by server.py — do not register competing signal handlers here.


if __name__ == "__main__":
    print("This module should be imported by server.py, not run directly.")