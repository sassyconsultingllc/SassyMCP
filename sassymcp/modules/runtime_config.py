# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Runtime Config — Full DC-parity dynamic configuration and system info.

Provides get_config (rich system snapshot), set_config_value,
and get_recent_tool_calls (session history from audit log).
Persisted to $SASSYMCP_HOME/config.json (default ~/.sassymcp/config.json).
"""

import json
import logging
import os
import platform
import sys
import time
from typing import Any

from sassymcp import __version__, _platform
from sassymcp._atomic import atomic_write_json
from sassymcp._paths import CONFIG_FILE
from sassymcp._paths import HOME as CONFIG_DIR

logger = logging.getLogger("sassymcp.config")

_DEFAULTS = {
    # Host-appropriate: powershell on Windows, the login shell (zsh/bash/sh)
    # on macOS/Linux/BSD. Resolved once at import via the platform head.
    "defaultShell": _platform.default_shell(),
    "fileReadLineLimit": 1000,
    "fileWriteLineLimit": 500,
    "allowedDirectories": [],
    "blockedCommands": [],
    # interceptor.destructiveAction: "block" (default — return error string)
    #                                "confirm" (return confirm-token JSON;
    #                                client calls sassy_shell_confirm to run)
    "interceptor.destructiveAction": "block",
    # interceptor.scanStringLiterals: when False (default), block-list words
    # found ONLY inside quoted strings are reported as low-tier and allowed
    # by sassy_shell after a log entry. Set True to restore strict scanning.
    "interceptor.scanStringLiterals": False,
    # ── Permission engine (sassymcp.policy) ──────────────────────────
    # permission.mode: "" (default — derive from interceptor.destructiveAction
    #   for back-compat: block->strict, confirm->confirm) or one of:
    #   "strict"  — block destructive patterns everywhere (today's behavior)
    #   "confirm" — destructive patterns return a confirm token
    #   "sandbox" — relaxed gating INSIDE sandboxRoots; any path resolving
    #               OUTSIDE every root is denied (ungated-LLM-but-jailed mode)
    #   "bypass"  — allow everything except protected paths (explicit, audited)
    "permission.mode": "",
    # permission.sandboxRoots: absolute paths that bound sandbox mode. Empty
    # = use the process CWD (the "project folder") as the single root.
    "permission.sandboxRoots": [],
    # permission.rules: Claude-Code-style allow/ask/deny rules evaluated
    # before the mode default; first match wins. Each rule is a dict:
    #   {"action": "allow"|"ask"|"deny", "tool": <glob>, "path": <glob>,
    #    "command": <regex>}  (omitted fields match anything)
    "permission.rules": [],
    # ── Control Panel (sassymcp.control_panel) ───────────────────────
    # panel.enabled: start the loopback web UI at server startup. Opt-in
    #   (default off) so stdio installs don't open a port unexpectedly;
    #   `sassy_panel start` flips it on and launches immediately.
    "panel.enabled": False,
    # panel.port: preferred loopback port (auto-increments if taken).
    "panel.port": 8765,
    # ── HTTP bind (sassymcp._httpbind) ─────────────────────────────────
    # http.host / http.port: bind address for --http / --serve mode.
    # Precedence: CLI flags (--host/--port) > SASSYMCP_HOST/SASSYMCP_PORT
    # env vars > these keys > built-in defaults (127.0.0.1:21001).
    # Changing them while the server runs triggers an automatic restart
    # (standalone) or supervised respawn so the new port takes effect
    # without a manual restart.
    "http.host": "127.0.0.1",
    "http.port": 21001,
    # http.ssl: serve HTTPS with the self-signed cert (same as --ssl).
    "http.ssl": False,
    # http.liveReload: watch config.json and apply changes without a manual
    # restart (SASSYMCP_NO_CONFIG_WATCH=1 disables the watcher entirely).
    "http.liveReload": True,
    # ── Separate desktop (sassymcp._desktop, Linux) ───────────────────
    # desktop.mode: "shared" (GUI tools use the user's own mouse, keyboard
    #   and screen) or "isolated" (they get a private virtual display).
    #   SASSYMCP_DESKTOP overrides it. Read once, at startup.
    "desktop.mode": "shared",
    # desktop.backend: "auto" (xvnc, then xvfb), "xvnc", "xvfb" or "xephyr".
    "desktop.backend": "auto",
    "desktop.size": "1600x900",
    # desktop.wm: "auto", "none", or a window manager name.
    "desktop.wm": "auto",
    # desktop.shareProfile: False gives apps on the separate desktop their
    #   own settings, cache and runtime folders, so a single-instance app
    #   cannot hand its window to the copy on the user's real screen.
    "desktop.shareProfile": False,
    # ── Browser tools (sassymcp.modules.browser) ──────────────────────
    # browser.path: Chrome/Chromium/Edge/Brave executable. Empty = detect.
    "browser.path": "",
    # browser.profile: name of the browser profile SassyMCP keeps for itself.
    "browser.profile": "default",
    # browser.allowPrivate: allow pages on localhost and the LAN.
    "browser.allowPrivate": False,
    # browser.idleMinutes: close an unused browser after this long. 0 = never.
    "browser.idleMinutes": 15,
    # browser.maxDownloads / maxDownloadMB: per-session download limits.
    "browser.maxDownloads": 20,
    "browser.maxDownloadMB": 1024,
    # ── Sassy Browser link (sassymcp.modules.sbrowser) ────────────────
    # sbrowser.host / sbrowser.port: where the running Sassy Browser listens.
    "sbrowser.host": "127.0.0.1",
    "sbrowser.port": 9998,
    # sbrowser.tokenFile: the browser's mcp_token.txt. Empty = detect.
    "sbrowser.tokenFile": "",
    # sbrowser.allowRemote: connect to an address that is not this computer.
    # The token is not sent, but the rest crosses the network unencrypted.
    "sbrowser.allowRemote": False,
    # ── Token scopes (sassymcp._scopes) ───────────────────────────────
    # auth.enforceScopes: a token needs `write` for tools that change
    # things and `admin` for shell, sessions and safety settings. False
    # restores the old behavior where any valid token could call any tool.
    "auth.enforceScopes": True,
}

_config: dict = {}
_start_time = time.time()


def _load():
    # No `global _config` needed: this only mutates the dict in place via
    # .update(), it never rebinds the name. Declaring global here implied a
    # rebinding that does not happen.
    try:
        if CONFIG_FILE.exists():
            raw = json.loads(CONFIG_FILE.read_text())
            _config.update(raw)
    except Exception as e:
        logger.warning(f"Failed to load config: {e}")
    for k, v in _DEFAULTS.items():
        _config.setdefault(k, v)


def _save():
    try:
        atomic_write_json(CONFIG_FILE, _config)
    except Exception as e:
        logger.warning(f"Failed to save config: {e}")


def get(key: str, default=None):
    if not _config:
        _load()
    return _config.get(key, default)


def reload():
    """Re-read config.json from disk, replacing the in-memory config.

    Used by the server's live-reload watcher so edits made while the
    server runs take effect. On a corrupt/unreadable file the last good
    config is kept (fail static, never fail empty).
    """
    fresh: dict = {}
    try:
        if CONFIG_FILE.exists():
            fresh.update(json.loads(CONFIG_FILE.read_text()))
    except Exception as e:
        logger.warning(f"Failed to reload config (keeping previous): {e}")
        return
    for k, v in _DEFAULTS.items():
        fresh.setdefault(k, v)
    _config.clear()
    _config.update(fresh)


def set_val(key: str, value):
    if not _config:
        _load()
    _config[key] = value
    _save()


_load()


def _get_system_info() -> dict:
    """Gather rich system info matching DC's get_config output."""
    import psutil

    proc = psutil.Process(os.getpid())
    mem = proc.memory_info()

    # Python info
    py_info = {
        "version": platform.python_version(),
        "implementation": platform.python_implementation(),
        "executable": sys.executable,
    }

    # OS info
    os_info = {
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "machine": platform.machine(),
        "node": platform.node(),
    }

    # Memory
    vm = psutil.virtual_memory()
    mem_info = {
        "process_rss_mb": round(mem.rss / 1048576, 2),
        "process_vms_mb": round(mem.vms / 1048576, 2),
        "system_total_gb": round(vm.total / 1073741824, 2),
        "system_available_gb": round(vm.available / 1073741824, 2),
        "system_percent": vm.percent,
    }

    # Disk for common drives
    disks = {}
    for letter in ("C", "V"):
        try:
            usage = psutil.disk_usage(f"{letter}:\\")
            disks[f"{letter}:"] = {
                "total_gb": round(usage.total / 1073741824, 2),
                "free_gb": round(usage.free / 1073741824, 2),
                "percent_used": usage.percent,
            }
        except Exception:
            pass

    return {
        "platform": os_info,
        "python": py_info,
        "memory": mem_info,
        "disks": disks,
        "pid": os.getpid(),
        "uptime_seconds": int(time.time() - _start_time),
        "cpu_count": psutil.cpu_count(),
    }


def _get_tool_usage_stats() -> dict:
    """Pull stats from audit log if available."""
    try:
        from sassymcp.modules.audit import get_stats
        return get_stats()
    except Exception:
        return {"note": "audit module not loaded"}


def _panel_operator_reply(cp, port) -> dict:
    """Print the tokenized panel URL for the operator; return it tokenless.

    The token goes to the server's console (stderr) only, never into the
    tool result, the log file or the audit trail.
    """
    # panel_info reports the actual bound port when running, else `port`.
    info = cp.panel_info(port=port)
    printed = True
    try:
        stream = sys.__stderr__ or sys.stderr
        print(f"SassyMCP Control Panel: {info['url']}", file=stream, flush=True)
    except Exception:
        printed = False
    return {
        "url": cp.panel_base_url(port=info["port"]),
        "port": info["port"],
        "token": "(not shown to MCP sessions)",
        "note": (
            ("The tokenized URL was printed on the server console (stderr). "
             if printed else "The server console could not be written to. ")
            + f"The token is also stored owner-only in {CONFIG_DIR / 'control_panel.token'}."
        ),
    }


# Keys an MCP session must not set for itself: each one widens what that
# same session may do (turn the interceptor off, bind the server to the
# network, open the control panel, reach the LAN from the browser).
# sassy_permission asks for confirm='YES' before the same change; a plain
# sassy_set_config call used to make it with no confirmation at all.
_SESSION_LOCKED_PREFIXES = ("permission.", "interceptor.", "http.", "panel.", "auth.")
# The sbrowser.* keys say where the Sassy Browser token is read from and sent
# to: pointed elsewhere, the token goes to whoever listens there.
_SESSION_LOCKED_KEYS = frozenset({
    "browser.allowPrivate",
    "sbrowser.host", "sbrowser.port", "sbrowser.tokenFile", "sbrowser.allowRemote",
})


def _allowed_dirs_refusal(current: list, new: list) -> str | None:
    """allowedDirectories may only be narrowed from a session.

    An empty list means "no restriction", so emptying a set list, or
    adding a directory that is not inside one already allowed, widens
    what the file tools can reach.
    """
    from pathlib import Path

    if not current:
        return None  # nothing is restricted yet: any list narrows
    where = (f"Widen it in the Control Panel (sassy_panel) or by editing "
             f"{CONFIG_FILE}.")
    if not new:
        return ("allowedDirectories can only be narrowed through this tool; "
                f"an empty list removes the restriction. {where}")
    try:
        roots = [Path(d).resolve() for d in current]
        for d in new:
            r = Path(d).resolve()
            if not any(r == root or root in r.parents for root in roots):
                return ("allowedDirectories can only be narrowed through this "
                        f"tool; '{d}' is outside the current list {current}. "
                        f"{where}")
    except (OSError, ValueError) as e:
        return f"allowedDirectories has a path that cannot be resolved: {e}"
    return None


def _set_config_refusal(key: str, value) -> str | None:
    """Why sassy_set_config may not write `value` to `key`, else None."""
    if key.startswith(_SESSION_LOCKED_PREFIXES) or key in _SESSION_LOCKED_KEYS:
        return (
            f"'{key}' controls what this MCP session is allowed to do and "
            "cannot be changed through sassy_set_config. Change it in the "
            "Control Panel (sassy_panel), with sassy_permission where it "
            f"applies, with the sassymcp CLI, or by editing {CONFIG_FILE}."
        )
    default = _DEFAULTS[key]
    if isinstance(default, bool):
        ok = isinstance(value, bool)
    elif isinstance(default, int):
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(default, list):
        ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
    else:
        ok = isinstance(value, type(default))
    if not ok:
        return (
            f"'{key}' takes a {type(default).__name__}"
            f"{' of strings' if isinstance(default, list) else ''}, "
            f"got {type(value).__name__}"
        )
    if key == "allowedDirectories":
        why = _allowed_dirs_refusal(_config.get(key) or [], value)
        if why:
            return why
    if key == "blockedCommands":
        current = _config.get(key) or []
        missing = [c for c in current if c not in value]
        if missing:
            return (
                "blockedCommands can only grow through this tool; the new "
                f"value drops {missing}. Remove entries in the Control Panel "
                f"or by editing {CONFIG_FILE}."
            )
    return None


def register(server):

    @server.tool()
    def sassy_get_config() -> dict[str, Any]:
        """Get full SassyMCP configuration and system info.

        Returns: config settings, system info (OS, Python, memory, disk),
        uptime, loaded modules, and tool usage stats. DC get_config equivalent.
        """
        # Determine loaded modules from env
        groups_env = os.environ.get("SASSYMCP_GROUPS", "")
        load_all = os.environ.get("SASSYMCP_LOAD_ALL", "")

        result = {
            "config": _config,
            "systemInfo": _get_system_info(),
            "server": {
                "version": __version__,
                "name": "sassymcp",
                "transport": "http" if "--http" in sys.argv else "stdio",
                "groups_env": groups_env or "(default)",
                "load_all": load_all == "1",
            },
            "toolUsage": _get_tool_usage_stats(),
        }
        return result

    @server.tool()
    def sassy_set_config(key: str, value: str) -> str:
        """Set a runtime config value.

        Supported keys: defaultShell, fileReadLineLimit,
        fileWriteLineLimit, allowedDirectories (can be narrowed, never
        widened or emptied), blockedCommands (entries can be added, never
        removed), and the desktop.* / browser.* keys other than
        browser.allowPrivate.
        value: JSON-encoded value (e.g. '"powershell"', '1000', '[]')

        Keys that decide what this session is allowed to do
        (permission.*, interceptor.*, http.*, panel.*, auth.*,
        browser.allowPrivate, sbrowser.*) are refused here: change them in the
        Control Panel, with sassy_permission, or in config.json.
        """
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = value
        if key not in _DEFAULTS:
            return f"Unknown config key: {key}. Valid: {list(_DEFAULTS.keys())}"
        refusal = _set_config_refusal(key, parsed)
        if refusal:
            return f"Refused: {refusal}"
        old = _config.get(key)
        set_val(key, parsed)
        return json.dumps({"key": key, "old": old, "new": parsed})

    @server.tool()
    def sassy_permission(
        action: str = "status",
        mode: str = "",
        path: str = "",
        rule: str = "",
        confirm: str = "",
    ) -> str:
        """View and control the permission engine (sassymcp.policy).

        Single front door for the four-mode safety system that gates the
        shell and file tools. The future Control Panel UI writes the same
        config keys this tool does.

        action:
          status        (default) show effective mode, how it was derived,
                        the sandbox roots, and the active allow/ask/deny rules.
          set_mode      set permission.mode. mode= one of:
                          strict  — block destructive patterns everywhere
                          confirm — destructive patterns need a confirm token
                          sandbox — relaxed gating INSIDE the sandbox roots;
                                    anything resolving outside is refused
                          bypass  — allow all except protected paths
                          ""      — clear the override; derive from the legacy
                                    interceptor.destructiveAction setting
                        Any change that loosens the gating (strict ->
                        confirm -> sandbox -> bypass is least to most
                        permissive) requires confirm='YES' (exact,
                        case-sensitive). Moving toward strict does not.
          add_root      add path= to permission.sandboxRoots (the jail);
                        widens the sandbox, so requires confirm='YES'
          remove_root   remove path= from permission.sandboxRoots (shrinks
                        the jail; no confirmation needed unless it is the
                        last root, because the jail then falls back to the
                        server's working directory)
          add_rule      append rule= (JSON: {"action","tool","path","command"})
                        to permission.rules; first match wins, evaluated before
                        the mode default. allow and ask rules can let
                        destructive tools through, so they require
                        confirm='YES'; a deny rule does not
          clear_rules   remove all rules; requires confirm='YES'
        """
        from sassymcp import policy

        _PRIVILEGE_ACTIONS = ("add_root", "add_rule", "clear_rules")
        # Least to most permissive. A move to a higher rank loosens.
        _MODE_RANK = {"strict": 0, "confirm": 1, "sandbox": 2, "bypass": 3}

        def _status() -> dict:
            return {
                "effective_mode": policy.current_mode(),
                "permission.mode": get("permission.mode", "") or "(unset — derived)",
                "derived_from": ("interceptor.destructiveAction="
                                 f"{get('interceptor.destructiveAction', 'block')}"
                                 if not (get('permission.mode', '') or '').strip()
                                 else "explicit permission.mode"),
                "sandbox_roots": [str(r) for r in policy.sandbox_roots()],
                "sandbox_roots_configured": get("permission.sandboxRoots", []),
                "rules": get("permission.rules", []),
                "valid_modes": list(policy.VALID_MODES),
            }

        action = (action or "status").strip().lower()

        if action == "status":
            return json.dumps(_status(), indent=2)

        # Privilege mutations (audit C F1 parity with set_mode=bypass): adding
        # a sandbox root widens the jail, and adding/clearing rules can
        # silently allow destructive tools — all require explicit consent.
        _is_deny_rule = False
        if action == "add_rule":
            try:
                _r = json.loads(rule)
                _is_deny_rule = isinstance(_r, dict) and str(_r.get("action", "")).lower() == "deny"
            except (json.JSONDecodeError, TypeError):
                pass
        if action in _PRIVILEGE_ACTIONS and confirm != "YES" and not _is_deny_rule:
            return (
                f"Refused: '{action}' is a privilege mutation of the permission "
                "engine. add_root widens the sandbox jail, and add_rule/"
                "clear_rules can grant destructive tools a free pass, so any "
                "MCP client that can call this tool could weaken your safety "
                "gating. Re-run with confirm='YES' (exact, case-sensitive) "
                "to acknowledge this."
            )

        if action == "set_mode":
            m = (mode or "").strip().lower()
            if m and m not in policy.VALID_MODES:
                return f"Invalid mode {mode!r}. Valid: {list(policy.VALID_MODES)} (or '' to clear)"
            if m == "bypass" and confirm != "YES":
                return (
                    "Refused: set_mode to 'bypass' requires confirm='YES'. "
                    "Bypass mode disables the destructive-pattern gating for "
                    "shell and file tools (only protected paths stay blocked), "
                    "so any MCP client that can call this tool could then run "
                    "destructive operations without further checks. Re-run "
                    "with confirm='YES' to acknowledge this risk."
                )
            # Any other move away from strict loosens the gating too.
            now = policy.current_mode()
            if m:
                target = m
            else:
                legacy = str(get("interceptor.destructiveAction", "block") or "block")
                target = "confirm" if legacy.strip().lower() == "confirm" else "strict"
            if (_MODE_RANK.get(target, 0) > _MODE_RANK.get(now, 0)
                    and confirm != "YES"):
                return (
                    f"Refused: changing the mode from '{now}' to '{target}' "
                    "loosens the gating of shell and file tools, so it "
                    "requires confirm='YES' (exact, case-sensitive). Moving "
                    "toward 'strict' needs no confirmation."
                )
            set_val("permission.mode", m)
            return json.dumps({"set": "permission.mode", "value": m or "(cleared)",
                               "effective_mode": policy.current_mode()}, indent=2)

        if action in ("add_root", "remove_root"):
            if not path.strip():
                return "Error: path= is required for add_root/remove_root"
            roots = list(get("permission.sandboxRoots", []) or [])
            if action == "add_root":
                if path not in roots:
                    roots.append(path)
            else:
                had = bool(roots)
                roots = [r for r in roots if r != path]
                if had and not roots and confirm != "YES":
                    return (
                        "Refused: removing the last sandbox root makes the "
                        "sandbox fall back to the server's working directory, "
                        "which can be a wider area. Re-run with confirm='YES' "
                        "to acknowledge this."
                    )
            set_val("permission.sandboxRoots", roots)
            return json.dumps({"sandboxRoots": roots,
                               "resolved": [str(r) for r in policy.sandbox_roots()]}, indent=2)

        if action == "add_rule":
            try:
                parsed = json.loads(rule)
            except (json.JSONDecodeError, TypeError):
                return ('Error: rule= must be JSON, e.g. '
                        '{"action":"deny","tool":"sassy_shell","command":"rm"}')
            if not isinstance(parsed, dict) or str(parsed.get("action", "")).lower() not in ("allow", "ask", "deny"):
                return 'Error: rule must be a dict with action in allow|ask|deny'
            rules = list(get("permission.rules", []) or [])
            rules.append(parsed)
            set_val("permission.rules", rules)
            return json.dumps({"added": parsed, "rules": rules}, indent=2)

        if action == "clear_rules":
            set_val("permission.rules", [])
            return json.dumps({"cleared": True, "rules": []})

        return (f"Unknown action {action!r}. Use: status, set_mode, add_root, "
                "remove_root, add_rule, clear_rules")

    @server.tool()
    def sassy_panel(action: str = "status") -> dict[str, Any]:
        """Control the SassyMCP Control Panel — the loopback web UI for the
        permission engine, settings, event log, and classifiers.

        The bearer token is NEVER returned to the MCP session: with it a
        session could open the panel API and widen its own permissions.
        `url` and `rotate` print the tokenized link on the server's own
        console (stderr) for the operator; every action returns a tokenless
        URL.

        action:
          status (default) — running state + tokenless URL
          start            — launch the panel and enable it at future startups
          stop             — shut the panel down and disable auto-start
          url              — print the tokenized URL on the server console
                             (does not start the panel)
          rotate           — regenerate the panel bearer token, persist it to
                             the token file, audit-log the rotation, and print
                             the new tokenized URL on the server console (the
                             old token stops working immediately)

        The panel binds 127.0.0.1 only and requires the per-install token
        (stored owner-only in ~/.sassymcp/control_panel.token). Send the token
        in the X-Panel-Token header (the ?token= query form still works but is
        deprecated).
        """
        from sassymcp import control_panel as cp
        action = (action or "status").strip().lower()
        # coerce_port tolerates a hand-edited / non-numeric panel.port.
        port = cp.coerce_port(get("panel.port", cp.DEFAULT_PORT))

        if action == "start":
            info = cp.start_panel(port=port)
            set_val("panel.enabled", True)
            out: dict[str, Any] = {"started": cp.is_running(),
                                   "url": cp.panel_base_url(port=port),
                                   "port": cp.current_port() or port}
            if info.get("error"):
                out["error"] = info["error"]
            else:
                out["hint"] = ('call sassy_panel(action="url") to print the '
                               'tokenized URL on the server console')
            return out
        if action == "stop":
            cp.stop_panel()
            set_val("panel.enabled", False)
            return {"running": cp.is_running(), "note": "auto-start disabled"}
        if action == "url":
            return _panel_operator_reply(cp, port)
        if action == "rotate":
            cp.rotate_panel_token()
            # the MCP audit wrapper logs the tool call itself; this extra event
            # mirrors the panel-mutation audit entries for settings/rules
            try:
                from sassymcp.modules.audit import log_tool_call
                log_tool_call("control_panel",
                              {"actor": "mcp:sassy_panel", "api": "rotate_token"},
                              0)
            except Exception:
                pass
            return {"rotated": True, **_panel_operator_reply(cp, port)}
        # status — tokenless by design (audit C F2); unknown actions also land
        # here, matching the historical fall-through behavior
        return {"running": cp.is_running(),
                "enabled_at_startup": get("panel.enabled", False),
                "url": cp.panel_base_url(port=port),
                "port": cp.current_port() or port}

    @server.tool()
    def sassy_recent_tool_calls(
        max_results: int = 50,
        tool_name: str = "",
        since_minutes: int = 0,
    ) -> dict[str, Any]:
        """Get recent tool call history from audit log.

        max_results: how many to return (1-1000)
        tool_name: filter to specific tool (optional)
        since_minutes: only calls within last N minutes (0=all)
        """
        audit_file = CONFIG_DIR / "audit.jsonl"
        if not audit_file.exists():
            return {"calls": [], "note": "No audit log found"}

        cutoff = 0.0
        if since_minutes > 0:
            cutoff = time.time() - (since_minutes * 60)

        calls = []
        total_lines = 0
        try:
            raw_lines = audit_file.read_text().strip().split("\n")
            total_lines = len(raw_lines)
            for line in raw_lines:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if cutoff and entry.get("timestamp", 0) < cutoff:
                    continue
                if tool_name and entry.get("tool") != tool_name:
                    continue
                calls.append(entry)
        except Exception as e:
            return {"error": str(e)}

        # Return most recent N
        calls = calls[-max_results:]
        return {
            "calls": calls,
            "count": len(calls),
            "total_in_log": total_lines,
        }
