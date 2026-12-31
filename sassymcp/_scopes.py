# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""What each token scope allows, and which scope each tool needs.

Three scopes, checked in the tool wrapper (server.audit_tool) for every
call that arrives with a bearer token or an OAuth access token:

  read   any tool whose readOnlyHint annotation is True. Every valid
         token may call these, whatever its scopes.
  write  any tool whose readOnlyHint is False: file writes, desktop and
         browser input, GitHub changes, device changes.
  admin  the tools in ADMIN_TOOLS below: they run arbitrary commands or
         change the server's own safety settings.

A caller with no token (stdio transport, or HTTP with auth switched off)
is the local user and is not restricted. So are the SASSYMCP_AUTH_TOKEN
env token and a tokens.json entry that has no "scopes" field.

`auth.enforceScopes` (config.json, default true) switches the check off.
"""
from __future__ import annotations

from collections.abc import Callable

from sassymcp.tool_annotations import TOOL_ANNOTATIONS

ALL_SCOPES = ("read", "write", "admin")

SCOPE_MEANING = {
    "read": "look at files, the screen, processes, logs and settings",
    "write": ("change files, type and click on the desktop and in the "
              "browser, change GitHub and connected devices"),
    "admin": ("run any command on this computer (shell, sessions, launching "
              "programs) and change SassyMCP's own safety settings and tokens"),
}


def _action(arguments: dict, default: str) -> str:
    return str(arguments.get("action") or default).strip().lower()


def _permission(arguments: dict) -> str | None:
    return None if _action(arguments, "status") == "status" else "admin"


def _panel(arguments: dict) -> str | None:
    action = _action(arguments, "status")
    if action in ("start", "stop", "rotate"):
        return "admin"
    return "write" if action == "url" else None


def _setup_tools(arguments: dict) -> str | None:
    return None if _action(arguments, "check") == "check" else "admin"


def _offline_handoff(arguments: dict) -> str | None:
    return "admin" if arguments.get("start_node") else "write"


# The one table of tools that need `admin`. A value of "admin" means every
# call; a function decides from the call's arguments and returns the scope
# that call needs ("admin", "write" or None for no scope).
# tests/test_scope_enforcement.py checks every name here is a real tool
# and every registered tool is classified.
ADMIN_TOOLS: dict[str, str | Callable[[dict], str | None]] = {
    # run arbitrary commands or programs
    "sassy_shell": "admin",
    "sassy_shell_confirm": "admin",
    "sassy_session_start": "admin",
    "sassy_session_send": "admin",
    "sassy_session_read": "admin",
    "sassy_session_list": "admin",
    "sassy_session_stop": "admin",
    "sassy_session_stop_all": "admin",
    "sassy_linux_exec": "admin",
    "sassy_adb_shell": "admin",
    "sassy_launch_exe": "admin",
    "sassy_launch_app": "admin",
    "sassy_offline_handoff": _offline_handoff,  # start_node starts a session
    "sassy_setup_tools": _setup_tools,  # install runs the package manager
    "sassy_update_apply": "admin",
    # stop processes, the server included
    "sassy_kill_process": "admin",
    "sassy_kill_all_sassymcp": "admin",
    # change the server's own safety settings, tokens or audit trail
    "sassy_set_config": "admin",
    "sassy_permission": _permission,
    "sassy_panel": _panel,
    "sassy_setup_generate_token": "admin",
    "sassy_tool_group_toggle": "admin",
    "sassy_audit_clear": "admin",
    "sassy_crosslink_start": "admin",  # opens a listener, on the LAN with a token
    # change what later commands and programs do
    "sassy_reg_write": "admin",
    "sassy_env_set": "admin",
}


def enforced() -> bool:
    """False only when config.json says "auth.enforceScopes": false."""
    try:
        from sassymcp.modules import runtime_config
        return runtime_config.get("auth.enforceScopes", True) is not False
    except Exception:
        return True


def required_scope(tool_name: str, arguments: dict | None = None) -> str | None:
    """The scope a call to `tool_name` needs, or None when any token will do.

    A tool with no annotation is treated as a writing tool.
    """
    rule = ADMIN_TOOLS.get(tool_name)
    if rule is not None:
        return rule if isinstance(rule, str) else rule(arguments or {})
    annotation = TOOL_ANNOTATIONS.get(tool_name)
    if annotation is None or not annotation.get("readOnlyHint", False):
        return "write"
    return None


def mint_command(client_id: str = "default") -> str:
    """The command that gives `client_id` a token with every scope."""
    return (f"sassymcp generate-token --client-id {client_id} "
            "--scopes read,write,admin")


def refusal(tool_name: str, needed: str, scopes, client_id: str) -> dict:
    """The error a caller gets when its token lacks `needed`."""
    have = ", ".join(sorted(scopes)) or "none"
    return {
        "error": (
            f"Refused: {tool_name} needs the '{needed}' scope and this "
            f"token (client_id {client_id!r}) has: {have}. To allow it: on "
            f"the server computer run `{mint_command(client_id)}` and give "
            "the client the new token (this replaces that client's old "
            "token). For a client that signed in through OAuth, sign "
            "it in again and tick 'Give full access' on the approval page. "
            "To switch scope checks off, set \"auth.enforceScopes\": false in config.json."
        ),
        "tool": tool_name,
        "missing_scope": needed,
        "token_scopes": sorted(scopes),
        "retryable": False,
    }


def describe(scopes) -> list[str]:
    """One plain line per scope, for the OAuth consent page."""
    lines = []
    for s in scopes:
        meaning = SCOPE_MEANING.get(s)
        lines.append(f"{s}: {meaning}" if meaning else f"{s}: (not used by SassyMCP)")
    return lines
