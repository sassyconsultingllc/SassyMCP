# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""sassymcp install — detect every installed MCP client on the box and
patch its config to register sassymcp.exe.

Public CLI:
    sassymcp install                  # detect all, patch all
    sassymcp install --client claude  # only one client
    sassymcp install --dry-run        # show what would change
    sassymcp install --uninstall      # remove sassymcp from every config
                                      # and the playbook files it deployed
    sassymcp install --uninstall --purge  # also backups and ~/.sassymcp data
    sassymcp install --exe-path PATH  # override the exe path
    sassymcp install --json           # machine-readable output
    sassymcp install --auto-other     # internal: skip claude, used by DXT first-run

Used by:
    - the standalone CLI (project.scripts entry sassymcp-install)
    - the DXT first-run hook (auto-other mode)
    - the VS Code extension (calls the CLI as a subprocess)

All config writes go through sassymcp._atomic.atomic_write_json so concurrent
invocations (e.g., DXT first-run firing while user runs CLI manually) cannot
corrupt the targets.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from sassymcp._atomic import atomic_write_bytes, atomic_write_json


@dataclass
class ClientInfo:
    """Where a client's MCP config lives and how to patch it."""
    name: str                   # human display name e.g. "Claude Desktop"
    short_name: str             # CLI selector e.g. "claude"
    config_path: Path           # absolute resolved path to the config json
    schema: str                 # "mcpServers" | "experimental.modelContextProtocolServers" | "context_servers"
    detected: bool              # True if config_path exists OR the parent dir exists
    notes: str = ""             # extra info (e.g. "uses HTTP transport")


@dataclass
class PatchResult:
    client: str
    config_path: Path
    action: str                 # "added" | "updated" | "noop" | "uninstalled" | "skipped" | "error"
                                # | "manual" (config has comments; exact steps in detail)
    backup_path: Path | None = None
    detail: str = ""


# --- Detection ------------------------------------------------------------

def _appdata() -> Path:
    """Windows %APPDATA% or POSIX ~/.config equivalent."""
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))


def _claude_desktop_config() -> Path:
    if os.name == "nt":
        return _appdata() / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return _appdata() / "Claude" / "claude_desktop_config.json"


def _vscode_user_mcp() -> Path:
    if os.name == "nt":
        return _appdata() / "Code" / "User" / "mcp.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    return _appdata() / "Code" / "User" / "mcp.json"


def _cursor_mcp() -> Path:
    return Path.home() / ".cursor" / "mcp.json"


def _windsurf_mcp() -> Path:
    return Path.home() / ".codeium" / "windsurf" / "mcp_config.json"


def _continue_config() -> Path:
    return Path.home() / ".continue" / "config.json"


def _cline_mcp() -> Path:
    if os.name == "nt":
        return _appdata() / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json"
    return _appdata() / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json"


def _zed_settings() -> Path:
    return _appdata() / "zed" / "settings.json" if os.name != "nt" and sys.platform != "darwin" else Path.home() / ".config" / "zed" / "settings.json"


def _grok_desktop_config() -> Path:
    if os.name == "nt":
        return _appdata() / "GrokDesktop" / "config.json"
    return _appdata() / "GrokDesktop" / "config.json" if sys.platform != "darwin" else Path.home() / ".config" / "GrokDesktop" / "config.json"


# Registry of all known clients. Order = display order in CLI output.
# path_fn is stored as the function name string so monkeypatching the module
# attribute (e.g. in tests) is honoured at detect-time.
_CLIENT_REGISTRY: list[tuple[str, str, str, str, str]] = [
    # (name, short_name, path_fn_name, schema, notes)
    ("Claude Desktop", "claude", "_claude_desktop_config", "mcpServers", ""),
    ("VS Code (Copilot)", "vscode", "_vscode_user_mcp", "servers", ""),
    ("Cursor", "cursor", "_cursor_mcp", "mcpServers", ""),
    ("Windsurf", "windsurf", "_windsurf_mcp", "mcpServers", ""),
    ("Continue", "continue", "_continue_config", "experimental.modelContextProtocolServers", "merges into experimental section"),
    ("Cline (VS Code)", "cline", "_cline_mcp", "mcpServers", "uses VS Code globalStorage"),
    ("Zed", "zed", "_zed_settings", "context_servers", "merges into top-level settings"),
    ("Grok Desktop", "grok", "_grok_desktop_config", "mcpServers", "uses HTTP transport"),
]


def detect_clients() -> list[ClientInfo]:
    """Return ClientInfo for each known MCP client. detected=True iff its
    config file or parent dir exists.
    """
    import sys as _sys
    _mod = _sys.modules[__name__]
    out: list[ClientInfo] = []
    for name, short, path_fn_name, schema, notes in _CLIENT_REGISTRY:
        try:
            path_fn = getattr(_mod, path_fn_name)
            p = path_fn()
        except Exception:
            continue
        detected = p.exists() or p.parent.exists()
        out.append(ClientInfo(
            name=name, short_name=short, config_path=p,
            schema=schema, detected=detected, notes=notes,
        ))
    return out


def find_self_exe() -> Path:
    """Locate sassymcp.exe.

    Frozen (PyInstaller): sys.executable is the exe.
    Non-frozen (wheel/dev): look for sassymcp on PATH; fall back to the
    sassymcp module's parent dir.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable)
    import shutil
    found = shutil.which("sassymcp") or shutil.which("sassymcp.exe")
    if found:
        return Path(found)
    # Dev fallback: assume sibling to the package
    pkg_dir = Path(__file__).resolve().parent.parent
    candidates = [pkg_dir / "sassymcp.exe", pkg_dir / "dist" / "sassymcp.exe"]
    for c in candidates:
        if c.exists():
            return c
    raise RuntimeError("Could not locate sassymcp executable. Pass --exe-path explicitly.")


# --- Patching -------------------------------------------------------------

_BACKUP_SUFFIX_FORMAT = ".sassymcp-backup-%Y%m%d-%H%M%S"


def _server_entry_for(client: ClientInfo, exe_path: Path) -> dict:
    """Build the JSON object that goes into the client's server table."""
    entry = {
        "command": exe_path.as_posix(),
        "args": [],
        "env": {"SASSYMCP_LOAD_ALL": "1"},
    }
    if client.short_name == "grok":
        # Grok Desktop launches the server itself over HTTP. Pin the
        # install-time bind (CLI > env > config > defaults) so the entry
        # matches the port the server will actually listen on.
        from sassymcp._httpbind import resolve_http_bind
        _bind = resolve_http_bind(argv=[])
        entry["args"] = ["--http", "--host", _bind.host, "--port", str(_bind.port)]
    return entry


_BACKUP_MARK = ".sassymcp-backup-"
_BACKUP_KEEP_NEWEST = 3


def _backup_path_for(config_path: Path) -> Path:
    return config_path.with_suffix(config_path.suffix + time.strftime(_BACKUP_SUFFIX_FORMAT))


def _backup_sort_key(backup: Path) -> tuple[str, int]:
    """Order backups by their timestamp, then by the same-second counter."""
    parts = backup.name.rsplit(_BACKUP_MARK, 1)[-1].split("-")
    seq = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    return ("-".join(parts[:2]), seq)


def _backups_of(config_path: Path) -> list[Path]:
    """Every backup of config_path, oldest first."""
    return sorted(config_path.parent.glob(config_path.name + _BACKUP_MARK + "*"),
                  key=_backup_sort_key)


def _ensure_backup(config_path: Path, *, dry_run: bool) -> Path | None:
    """Take a timestamped backup of config_path before it is overwritten.

    Called before EVERY overwrite, and never reuses a name, so a later run
    cannot replace an earlier backup (which is how the user's original
    config used to be lost on the second install). Retention: the oldest
    backup (the pre-sassymcp original) plus the newest three.
    """
    if not config_path.exists():
        return None
    base = _backup_path_for(config_path)
    backup = base
    same_second = [b for b in _backups_of(config_path)
                   if b.name == base.name or b.name.startswith(base.name + "-")]
    if same_second:
        # Count up from the highest suffix in use, never fill a gap left by
        # pruning: a reused low number would sort as older than it is.
        n = max(max(_backup_sort_key(b)[1], 1) for b in same_second) + 1
        backup = base.with_name(f"{base.name}-{n}")
    if dry_run:
        return backup
    backup.write_bytes(config_path.read_bytes())
    backups = _backups_of(config_path)
    if len(backups) > _BACKUP_KEEP_NEWEST + 1:
        for stale in backups[1:-_BACKUP_KEEP_NEWEST]:
            try:
                stale.unlink()
            except OSError:
                pass
    return backup


def _strip_jsonc(text: str) -> str:
    """Blank out // and /* */ comments and trailing commas, outside strings.

    Every removed character becomes a space (newlines are kept), so the
    result has the same length and offsets as the input: a position found
    in the stripped text is the same position in the user's file.
    """
    out = list(text)
    i, n = 0, len(text)
    in_str = False
    pending_comma = -1  # a comma not yet followed by a value
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            pending_comma = -1
        elif ch == "/" and text[i + 1:i + 2] == "/":
            while i < n and text[i] not in "\r\n":
                out[i] = " "
                i += 1
            continue
        elif ch == "/" and text[i + 1:i + 2] == "*":
            end = text.find("*/", i + 2)
            end = n if end == -1 else end + 2
            for j in range(i, end):
                if text[j] not in "\r\n":
                    out[j] = " "
            i = end
            continue
        elif ch == ",":
            pending_comma = i
        elif ch in "}]":
            if pending_comma != -1:
                out[pending_comma] = " "
            pending_comma = -1
        elif not ch.isspace():
            pending_comma = -1
        i += 1
    return "".join(out)


def _read_config(config_path: Path) -> tuple[dict, str, bool]:
    """Return (parsed config, raw text, is_jsonc).

    is_jsonc is True when the file only parses after comments / trailing
    commas are removed (Zed settings.json, VS Code mcp.json). Such a file
    must never be re-serialized: that would delete the user's comments.
    Raises json.JSONDecodeError for a file that is corrupt either way.
    """
    if not config_path.exists():
        return {}, "", False
    # Bytes, not read_text: universal newlines would turn CRLF into LF and
    # the JSONC text edit would then rewrite every line ending in the file.
    text = config_path.read_bytes().decode("utf-8")
    is_jsonc = False
    try:
        cfg = json.loads(text or "{}")
    except json.JSONDecodeError:
        stripped = _strip_jsonc(text)
        if stripped == text:
            raise
        cfg = json.loads(stripped if stripped.strip() else "{}")
        is_jsonc = True
    if not isinstance(cfg, dict):
        raise json.JSONDecodeError("top-level value is not an object", text, 0)
    return cfg, text, is_jsonc


def _load_existing_config(config_path: Path) -> dict:
    # A JSONDecodeError propagates deliberately: refuse to clobber a corrupt
    # config, surface it to the caller. (This was an explicit
    # `except json.JSONDecodeError: raise`, which is what bare propagation
    # already does — the intent now lives in this comment instead.)
    return _read_config(config_path)[0]


def _find_object_open(stripped: str, key: str | None) -> int | None:
    """Offset of the `{` opening top-level member `key` in comment-free JSON
    text, or of the top-level object itself when key is None."""
    depth = 0
    prev = ""
    i, n = 0, len(stripped)
    while i < n:
        ch = stripped[i]
        if ch == '"':
            j = i + 1
            while j < n and stripped[j] != '"':
                j += 2 if stripped[j] == "\\" else 1
            if depth == 1 and prev in "{," and key is not None:
                k = j + 1
                while k < n and stripped[k].isspace():
                    k += 1
                if stripped[k:k + 1] == ":":
                    k += 1
                    while k < n and stripped[k].isspace():
                        k += 1
                    try:
                        name = json.loads(stripped[i:j + 1])
                    except json.JSONDecodeError:
                        return None
                    if name == key:
                        return k if stripped[k:k + 1] == "{" else None
            prev = '"'
            i = j + 1
            continue
        if ch in "{[":
            if depth == 0 and ch == "{" and key is None:
                return i
            depth += 1
        elif ch in "}]":
            depth -= 1
        if not ch.isspace():
            prev = ch
        i += 1
    return None


_JSONC_CONTAINERS = {"mcpServers": "mcpServers", "servers": "servers",
                     "context_servers": "context_servers"}


def _jsonc_insert_entry(text: str, client: ClientInfo, expected: dict) -> str | None:
    """Add the sassymcp entry to a JSONC config by a minimal text insertion.

    Nothing the user wrote is moved or removed. Returns None when the
    edit cannot be made safely (unsupported schema, or the result does
    not parse to exactly `expected`), so the caller can fall back to
    manual instructions instead of guessing.
    """
    container = _JSONC_CONTAINERS.get(client.schema)
    if container is None:
        return None
    stripped = _strip_jsonc(text)
    nl = "\r\n" if "\r\n" in text else "\n"
    value = expected[container]["sassymcp"]
    at = _find_object_open(stripped, container)
    if at is not None:
        pad = "    "
        member = '"sassymcp": ' + json.dumps(value, indent=2)
    else:
        at = _find_object_open(stripped, None)
        if at is None:
            return None
        pad = "  "
        member = json.dumps(container) + ": " + json.dumps({"sassymcp": value}, indent=2)
    member = member.replace("\n", nl + pad)
    is_empty = stripped[at + 1:].lstrip()[:1] == "}"
    new_text = text[:at + 1] + nl + pad + member + ("" if is_empty else ",") + text[at + 1:]
    try:
        if json.loads(_strip_jsonc(new_text)) != expected:
            return None
    except json.JSONDecodeError:
        return None
    return new_text


def _manual_instructions(client: ClientInfo, cfg: dict, *, remove: bool = False) -> str:
    """Exact steps for a config we will not rewrite because it has comments."""
    where = client.schema
    if remove:
        return (f"config has comments (JSONC) and is left untouched: delete the "
                f"\"sassymcp\" entry under \"{where}\" in {client.config_path} by hand")
    if client.schema == "experimental.modelContextProtocolServers":
        servers = cfg["experimental"]["modelContextProtocolServers"]
        value = next(s for s in servers
                     if "sassymcp" in str(s.get("transport", {}).get("command", "")).lower())
        return (f"config has comments (JSONC) and is left untouched: in {client.config_path} "
                f"add this item to the \"modelContextProtocolServers\" list under "
                f"\"experimental\": {json.dumps(value)}")
    value = cfg[where]["sassymcp"]
    return (f"config has comments (JSONC) and is left untouched: in {client.config_path} "
            f"set \"sassymcp\" under \"{where}\" to: {json.dumps(value)}")


def patch_client(client: ClientInfo, exe_path: Path, *, dry_run: bool = False) -> PatchResult:
    """Add or update sassymcp in the client's config. Idempotent."""
    if not client.detected:
        return PatchResult(client=client.name, config_path=client.config_path,
                           action="skipped", detail="client not detected")

    try:
        cfg, text, is_jsonc = _read_config(client.config_path)
    except json.JSONDecodeError as e:
        return PatchResult(client=client.name, config_path=client.config_path,
                           action="error", detail=f"existing config is corrupt JSON: {e}")

    entry = _server_entry_for(client, exe_path)
    action = _apply_server_entry(cfg, client, entry)

    if action == "noop":
        return PatchResult(client=client.name, config_path=client.config_path, action="noop")

    new_text = None
    if is_jsonc:
        # Re-serializing would delete the user's comments. Insert the entry
        # as text, or hand over exact instructions and change nothing.
        if action == "added":
            new_text = _jsonc_insert_entry(text, client, cfg)
        if new_text is None:
            return PatchResult(client=client.name, config_path=client.config_path,
                               action="manual", detail=_manual_instructions(client, cfg))

    backup = _ensure_backup(client.config_path, dry_run=dry_run)
    if not dry_run:
        if new_text is not None:
            atomic_write_bytes(client.config_path, new_text.encode("utf-8"))
        else:
            atomic_write_json(client.config_path, cfg)

    return PatchResult(client=client.name, config_path=client.config_path,
                       action=action, backup_path=backup)


def unpatch_client(client: ClientInfo, *, dry_run: bool = False) -> PatchResult:
    """Remove sassymcp from the client's config, leaving other servers alone."""
    if not client.config_path.exists():
        return PatchResult(client=client.name, config_path=client.config_path,
                           action="skipped", detail="config file does not exist")

    try:
        cfg, _text, is_jsonc = _read_config(client.config_path)
    except json.JSONDecodeError as e:
        return PatchResult(client=client.name, config_path=client.config_path,
                           action="error", detail=f"existing config is corrupt JSON: {e}")

    removed = _remove_server_entry(cfg, client)
    if not removed:
        return PatchResult(client=client.name, config_path=client.config_path, action="noop")
    if is_jsonc:
        return PatchResult(client=client.name, config_path=client.config_path,
                           action="manual",
                           detail=_manual_instructions(client, cfg, remove=True))

    backup = _ensure_backup(client.config_path, dry_run=dry_run)
    if not dry_run:
        atomic_write_json(client.config_path, cfg)

    return PatchResult(client=client.name, config_path=client.config_path,
                       action="uninstalled", backup_path=backup)


def _apply_server_entry(cfg: dict, client: ClientInfo, entry: dict) -> str:
    """In-place mutate cfg to add/update sassymcp's entry. Return action."""
    if client.schema == "mcpServers":
        servers = cfg.setdefault("mcpServers", {})
        if servers.get("sassymcp") == entry:
            return "noop"
        action = "updated" if "sassymcp" in servers else "added"
        servers["sassymcp"] = entry
        return action

    if client.schema == "servers":  # VS Code mcp.json
        servers = cfg.setdefault("servers", {})
        if servers.get("sassymcp") == entry:
            return "noop"
        action = "updated" if "sassymcp" in servers else "added"
        servers["sassymcp"] = entry
        return action

    if client.schema == "experimental.modelContextProtocolServers":
        experimental = cfg.setdefault("experimental", {})
        servers = experimental.setdefault("modelContextProtocolServers", [])
        new_entry = {"transport": {"type": "stdio", "command": entry["command"], "args": entry["args"]}}
        for i, s in enumerate(servers):
            if (isinstance(s, dict) and isinstance(s.get("transport"), dict)
                    and "sassymcp" in str(s["transport"].get("command", "")).lower()):
                if s == new_entry:
                    return "noop"
                servers[i] = new_entry
                return "updated"
        servers.append(new_entry)
        return "added"

    if client.schema == "context_servers":  # Zed
        servers = cfg.setdefault("context_servers", {})
        zed_entry = {"command": {"path": entry["command"], "args": entry["args"], "env": entry["env"]}}
        if servers.get("sassymcp") == zed_entry:
            return "noop"
        action = "updated" if "sassymcp" in servers else "added"
        servers["sassymcp"] = zed_entry
        return action

    raise ValueError(f"Unknown schema: {client.schema!r}")


def _remove_server_entry(cfg: dict, client: ClientInfo) -> bool:
    """In-place mutate cfg to remove sassymcp. Return True if anything was removed."""
    if client.schema in ("mcpServers", "servers"):
        servers = cfg.get("mcpServers" if client.schema == "mcpServers" else "servers", {})
        return servers.pop("sassymcp", None) is not None

    if client.schema == "experimental.modelContextProtocolServers":
        experimental = cfg.get("experimental", {})
        servers = experimental.get("modelContextProtocolServers", [])
        before = len(servers)
        experimental["modelContextProtocolServers"] = [
            s for s in servers
            if not (isinstance(s, dict) and isinstance(s.get("transport"), dict)
                    and "sassymcp" in str(s["transport"].get("command", "")).lower())
        ]
        return len(experimental["modelContextProtocolServers"]) < before

    if client.schema == "context_servers":
        servers = cfg.get("context_servers", {})
        return servers.pop("sassymcp", None) is not None

    return False


# --- Cross-client skill deployment ----------------------------------------
#
# Anthropic Skills, Cursor's `.cursor/rules`, Windsurf's global_rules, Continue's
# system message, and Zed's settings.json `system_prompt` all serve the same
# role: persistent instructions the model reads every turn. We ship one
# canonical playbook (sassymcp/skills/sassymcp-tools.md) and write a
# client-specific rendering of it to each detected client. That way the
# user's Claude Desktop, Cursor, AND Windsurf all benefit from the same
# tool-use guidance — without per-client manual setup.

_SKILL_SOURCE = Path(__file__).resolve().parent / "skills" / "sassymcp-tools.md"


def _skill_target_for(client: ClientInfo) -> Path | None:
    """Return where this client's rules / skill / system-message file lives,
    or None if the client doesn't support file-based persistent guidance."""
    home = Path.home()
    if client.short_name == "claude":
        # Claude Desktop reads ~/.claude/skills/<name>/SKILL.md
        return home / ".claude" / "skills" / "sassymcp-tools" / "SKILL.md"
    if client.short_name == "vscode":
        # VS Code MCP doesn't have a stable rules file format. Skip.
        return None
    if client.short_name == "cursor":
        return home / ".cursor" / "rules" / "sassymcp.md"
    if client.short_name == "windsurf":
        # Global rules apply to every Windsurf session
        return home / ".codeium" / "windsurf" / "memories" / "sassymcp_global_rules.md"
    if client.short_name == "continue":
        # Continue reads systemMessage from config.json — we patch it inline
        # in patch_client; no separate file needed here.
        return None
    if client.short_name == "cline":
        return home / ".clinerules"  # workspace-local, but global fallback works
    if client.short_name == "zed":
        # Zed reads system_prompt from settings.json — patched inline; no file
        return None
    if client.short_name == "grok":
        # Grok Desktop has no rules-file concept yet
        return None
    return None


def _strip_leading_html_comment(text: str) -> str:
    """Drop a leading <!-- ... --> block (the repo's CodeMark/CMI header).

    The header is for the source tree; deployed renderings must start at the
    YAML frontmatter or the H1 — Claude Skills reject frontmatter that isn't
    the first thing in the file, and rules files shouldn't lead with an
    unrelated comment.
    """
    stripped = text.lstrip()
    if stripped.startswith("<!--"):
        end = stripped.find("-->")
        if end != -1:
            return stripped[end + 3:].lstrip("\n")
    return text


def _render_skill_for(client: ClientInfo, source_text: str) -> str:
    """Render the canonical playbook for a specific client. Most clients want
    plain markdown; Claude Skills want a YAML frontmatter block. The source
    file already has frontmatter, so for non-Skill targets we strip it.
    """
    source_text = _strip_leading_html_comment(source_text)
    if client.short_name == "claude":
        # Claude Skills format expects the YAML frontmatter as-is.
        return source_text
    # Strip frontmatter for non-Skills clients (rules files don't use it)
    lines = source_text.splitlines()
    if lines and lines[0].strip() == "---":
        # Find the closing frontmatter marker
        try:
            close_idx = lines.index("---", 1)
            return "\n".join(lines[close_idx + 1:]).lstrip("\n")
        except ValueError:
            pass
    return source_text


def deploy_skill(client: ClientInfo, *, dry_run: bool = False) -> dict:
    """Write the canonical playbook to this client's rules/skill location.

    Returns a small dict describing what happened. Idempotent: if the target
    file is already in sync with the source, returns action='noop'.
    """
    if not _SKILL_SOURCE.exists():
        return {"client": client.name, "skill_target": None, "action": "skipped",
                "detail": f"canonical skill source missing: {_SKILL_SOURCE}"}

    target = _skill_target_for(client)
    if target is None:
        return {"client": client.name, "skill_target": None, "action": "skipped",
                "detail": "client does not support file-based rules"}

    source_text = _SKILL_SOURCE.read_text(encoding="utf-8")
    rendered = _render_skill_for(client, source_text)

    if target.exists():
        try:
            if target.read_text(encoding="utf-8") == rendered:
                return {"client": client.name, "skill_target": str(target),
                        "action": "noop", "detail": "already up to date"}
        except OSError:
            pass

    if dry_run:
        return {"client": client.name, "skill_target": str(target),
                "action": "would-write", "detail": f"{len(rendered)} chars"}

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # The target may be the user's own file (~/.clinerules is a shared,
        # user-authored path): never overwrite without a backup.
        backup = _ensure_backup(target, dry_run=False)
        target.write_text(rendered, encoding="utf-8")
    except OSError as e:
        return {"client": client.name, "skill_target": str(target),
                "action": "error", "detail": str(e)}

    result = {"client": client.name, "skill_target": str(target),
              "action": "deployed", "detail": f"{len(rendered)} chars"}
    if backup is not None:
        result["backup"] = str(backup)
    return result


_SKILL_MARK = "# SassyMCP Tool Playbook"


def _is_our_skill(path: Path) -> bool:
    try:
        return _SKILL_MARK in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def remove_skill(client: ClientInfo, *, dry_run: bool = False) -> dict:
    """Undo deploy_skill for this client.

    Only a file that still holds our playbook is removed. If deploy_skill
    replaced a file the user wrote (kept as the oldest backup), that file
    is put back. The playbook's own backups go with it.
    """
    target = _skill_target_for(client)
    if target is None:
        return {"client": client.name, "skill_target": None, "action": "skipped",
                "detail": "client does not support file-based rules"}
    if not target.exists():
        return {"client": client.name, "skill_target": str(target), "action": "noop",
                "detail": "not deployed"}
    if not _is_our_skill(target):
        return {"client": client.name, "skill_target": str(target), "action": "skipped",
                "detail": "file was not written by sassymcp; left in place"}

    backups = _backups_of(target)
    original = next((b for b in backups if not _is_our_skill(b)), None)
    action = "restored" if original is not None else "removed"
    if dry_run:
        return {"client": client.name, "skill_target": str(target),
                "action": f"would-{action[:-1] if action == 'restored' else 'remove'}",
                "detail": ""}
    try:
        if original is not None:
            os.replace(original, target)
        else:
            target.unlink()
        for b in backups:
            if b != original:
                b.unlink(missing_ok=True)
        if target.name == "SKILL.md" and not target.exists():
            try:
                target.parent.rmdir()  # only succeeds when empty
            except OSError:
                pass
    except OSError as e:
        return {"client": client.name, "skill_target": str(target),
                "action": "error", "detail": str(e)}
    return {"client": client.name, "skill_target": str(target), "action": action,
            "detail": "your original file was put back" if original is not None else ""}


def purge_data(clients: list[ClientInfo], *, dry_run: bool = False) -> dict:
    """--uninstall --purge: delete config backups and the sassymcp data dir.

    Never runs without --purge: the data dir holds the license, tokens,
    persona and audit log.
    """
    import shutil

    from sassymcp._paths import HOME

    removed: list[str] = []
    for c in clients:
        for b in _backups_of(c.config_path):
            removed.append(str(b))
            if not dry_run:
                try:
                    b.unlink()
                except OSError:
                    pass
    data_dir = HOME
    try:
        resolved = data_dir.resolve()
        user_home = Path.home().resolve()
    except OSError:
        resolved, user_home = data_dir, Path.home()
    # A misconfigured SASSYMCP_HOME must not turn --purge into `rm -rf ~`.
    unsafe = (resolved == user_home or resolved in user_home.parents
              or resolved == Path(resolved.anchor))
    out = {"backups_removed": removed, "data_dir": str(data_dir), "data_dir_action": "noop"}
    if unsafe:
        out["data_dir_action"] = "refused"
        out["detail"] = "data dir is a home or root directory; not deleting it"
    elif data_dir.is_dir():
        out["data_dir_action"] = "would-remove" if dry_run else "removed"
        if not dry_run:
            shutil.rmtree(data_dir, ignore_errors=True)
    return out


# --- CLI ------------------------------------------------------------------

def _print_table(results: list[PatchResult]) -> None:
    if not results:
        print("No clients detected.")
        return
    name_w = max(len(r.client) for r in results)
    path_w = min(60, max(len(str(r.config_path)) for r in results))
    print(f"{'Client'.ljust(name_w)} | {'Config'.ljust(path_w)} | Result")
    print("-" * (name_w + path_w + 14))
    for r in results:
        path_str = str(r.config_path)
        if len(path_str) > path_w:
            path_str = "..." + path_str[-(path_w - 3):]
        detail = f" — {r.detail}" if r.detail else ""
        print(f"{r.client.ljust(name_w)} | {path_str.ljust(path_w)} | {r.action}{detail}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sassymcp install",
                                description="Patch every installed MCP client to register sassymcp.")
    p.add_argument("--client", help="only patch this client (short_name), "
                   "or 'auto'/'all' to patch every detected client")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    p.add_argument("--uninstall", action="store_true",
                   help="remove sassymcp from every config, and the playbook files it deployed")
    p.add_argument("--purge", action="store_true",
                   help="with --uninstall: also delete config backups and the "
                        "sassymcp data directory (license, tokens, persona, audit log)")
    p.add_argument("--exe-path", help="override the exe path (default: locate self)")
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    p.add_argument("--auto-other", action="store_true",
                   help="internal: skip Claude Desktop (used by DXT first-run hook)")
    p.add_argument("--no-skills", action="store_true",
                   help="skip deploying the cross-client tool playbook (Claude Skill, Cursor rules, etc.)")

    args = p.parse_args(argv)

    if args.purge and not args.uninstall:
        print("Error: --purge only applies together with --uninstall.", file=sys.stderr)
        return 2

    # Removing an entry needs no executable: requiring one made --uninstall
    # exit 2 on any machine where sassymcp was no longer on PATH, which is
    # exactly when people uninstall.
    exe_path = None
    if not args.uninstall:
        try:
            exe_path = Path(args.exe_path) if args.exe_path else find_self_exe()
        except RuntimeError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 2

    clients = detect_clients()
    # `auto` / `all` are sentinels meaning "every known client" — identical
    # to omitting --client. The TTY wizard and the documented
    # `install --client auto` both pass `auto`; the old code treated it as a
    # short_name filter, matched nothing, and exited 2 with
    # "Unknown client: 'auto'". patch_client() already skips undetected
    # clients, so fanning out over all of them is safe.
    if args.client and args.client.lower() not in ("auto", "all"):
        clients = [c for c in clients if c.short_name == args.client]
        if not clients:
            valid = ", ".join(short for _, short, *_ in _CLIENT_REGISTRY)
            print(f"Unknown client: {args.client!r}. "
                  f"Valid clients: {valid} (or 'auto'/'all' for every client).",
                  file=sys.stderr)
            return 2
    if args.auto_other:
        clients = [c for c in clients if c.short_name != "claude"]

    results: list[PatchResult] = []
    # (An `op = unpatch_client if args.uninstall else patch_client` alias stood
    # here but was never called — the loop below branches and calls each
    # directly, which it has to: the two take different arguments.)
    for c in clients:
        if args.uninstall:
            results.append(unpatch_client(c, dry_run=args.dry_run))
        else:
            results.append(patch_client(c, exe_path, dry_run=args.dry_run))

    # Deploy the canonical tool playbook to each client's rules location,
    # or take it away again on --uninstall. Skipped on --no-skills.
    skill_results: list[dict] = []
    if not args.no_skills:
        for c in clients:
            if args.uninstall:
                skill_results.append(remove_skill(c, dry_run=args.dry_run))
            elif c.detected:
                skill_results.append(deploy_skill(c, dry_run=args.dry_run))

    purge_result = purge_data(clients, dry_run=args.dry_run) if args.purge else None

    if args.json:
        out = {
            "config_patches": [{
                "client": r.client, "config_path": str(r.config_path),
                "action": r.action, "backup": str(r.backup_path) if r.backup_path else None,
                "detail": r.detail,
            } for r in results],
            "skill_deployments": skill_results,
        }
        if purge_result is not None:
            out["purge"] = purge_result
        print(json.dumps(out, indent=2))
    else:
        _print_table(results)
        if skill_results:
            print()
            print("Tool-playbook removals:" if args.uninstall else
                  "Tool-playbook deployments (cross-client tool-use guidance):")
            for sr in skill_results:
                target = sr.get("skill_target") or "(none — client does not support file-based rules)"
                print(f"  {sr['client']:20} | {sr['action']:12} | {target}")
        if purge_result is not None:
            print()
            print(f"Purge: {len(purge_result['backups_removed'])} backup(s), data dir "
                  f"{purge_result['data_dir']}: {purge_result['data_dir_action']}")

    return 0 if all(r.action not in ("error", "manual") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
