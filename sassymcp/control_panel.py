# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""SassyMCP Control Panel — a localhost web UI for the permission engine,
runtime config, and the live event log.

It runs as its own threaded HTTP server (stdlib http.server) in a daemon
thread, independent of the MCP transport, so the panel is reachable whether
the server runs over stdio (Claude Desktop) or HTTP. It binds 127.0.0.1
only and requires a per-install token stored owner-only in HOME, so other
local users/processes can't drive it.

Three panes:
  - Event log   — tails audit.jsonl (tool calls, intercepts, policy events)
  - Settings    — permission mode, sandbox roots, tier, key config
  - Classifiers — destructive-pattern tiers + allow/ask/deny rules
  - Profiles    — per-session tool gating (which tools the session sees/calls)

API (all under /api, token-gated):
  GET  /api/status
  GET  /api/events?limit=N
  GET  /api/settings      POST /api/settings   {mode, sandboxRoots, destructiveAction}
                                               (mode:"bypass" also needs confirm:"YES")
  GET  /api/rules         POST /api/rules       {rules: [...]}
  GET  /api/profile       POST /api/profile     {profile, [groups], [confirm]}
                                               (per-session tool gating;
                                                widening needs confirm:"YES")

The request routing is a pure function — handle_api(method, path, query,
body) -> (status, obj) — so it is unit-testable without binding a socket.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger("sassymcp.control_panel")

DEFAULT_PORT = 8765
_server: ThreadingHTTPServer | None = None
_thread: threading.Thread | None = None
_token: str | None = None


# ── Token ─────────────────────────────────────────────────────────────

def _token_file() -> Path:
    from sassymcp._paths import HOME
    return HOME / "control_panel.token"


def _lockdown_token_acl(path: Path) -> None:
    """Best-effort Windows ACL lockdown for the panel token file.

    Mirrors auth._lockdown_windows_acl: strip inherited ACEs and grant
    only the current user full control. No-op on POSIX, where the file
    is created with mode 0o600. Failures only log a warning — the bearer
    auth itself is still in force; this is defense-in-depth.
    """
    if os.name != "nt":
        return
    try:
        import subprocess
        username = os.environ.get("USERNAME") or os.environ.get("USER") or ""
        if not username:
            logger.warning("USERNAME env var empty; cannot lock down panel token file")
            return
        # /inheritance:r removes inherited ACEs; /grant:r replaces any
        # existing grant to the current user with explicit Full control.
        result = subprocess.run(
            ["icacls.exe", str(path),
             "/inheritance:r",
             "/grant:r", f"{username}:F"],
            capture_output=True, text=True, timeout=5,
            # check=False: failure is reported from `result`, not raised.
            check=False,
        )
        if result.returncode != 0:
            logger.warning(
                f"icacls lockdown on panel token file failed: "
                f"{result.stderr.strip()[:200]}"
            )
    except Exception as e:
        logger.warning(f"icacls lockdown of panel token file skipped: {e}")


def panel_token() -> str:
    """Load or create the per-install panel token (owner-only file)."""
    global _token
    if _token:
        return _token
    if os.environ.get("SASSYMCP_PANEL_TOKEN"):
        _token = os.environ["SASSYMCP_PANEL_TOKEN"]
        return _token
    tf = _token_file()
    try:
        if tf.exists():
            _token = tf.read_text().strip()
            if _token:
                return _token
    except Exception:
        pass
    _token = secrets.token_urlsafe(32)
    _persist_token_file(_token)
    return _token


_persist_stderr_warned = False


def _persist_token_file(token: str) -> bool:
    """Write the panel token to the token file, owner-only. Returns True on
    success. On failure the caller keeps an ephemeral in-memory token so the
    panel still works this session (audit C F5) — the failure is logged AND
    surfaced on stderr once so operators notice the token won't survive a
    restart."""
    global _persist_stderr_warned
    tf = _token_file()
    try:
        tf.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(tf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, token.encode())
        finally:
            os.close(fd)
        try:
            tf.chmod(0o600)
        except OSError:
            pass
        _lockdown_token_acl(tf)  # Windows: strip inherited ACEs, best-effort
        return True
    except Exception as e:
        logger.warning(f"Could not persist panel token: {e}")
        if not _persist_stderr_warned:
            _persist_stderr_warned = True
            print("SassyMCP Control Panel: WARNING — could not write the panel "
                  f"token file ({tf}): {e}. The panel will use an ephemeral "
                  "token this session; a NEW token will be generated on every "
                  "restart.",
                  file=sys.stderr)
        return False


def rotate_panel_token() -> str:
    """Generate a fresh panel bearer token, persist it, invalidate the old one.

    The request handler compares against the in-memory token on every
    request, so the old token stops working immediately — no restart needed.
    Returns the new token. Note: if SASSYMCP_PANEL_TOKEN is set, the env value
    wins again on the next process start, so rotation is only effective for
    the current session in that case.
    """
    global _token
    _token = secrets.token_urlsafe(32)
    _persist_token_file(_token)
    logger.info("Control Panel token rotated")
    return _token


def _token_ok(provided: str | None) -> bool:
    if not provided:
        return False
    # Compare bytes: compare_digest raises TypeError on a non-ASCII str, and
    # http.server hands header values over as latin-1 text, so any client
    # could turn the auth check into a traceback. surrogatepass keeps every
    # possible str encodable.
    return hmac.compare_digest(
        provided.encode("utf-8", "surrogatepass"),
        panel_token().encode("utf-8", "surrogatepass"),
    )


# ── Data access ───────────────────────────────────────────────────────

_TAIL_BYTES = 262144  # ~256 KB — enough for a few thousand recent events


def _audit_events(limit: int = 100) -> list[dict]:
    """Return the most recent audit.jsonl entries, newest first.

    Reads only the last ~256 KB of the file rather than the whole thing, so
    the 5s auto-refresh stays cheap as the log grows (it rotates at 10 MB).
    The partial first line of the tail window is dropped.
    """
    from sassymcp._paths import HOME
    jsonl = HOME / "audit.jsonl"
    if not jsonl.exists():
        return []
    try:
        size = jsonl.stat().st_size
        read_bytes = min(size, _TAIL_BYTES)
        with jsonl.open("rb") as f:
            if size > read_bytes:
                f.seek(size - read_bytes)
            chunk = f.read()
    except OSError:
        return []
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if size > read_bytes and lines:
        lines = lines[1:]  # the first line is almost certainly truncated
    out: list[dict] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if len(out) >= limit:
            break
    return out


def _audit_panel_mutation(actor: str, api_path: str, changes: dict) -> None:
    """Best-effort audit event for a panel settings/rules mutation.

    Mirrors the MCP tool path: goes through log_tool_call so the entry
    lands in audit.log/audit.jsonl with the standard ts/timestamp fields
    and the existing two-layer redaction (audit._mask_args masks values
    key-named like token/secret/password and redacts credential-shaped
    substrings). `changes` maps config key -> {"old": ..., "new": ...}.
    Never raises — audit must not break the panel.
    """
    if not changes:
        return
    try:
        from sassymcp.modules.audit import log_tool_call
    except Exception:
        return
    try:
        args = {"actor": actor, "api": api_path}
        args.update(changes)
        log_tool_call("control_panel", args, 0)
    except Exception:
        pass


def _status() -> dict:
    from sassymcp import policy
    from sassymcp.modules.runtime_config import get
    try:
        from sassymcp import __version__
    except Exception:
        __version__ = "?"
    tier = "free"
    try:
        from sassymcp.license import validate_license
        lic = validate_license()
        tier = lic.get("tier", "free")
        if lic.get("addons"):
            tier += "+" + ",".join(lic["addons"])
    except Exception:
        pass
    return {
        "version": __version__,
        "tier": tier,
        "effective_mode": policy.current_mode(),
        "permission_mode_raw": get("permission.mode", "") or "",
        "valid_modes": list(policy.VALID_MODES),
        "sandbox_roots": [str(r) for r in policy.sandbox_roots()],
    }


def _settings() -> dict:
    from sassymcp import policy
    from sassymcp.modules.runtime_config import get
    return {
        "effective_mode": policy.current_mode(),
        "permission.mode": get("permission.mode", "") or "",
        "valid_modes": list(policy.VALID_MODES),
        "sandboxRoots": list(get("permission.sandboxRoots", []) or []),
        "sandboxRoots_resolved": [str(r) for r in policy.sandbox_roots()],
        "interceptor.destructiveAction": get("interceptor.destructiveAction", "block"),
        "tier": _status()["tier"],
    }


def _apply_settings(body: dict, actor: str = "control_panel") -> tuple[int, dict]:
    from sassymcp import policy
    from sassymcp.modules.runtime_config import get, set_val
    changes: dict = {}
    if "mode" in body:
        m = str(body["mode"] or "").strip().lower()
        if m and m not in policy.VALID_MODES:
            return 400, {"error": f"invalid mode {m!r}", "valid": list(policy.VALID_MODES)}
        # Trust-tier parity with the sassy_permission MCP tool (set_mode to
        # bypass requires confirm='YES' there): the panel must not be a
        # confirm-free backdoor to bypass mode. BEHAVIOR CHANGE: POSTs that
        # set mode=bypass without confirm:"YES" now get 400 instead of 200.
        if m == "bypass" and str(body.get("confirm") or "") != "YES":
            return 400, {"error": ("setting permission.mode to 'bypass' requires "
                                   'confirm:"YES" in the POST body')}
        old = get("permission.mode", "")
        set_val("permission.mode", m)
        changes["permission.mode"] = {"old": old, "new": m}
    if "sandboxRoots" in body:
        roots = body["sandboxRoots"]
        if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
            # audit any mutation already applied above before rejecting
            _audit_panel_mutation(actor, "/api/settings", changes)
            return 400, {"error": "sandboxRoots must be a list of strings"}
        # the UI labels these "absolute paths" — enforce it server-side
        bad = [r for r in roots if not os.path.isabs(r)]
        if bad:
            _audit_panel_mutation(actor, "/api/settings", changes)
            return 400, {"error": "sandboxRoots must be absolute paths",
                         "bad": bad}
        old_roots = list(get("permission.sandboxRoots", []) or [])
        set_val("permission.sandboxRoots", roots)
        changes["permission.sandboxRoots"] = {"old": old_roots, "new": list(roots)}
    if "destructiveAction" in body:
        da = str(body["destructiveAction"] or "block").strip().lower()
        if da not in ("block", "confirm"):
            _audit_panel_mutation(actor, "/api/settings", changes)
            return 400, {"error": "destructiveAction must be 'block' or 'confirm'"}
        old_da = get("interceptor.destructiveAction", "block")
        set_val("interceptor.destructiveAction", da)
        changes["interceptor.destructiveAction"] = {"old": old_da, "new": da}
    _audit_panel_mutation(actor, "/api/settings", changes)
    return 200, _settings()


def _classifiers() -> dict:
    """Read-only view of the built-in destructive-command classifiers that
    gate the shell, so the panel can show *why* a command would be caught."""
    try:
        from sassymcp.modules import _security as sec
    except Exception:
        return {"delete_keywords": [], "word_blocks": [], "hard_blocks": [], "pattern_tiers": {}}
    return {
        "delete_keywords": sorted(getattr(sec, "_DELETE_KEYWORDS", [])),
        "word_blocks": sorted(getattr(sec, "_WORD_MATCH_BLOCKS", [])),
        "hard_blocks": sorted(getattr(sec, "_HARDCODED_BLOCKS", [])),
        "pattern_tiers": dict(getattr(sec, "_PATTERN_TIERS", {})),
    }


def _rules() -> dict:
    from sassymcp.modules.runtime_config import get
    return {"rules": list(get("permission.rules", []) or [])}


def _apply_rules(body: dict, actor: str = "control_panel") -> tuple[int, dict]:
    from sassymcp.modules.runtime_config import get, set_val
    rules = body.get("rules")
    if not isinstance(rules, list):
        return 400, {"error": "body must be {\"rules\": [...]}"}
    for r in rules:
        if not isinstance(r, dict) or str(r.get("action", "")).lower() not in ("allow", "ask", "deny"):
            return 400, {"error": "each rule needs action in allow|ask|deny", "bad": r}
    old_rules = list(get("permission.rules", []) or [])
    set_val("permission.rules", rules)
    _audit_panel_mutation(
        actor, "/api/rules",
        {"permission.rules": {"old": old_rules, "new": list(rules)}},
    )
    return 200, _rules()


# ── Tool profiles (per-session MCP tool gating, human-only) ─────────────
#
# Profiles decide which registered tools the current MCP session can see
# (tools/list) and call (tools/call). Switching is HUMAN-surface only: the
# routes below are the only writers, and no MCP tool can change the active
# profile, so a session can never widen its own tool set.
#
# State is session-scoped and runtime-only (never persisted); a server
# restart always comes back up on "full".

def _tool_manager():
    """The server's FastMCP ToolManager, or None if not assembled yet.

    Lazy import (same pattern as _loaded_tools) so the panel module stays
    importable in isolation for unit tests.
    """
    try:
        from sassymcp.server import mcp
        return getattr(mcp, "_tool_manager", None)
    except Exception:
        return None


def _profile() -> dict:
    from sassymcp.modules import tool_profiles as tp
    return tp.profile_status()


def _apply_profile(body: dict, actor: str = "control_panel") -> tuple[int, dict]:
    from sassymcp.modules import tool_profiles as tp
    name = str(body.get("profile") or "").strip().lower()
    if not name:
        return 400, {"error": "body must be {\"profile\": <name>, ...}"}
    tm = _tool_manager()
    if tm is None or not tp.is_bound():
        return 503, {"error": "tool profiles not initialized (server still starting?)"}
    confirm = str(body.get("confirm") or "").strip().upper() == "YES"
    old = tp.get_active()
    old_custom = tp.get_custom_groups()
    kwargs: dict = {"confirm": confirm}
    if name == "custom":
        groups = body.get("groups")
        if not isinstance(groups, list):
            return 400, {"error": "custom profile needs {\"groups\": [...]}"}
        kwargs["groups"] = [str(g) for g in groups]
    try:
        result = tp.activate_profile(name, tm, **kwargs)
    except tp.ConfirmRequired as e:
        return 400, {"error": str(e), "confirm_required": True}
    except ValueError as e:
        return 400, {"error": str(e)}
    changes = {"profile": {"old": old, "new": result["active"]}}
    if name == "custom":
        changes["custom_groups"] = {
            "old": old_custom, "new": result["custom_groups"]}
    _audit_panel_mutation(actor, "/api/profile", changes)
    return 200, result


# ── Cockpit: read-only tool visualizers ───────────────────────────────
#
# The cockpit turns the operational tools that an LLM almost never calls
# (network sockets, process tables, screen captures, defender/firewall
# status, server self-metrics) into a live dashboard. It runs each tool
# THROUGH the registered MCP tool (reusing all the real logic + the audit
# trail) and auto-detects how to render the result.
#
# Safety: only the tools in _COCKPIT_TOOLS may be invoked from the panel,
# and every one is read-only. The panel never reaches sassy_shell,
# fileops writes, selfmod, github mutations, etc. — there is no code path
# from a cockpit request to a mutating tool.

# view-key -> (tool_name, default_kwargs). The view-key is the stable name
# the UI asks for; the tool may or may not be loaded depending on the
# licensed tool groups, which the catalog reports per-view.
_COCKPIT_VIEWS: dict[str, tuple[str, dict]] = {
    # Network
    "netstat":        ("sassy_netstat", {}),
    "open_ports":     ("sassy_open_ports", {}),
    "arp":            ("sassy_arp_table", {}),
    # Processes / autostart
    "processes":      ("sassy_processes", {}),
    "autoruns":       ("sassy_autorun_entries", {}),
    # Security posture
    "defender":       ("sassy_defender_status", {}),
    "firewall":       ("sassy_firewall_status", {}),
    "eventlog":       ("sassy_eventlog", {}),
    # System
    "system":         ("sassy_system_info", {}),
    # Screen (vision)
    "screen":         ("sassy_screen_glance", {}),
    "ocr":            ("sassy_screen_ocr", {}),
    "windows":        ("sassy_list_windows", {}),
    # Server self-observability ("full stack" view of SassyMCP itself)
    "metrics":        ("sassy_observability_metrics", {}),
    "health":         ("sassy_observability_health", {}),
    "tool_stats":     ("sassy_observability_tool_stats", {}),
    "recent_calls":   ("sassy_recent_tool_calls", {}),
    "tool_usage":     ("sassy_tool_usage", {}),
    # Brain: continuity planes (coordination mesh + persistent memory)
    "peers":          ("sassy_peer_list", {}),
    "memory_stats":   ("sassy_memory_stats", {}),
    "milestones":     ("sassy_memory_milestones", {}),
}

# Hard allowlist — the only tools the panel may execute. Derived from the
# views above; kept as a set for O(1) membership and as the single source
# of truth a reviewer can audit.
_COCKPIT_TOOLS: frozenset[str] = frozenset(t for t, _ in _COCKPIT_VIEWS.values())


def _loaded_tools() -> dict:
    """Map of registered tool name -> Tool object, or {} if the server
    isn't assembled yet. Imported lazily so the panel module stays
    importable in isolation (e.g. unit tests)."""
    try:
        from sassymcp.server import mcp
        return getattr(getattr(mcp, "_tool_manager", None), "_tools", {}) or {}
    except Exception:
        return {}


def _run_tool(name: str, kwargs: dict):
    """Invoke an allowlisted read-only tool and return (result, error).

    Runs the registered MCP tool — i.e. tool.fn, which is the async audit
    wrapper — on a fresh event loop in this panel thread. The wrapper
    swallows rate-limiter loop-binding errors (limiter failure = allow
    through), so running it off the main server loop is safe. Reusing the
    real tool means the cockpit shows exactly what the LLM would get, and
    the call still lands in the audit trail.
    """
    if name not in _COCKPIT_TOOLS:
        return None, f"tool {name!r} is not permitted in the cockpit"
    tool = _loaded_tools().get(name)
    if tool is None:
        return None, f"{name} is not loaded — enable its tool group / tier"
    fn = getattr(tool, "fn", None)
    if fn is None:
        return None, f"{name} has no callable"
    import asyncio
    import inspect
    try:
        if inspect.iscoroutinefunction(fn):
            result = asyncio.run(fn(**kwargs))
        else:
            result = fn(**kwargs)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    return result, None


_IMAGE_KEYS = ("image_base64", "screenshot_base64", "image", "b64", "png_base64")


def _classify_result(result) -> dict:
    """Auto-detect how to render a tool result.

    Returns a dict with a 'kind' the UI knows how to draw:
      image   — base64 image + scalar metadata
      table   — list of flat row dicts (+ optional scalar metadata)
      keyvals — a flat key/value object
      error   — the tool reported an error
      text    — anything else, as preformatted text
    """
    parsed = result
    if isinstance(result, str):
        s = result.strip()
        if s[:1] in "[{":
            try:
                parsed = json.loads(s)
            except (ValueError, json.JSONDecodeError):
                parsed = result

    def _scalars(d: dict) -> dict:
        return {k: v for k, v in d.items() if not isinstance(v, (list, dict))}

    if isinstance(parsed, dict):
        # image payload?
        for k in _IMAGE_KEYS:
            v = parsed.get(k)
            if isinstance(v, str) and len(v) > 100:
                return {"kind": "image", "image": v, "meta": _scalars(
                    {kk: vv for kk, vv in parsed.items() if kk != k})}
        # explicit error envelope?
        if "error" in parsed and len([k for k in parsed if k != "error"]) <= 2:
            return {"kind": "error", "error": str(parsed.get("error"))}
        # object wrapping exactly one list-of-rows -> table
        list_fields = [k for k, v in parsed.items()
                       if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
        if len(list_fields) == 1:
            lf = list_fields[0]
            return {"kind": "table", "label": lf, "rows": parsed[lf],
                    "meta": _scalars({k: v for k, v in parsed.items() if k != lf})}
        # otherwise a flat status card
        return {"kind": "keyvals", "pairs": parsed}

    if isinstance(parsed, list):
        if parsed and all(isinstance(x, dict) for x in parsed):
            return {"kind": "table", "rows": parsed, "meta": {}}
        return {"kind": "text", "text": "\n".join(str(x) for x in parsed)}

    return {"kind": "text", "text": result if isinstance(result, str)
            else json.dumps(parsed, indent=2, default=str)}


def _cockpit_catalog() -> dict:
    """Which cockpit views are available right now (tool loaded or not)."""
    loaded = _loaded_tools()
    views = {}
    for key, (tool, _kw) in _COCKPIT_VIEWS.items():
        views[key] = {"tool": tool, "available": tool in loaded}
    return {"views": views}


def _cockpit_view(key: str) -> tuple[int, dict]:
    spec = _COCKPIT_VIEWS.get(key)
    if not spec:
        return 404, {"error": f"unknown cockpit view {key!r}"}
    tool, kwargs = spec
    result, err = _run_tool(tool, dict(kwargs))
    if err:
        return 200, {"tool": tool, "view": key, "kind": "error", "error": err}
    out = _classify_result(result)
    out.update({"tool": tool, "view": key})
    return 200, out


# ── Pure router (unit-testable) ───────────────────────────────────────

def handle_api(method: str, path: str, query: dict, body: dict | None,
               actor: str = "control_panel") -> tuple[int, dict]:
    """Route an API request to a (status_code, json_obj). No I/O on sockets.

    `actor` identifies the mutation source for the audit trail (do_POST
    derives it from how the panel token was presented); POST /api/settings
    and POST /api/rules mutations are audit-logged with it.
    """
    body = body or {}
    if path == "/api/status" and method == "GET":
        return 200, _status()
    if path == "/api/events" and method == "GET":
        try:
            limit = int((query.get("limit") or ["100"])[0])
        except (ValueError, TypeError):
            limit = 100
        limit = max(1, min(limit, 1000))
        return 200, {"events": _audit_events(limit)}
    if path == "/api/settings":
        if method == "GET":
            return 200, _settings()
        if method == "POST":
            return _apply_settings(body, actor)
    if path == "/api/cockpit" and method == "GET":
        view = (query.get("view") or [None])[0]
        if view:
            return _cockpit_view(view)
        return 200, _cockpit_catalog()
    if path == "/api/classifiers" and method == "GET":
        return 200, _classifiers()
    if path == "/api/rules":
        if method == "GET":
            return 200, _rules()
        if method == "POST":
            return _apply_rules(body, actor)
    if path == "/api/profile":
        if method == "GET":
            return 200, _profile()
        if method == "POST":
            return _apply_profile(body, actor)
    return 404, {"error": f"no route for {method} {path}"}


# ── HTTP handler ──────────────────────────────────────────────────────

def _provided_token(handler: BaseHTTPRequestHandler, query: dict) -> str | None:
    # Preferred: X-Panel-Token header. The ?token= query form is deprecated
    # (tokens leak into browser history, shell history, and any log that
    # captures the URL) but still accepted for backward compatibility with
    # the panel UI's first-load flow and existing bookmarks.
    h = handler.headers.get("X-Panel-Token")
    if h:
        return h
    q = query.get("token")
    if q:
        logger.warning("panel token supplied via ?token= query string "
                       "(deprecated); prefer the X-Panel-Token header")
        return q[0]
    return None


_MAX_BODY_BYTES = 1 << 20  # 1 MiB; panel POST bodies are a few hundred bytes
_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")


def _host_ok(host_header: str | None, port: int) -> bool:
    """DNS-rebinding defense: the browser must have addressed the panel by a
    loopback name and its real port. A rebinding page reaches 127.0.0.1 under
    the attacker's hostname, which shows up here."""
    host = (host_header or "").strip().lower()
    if not host:
        return False
    if host in {f"{name}:{port}" for name in _LOOPBACK_NAMES}:
        return True
    return port == 80 and host in _LOOPBACK_NAMES


def _same_origin_ok(headers, port: int) -> bool:
    """False when a browser says the request comes from another site.

    Non-browser clients send neither header and are judged by the token.
    """
    site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return False
    origin = (headers.get("Origin") or "").strip().lower()
    if origin and origin not in {f"http://{name}:{port}" for name in _LOOPBACK_NAMES}:
        return False
    return True


def _csp(nonce: str | None = None) -> str:
    """The panel's Content-Security-Policy. The page gets a per-response
    nonce for its one <script> and one <style>; everything else gets nothing."""
    if nonce is None:
        return "default-src 'none'; frame-ancestors 'none'"
    return ("default-src 'none'; "
            f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "img-src data:; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class _PanelHandler(BaseHTTPRequestHandler):
    server_version = "SassyMCPPanel"
    _nonce: str | None = None

    def log_message(self, *a):  # silence stdlib request logging
        pass

    def end_headers(self):
        # Here rather than in _send so stdlib-generated responses
        # (send_error: 400/501/...) carry the same headers.
        self.send_header("Content-Security-Policy", _csp(self._nonce))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self._nonce = None
        super().end_headers()

    def _send(self, status: int, body: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, obj: dict):
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json")

    def _host_guard(self) -> bool:
        if _host_ok(self.headers.get("Host"), self.server.server_address[1]):
            return True
        self._json(403, {"error": "Host header is not this panel's loopback address"})
        return False

    def do_GET(self):
        if not self._host_guard():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path in ("/", "/index.html"):
            # The page is static and holds no secrets, so it is served
            # without a token: it takes the token from ?token= once (then
            # strips it from the address bar) or asks for it, keeps it in
            # sessionStorage, and sends it only as X-Panel-Token. Every
            # /api call below is token-gated.
            self._nonce = secrets.token_urlsafe(18)
            page = INDEX_HTML.replace("__CSP_NONCE__", self._nonce)
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return
        token = _provided_token(self, query)
        if parsed.path.startswith("/api/"):
            if not _token_ok(token):
                self._json(403, {"error": "missing or bad token"})
                return
            status, obj = handle_api("GET", parsed.path, query, None)
            self._json(status, obj)
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        # The body is never read on the refusal paths below, so the
        # connection cannot be reused.
        self.close_connection = True
        if not self._host_guard():
            return
        if not _same_origin_ok(self.headers, self.server.server_address[1]):
            self._json(403, {"error": "cross-site request refused"})
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        token = _provided_token(self, query)
        if not parsed.path.startswith("/api/"):
            self._send(404, b"not found", "text/plain")
            return
        if not _token_ok(token):
            self._json(403, {"error": "missing or bad token"})
            return
        # Clamp before reading: rfile.read(-1) waits for EOF and a huge
        # value waits for bytes that never come; either parks this thread.
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json(400, {"error": "bad Content-Length"})
            return
        if length < 0:
            self._json(400, {"error": "bad Content-Length"})
            return
        if length > _MAX_BODY_BYTES:
            self._json(413, {"error": f"body larger than {_MAX_BODY_BYTES} bytes"})
            return
        try:
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "body must be JSON"})
            return
        if not isinstance(body, dict):
            self._json(400, {"error": "body must be a JSON object"})
            return
        self.close_connection = False
        # Actor identity for the audit trail: the panel has a single bearer
        # token, so the best available identity is how it was presented.
        actor = "panel:" + ("header" if self.headers.get("X-Panel-Token") else "query")
        status, obj = handle_api("POST", parsed.path, query, body, actor=actor)
        self._json(status, obj)


# ── Lifecycle ─────────────────────────────────────────────────────────

# Loopback is non-negotiable: bearer-style token over plain HTTP is only
# safe when the packets never leave the host. start_panel always binds here.
_LOOPBACK = "127.0.0.1"


def coerce_port(val, default: int = DEFAULT_PORT) -> int:
    """Best-effort int port from possibly-bad config (string, None, junk)."""
    try:
        p = int(val)
    except (TypeError, ValueError):
        return default
    return p if 1 <= p <= 65535 else default


def current_port() -> int | None:
    """The actual bound port if the panel is running, else None."""
    return _server.server_address[1] if _server is not None else None


def start_panel(port: int = DEFAULT_PORT) -> dict:
    """Start the panel in a daemon thread (idempotent). Returns {url, token}.

    Always binds loopback (127.0.0.1) — never an externally reachable
    interface, regardless of config. If the preferred port is taken, tries
    the next few before giving up.
    """
    global _server, _thread
    if _server is not None:
        return panel_info()  # reports the actual bound port
    port = coerce_port(port)
    last_err = None
    for p in range(port, port + 10):
        try:
            srv = ThreadingHTTPServer((_LOOPBACK, p), _PanelHandler)
        except OSError as e:
            last_err = e
            continue
        _server = srv
        _thread = threading.Thread(target=srv.serve_forever, name="sassymcp-panel", daemon=True)
        _thread.start()
        info = panel_info()
        # Log the TOKENLESS url — the tokenized one must never land in logs
        # (query-string tokens leak into log aggregators; audit C F4).
        logger.info(f"Control Panel on {panel_base_url()}")
        return info
    logger.warning(f"Control Panel could not bind a port: {last_err}")
    return {"url": None, "token": panel_token(), "error": str(last_err)}


def stop_panel() -> None:
    global _server, _thread
    if _server is not None:
        try:
            _server.shutdown()
            _server.server_close()
        except Exception:
            pass
    _server = None
    _thread = None


def panel_base_url(port: int | None = None) -> str:
    """Tokenless panel URL — safe for logs, status output, and LLM callers.

    The bearer token must never be logged or printed; it is revealed only
    through the explicit `sassy_panel url` / `rotate` tool actions.
    """
    p = current_port() or coerce_port(DEFAULT_PORT if port is None else port)
    return f"http://{_LOOPBACK}:{p}/"


def panel_info(port: int | None = None) -> dict:
    """URL + token. When the panel is running, reports the ACTUAL bound
    port (which may differ from `port` if the preferred one was taken);
    otherwise falls back to `port` (or the default) as a best guess.

    The `url` embeds the token as ?token= as a one-time bootstrap link: on
    first load the page moves the token into sessionStorage, strips it from
    the address bar, and from then on sends it only in the X-Panel-Token
    header. ?token= on /api calls is deprecated (still accepted, logged as
    a warning). Never log or print this tokenized URL — use
    panel_base_url() for anything that lands in logs.
    """
    tok = panel_token()
    p = current_port() or coerce_port(DEFAULT_PORT if port is None else port)
    return {"url": f"{panel_base_url(p)}?token={tok}", "token": tok, "port": p}


def is_running() -> bool:
    return _server is not None


# The single-page UI. Vanilla JS, no external deps, no inline style or event
# attributes (the CSP allows only the nonce'd <style> and <script>). It takes
# the token from ?token= once, moves it into sessionStorage, strips it from
# the address bar, and sends it only as X-Panel-Token.
INDEX_HTML = r"""<!doctype html>
<html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>SassyMCP Control Panel</title>
<style nonce="__CSP_NONCE__">
  [hidden]{display:none!important}
  .m0{margin:0}.wauto{width:auto}.fnone{flex:none}.mt5{margin-top:.5rem}.mt6{margin-top:.6rem}
  h3.h3a{margin:.25rem 0}h3.h3b{margin:1.25rem 0 .25rem}
  button.act.green{background:#238636;color:#fff}button.act.plain{background:transparent;color:var(--fg);border:1px solid var(--line)}
  label.profrow{display:flex;gap:.5rem;align-items:baseline;margin:.45rem 0;cursor:pointer}
  label.grouprow{display:inline-flex;gap:.35rem;align-items:center;margin:.25rem .6rem .25rem 0;font-size:.82rem;color:var(--fg)}
  .overlay{position:fixed;inset:0;background:rgba(1,4,9,.8);display:flex;align-items:center;justify-content:center;z-index:10}
  .dialog{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:1rem 1.25rem;max-width:520px;width:90%}
  :root{--bg:#0d1117;--panel:#161b22;--line:#30363d;--fg:#c9d1d9;--muted:#8b949e;--accent:#58a6ff;--ok:#3fb950;--warn:#d29922;--bad:#f85149}
  *{box-sizing:border-box}
  body{margin:0;font-family:ui-sans-serif,system-ui,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}
  header{display:flex;align-items:center;gap:1rem;padding:.75rem 1rem;border-bottom:1px solid var(--line);background:var(--panel)}
  header h1{font-size:1rem;margin:0;font-weight:600}
  header .meta{color:var(--muted);font-size:.8rem}
  .pill{padding:.1rem .5rem;border:1px solid var(--line);border-radius:999px;font-size:.75rem}
  nav{display:flex;gap:.25rem;padding:.5rem 1rem;border-bottom:1px solid var(--line)}
  nav button{background:transparent;border:1px solid transparent;color:var(--muted);padding:.4rem .8rem;border-radius:6px;cursor:pointer;font-size:.85rem}
  nav button.active{color:var(--fg);background:var(--bg);border-color:var(--line)}
  main{padding:1rem;max-width:1100px}
  .pane{display:none}.pane.active{display:block}
  table{width:100%;border-collapse:collapse;font-size:.8rem}
  th,td{text-align:left;padding:.35rem .5rem;border-bottom:1px solid var(--line);vertical-align:top}
  th{color:var(--muted);font-weight:500}
  td.cmd{font-family:ui-monospace,Consolas,monospace;color:var(--fg);word-break:break-all}
  .tag{font-size:.7rem;padding:.05rem .4rem;border-radius:4px;border:1px solid var(--line)}
  .tag.block,.tag.deny{color:var(--bad);border-color:var(--bad)} .tag.allow{color:var(--ok);border-color:var(--ok)}
  .tag.ask,.tag.confirm{color:var(--warn);border-color:var(--warn)}
  label{display:block;margin:.75rem 0 .25rem;color:var(--muted);font-size:.8rem}
  select,input,textarea{background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:.4rem .5rem;font-size:.85rem;width:100%;max-width:520px}
  textarea{min-height:160px;font-family:ui-monospace,Consolas,monospace}
  button.act{background:var(--accent);color:#04101f;border:none;border-radius:6px;padding:.45rem .9rem;cursor:pointer;font-weight:600;margin-top:.75rem}
  .row{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}
  .chip{display:inline-flex;gap:.4rem;align-items:center;border:1px solid var(--line);border-radius:6px;padding:.2rem .5rem;font-size:.8rem;font-family:ui-monospace,monospace}
  .chip button{background:none;border:none;color:var(--bad);cursor:pointer;font-size:1rem;line-height:1}
  .hint{color:var(--muted);font-size:.78rem;margin:.25rem 0 0}
  .toast{position:fixed;right:1rem;bottom:1rem;background:var(--panel);border:1px solid var(--line);padding:.6rem .9rem;border-radius:8px;font-size:.85rem;opacity:0;transition:opacity .2s}
  .toast.show{opacity:1}
  .toast.err{border-color:var(--bad);color:var(--bad)}
  /* cockpit */
  main.wide{max-width:1400px}
  .cards{display:grid;gap:.75rem;grid-template-columns:repeat(auto-fit,minmax(330px,1fr))}
  .card{border:1px solid var(--line);border-radius:8px;background:var(--panel);overflow:hidden}
  .card.wide{grid-column:1/-1}
  .card .chead{display:flex;align-items:center;gap:.5rem;padding:.45rem .7rem;border-bottom:1px solid var(--line)}
  .card .chead h3{margin:0;font-size:.85rem;font-weight:600}
  .card .chead .tool{color:var(--muted);font-size:.68rem;font-family:ui-monospace,monospace;margin-left:auto}
  .card .cbody{padding:.55rem .7rem;max-height:440px;overflow:auto}
  .card.na{opacity:.5}
  .mini{background:var(--accent);color:#04101f;border:none;border-radius:5px;padding:.2rem .55rem;cursor:pointer;font-size:.72rem;font-weight:600}
  pre.out{margin:0;font-family:ui-monospace,Consolas,monospace;font-size:.74rem;white-space:pre-wrap;word-break:break-word;color:var(--fg)}
  img.shot{max-width:100%;border:1px solid var(--line);border-radius:6px;display:block}
  dl.kv{display:grid;grid-template-columns:auto 1fr;gap:.18rem .8rem;font-size:.78rem;margin:0}
  dl.kv dt{color:var(--muted)} dl.kv dd{margin:0;font-family:ui-monospace,monospace;word-break:break-word}
  td.num{text-align:right;font-variant-numeric:tabular-nums}
  .metarow{display:flex;flex-wrap:wrap;gap:.3rem;margin-bottom:.5rem}
  .err{color:var(--bad)} .spin{color:var(--muted);font-size:.78rem}
</style></head>
<body>
<header>
  <h1>SassyMCP <span class=meta>Control Panel</span></h1>
  <span class=pill id=mode>mode …</span>
  <span class=pill id=tier>tier …</span>
  <span class=meta id=ver></span>
</header>
<nav>
  <button data-pane=events class=active>Event log</button>
  <button data-pane=server>Server</button>
  <button data-pane=brain>Brain</button>
  <button data-pane=network>Network</button>
  <button data-pane=procs>Processes</button>
  <button data-pane=security>Security</button>
  <button data-pane=screen>Screen</button>
  <button data-pane=settings>Settings</button>
  <button data-pane=rules>Classifiers &amp; rules</button>
  <button data-pane=profiles>Profiles</button>
</nav>
<main class=wide>
  <section class="pane active" id=events>
    <div class=row><button class=act id=refresh>Refresh</button>
      <label class=m0>auto every 5s <input type=checkbox id=auto class=wauto></label></div>
    <table><thead><tr><th>time</th><th>event</th><th>tool</th><th>detail</th></tr></thead>
      <tbody id=evrows></tbody></table>
  </section>

  <section class=pane id=settings>
    <label>Permission mode</label>
    <select id=setmode></select>
    <p class=hint id=modehint></p>
    <label>Sandbox roots (the jail — one per line, absolute paths)</label>
    <textarea id=roots placeholder="V:\Projects\MyApp"></textarea>
    <label>Legacy interceptor.destructiveAction (used when mode is unset)</label>
    <select id=destr><option value=block>block</option><option value=confirm>confirm</option></select>
    <div><button class=act id=savesettings>Save settings</button></div>
  </section>

  <section class=pane id=rules>
    <h3 class=h3a>Built-in classifiers <span class=hint>(read-only — what the shell gates by default)</span></h3>
    <div id=classifiers></div>
    <h3 class=h3b>Your allow / ask / deny rules</h3>
    <p class=hint>First match wins, evaluated before the mode default.
      Fields: action (allow|ask|deny), and any of tool (glob), path (glob), command (regex).</p>
    <div id=rulelist></div>
    <label>Add rule (JSON)</label>
    <textarea id=newrule placeholder='{"action":"deny","tool":"sassy_shell","command":"rm"}'></textarea>
    <div class=row><button class=act id=addrule>Add rule</button>
      <button class="act green" id=saverules>Save all rules</button></div>
  </section>

  <section class=pane id=profiles>
    <h3 class=h3a>Tool profile <span class=hint>(session-scoped — resets to Full Access on restart)</span></h3>
    <p class=hint>A profile gates which tools this session can see
      (<code>tools/list</code>) and call (<code>tools/call</code>), including
      fan-out through <code>sassy_batch</code>. Switching is human-only —
      no MCP tool can change the profile, so a session can never widen its
      own tool set. Moving to a broader tool set is an explicit,
      audit-logged escalation.</p>
    <div id=proflist></div>
    <div id=profgroups class=mt5></div>
    <div class=row><button class=act id=applyprofile>Apply profile</button>
      <span class=hint id=profactive></span></div>
  </section>

  <section class=pane id=server><div class=cards id=cards-server></div></section>
  <section class=pane id=brain><div class=cards id=cards-brain></div></section>
  <section class=pane id=network><div class=cards id=cards-network></div></section>
  <section class=pane id=procs><div class=cards id=cards-procs></div></section>
  <section class=pane id=security><div class=cards id=cards-security></div></section>
  <section class=pane id=screen><div class=cards id=cards-screen></div></section>
</main>
<div class=toast id=toast></div>
<div class=overlay id=authbox hidden><div class=dialog>
  <p><b>Panel token needed.</b> Paste the token from <code>sassy_panel url</code>
    or <code>~/.sassymcp/control_panel.token</code>. It stays in this tab only.</p>
  <input type=password id=authinput autocomplete=off>
  <div><button class=act id=authok>Unlock</button></div>
</div></div>
<div class=overlay id=confirmbox hidden><div class=dialog>
  <p id=confirmmsg></p>
  <label for=confirminput>Type YES to confirm</label>
  <input id=confirminput autocomplete=off>
  <div class=row><button class=act id=confirmok>Confirm</button>
    <button class="act plain" id=confirmcancel>Cancel</button></div>
</div></div>
<script nonce="__CSP_NONCE__">
// Token: taken from ?token= once, then kept in sessionStorage (this tab only)
// and removed from the address bar, so it does not stay in history, a
// bookmark, or a Referer. It is only ever sent as the X-Panel-Token header.
const TOKEN_KEY='sassymcpPanelToken';
let TOKEN='';
try{TOKEN=sessionStorage.getItem(TOKEN_KEY)||'';}catch(e){}
(function(){const qs=new URLSearchParams(location.search);const t=qs.get('token');
  if(t===null)return;
  if(t){TOKEN=t;try{sessionStorage.setItem(TOKEN_KEY,t);}catch(e){}}
  qs.delete('token');const rest=qs.toString();
  history.replaceState(null,'',location.pathname+(rest?'?'+rest:'')+location.hash);})();
let RULES = [];
function toast(m,err){const t=document.getElementById('toast');t.textContent=m;t.className='toast show'+(err?' err':'');setTimeout(()=>t.className='toast',2200);}
function needToken(){document.getElementById('authbox').hidden=false;document.getElementById('authinput').focus();}
async function call(path,method,body){
  const r=await fetch('/api'+path,{method:method||'GET',headers:{'X-Panel-Token':TOKEN,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
  const j=await r.json().catch(()=>({}));
  if(r.status===403&&j.error==='missing or bad token')needToken();
  return {ok:r.ok,status:r.status,j:j};
}
async function api(path,method,body){
  const r=await call(path,method,body);
  if(!r.ok){toast(r.j.error||('HTTP '+r.status),true);throw new Error(r.j.error||r.status);}
  return r.j;
}
// A dangerous change is only sent with confirm:'YES' after the person at the
// keyboard has typed YES here. Resolves true only for that exact word.
function askYes(message){return new Promise(resolve=>{
  const box=document.getElementById('confirmbox'),inp=document.getElementById('confirminput');
  document.getElementById('confirmmsg').textContent=message;inp.value='';box.hidden=false;inp.focus();
  const done=v=>{box.hidden=true;resolve(v);};
  document.getElementById('confirmok').onclick=()=>done(inp.value==='YES');
  document.getElementById('confirmcancel').onclick=()=>done(false);});}
function esc(s){return (s==null?'':String(s)).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
// tabs
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{
  document.querySelectorAll('nav button').forEach(x=>x.classList.remove('active'));
  document.querySelectorAll('.pane').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');document.getElementById(b.dataset.pane).classList.add('active');
  if(COCKPIT[b.dataset.pane])showPane(b.dataset.pane);
});
// header + status
async function loadStatus(){const s=await api('/status');
  document.getElementById('mode').textContent='mode: '+s.effective_mode;
  document.getElementById('tier').textContent='tier: '+s.tier;
  document.getElementById('ver').textContent='v'+s.version;}
// events
function eventTag(e){const t=(e.event||e.type||'').toLowerCase();
  let cls='';if(t.includes('block')||t.includes('deny'))cls='deny';
  else if(t.includes('allow'))cls='allow';else if(t.includes('confirm')||t.includes('ask'))cls='ask';
  return '<span class="tag '+cls+'">'+esc(e.event||e.type||'event')+'</span>';}
async function loadEvents(){const {events}=await api('/events?limit=200');
  document.getElementById('evrows').innerHTML=events.map(e=>{
    const ts=e.timestamp?new Date(e.timestamp*1000).toLocaleTimeString():(e.time||'');
    const detail=esc(e.command||e.pattern||e.detail||JSON.stringify(e.extra||{}));
    return '<tr><td>'+esc(ts)+'</td><td>'+eventTag(e)+'</td><td>'+esc(e.tool_name||e.tool||'')+'</td><td class=cmd>'+detail+'</td></tr>';
  }).join('')||'<tr><td colspan=4 class=hint>No events yet.</td></tr>';}
document.getElementById('refresh').onclick=loadEvents;
let autoTimer=null;
document.getElementById('auto').onchange=e=>{if(e.target.checked){autoTimer=setInterval(loadEvents,5000);}else{clearInterval(autoTimer);}};
// settings
const MODE_HINTS={strict:'Block destructive patterns everywhere.',confirm:'Destructive patterns need a confirm token.',sandbox:'Relaxed inside the jail; anything outside the roots is refused.',bypass:'Allow everything except protected paths.','':'Derive from the legacy destructiveAction setting.'};
let CUR_MODE='';
async function loadSettings(){const s=await api('/settings');
  const sel=document.getElementById('setmode');
  sel.innerHTML=['',...s.valid_modes].map(m=>'<option value="'+m+'">'+(m||'(unset — derived)')+'</option>').join('');
  sel.value=s['permission.mode']||'';CUR_MODE=sel.value;
  document.getElementById('modehint').textContent=MODE_HINTS[sel.value]||'';
  document.getElementById('roots').value=(s.sandboxRoots||[]).join('\n');
  document.getElementById('destr').value=s['interceptor.destructiveAction']||'block';}
document.getElementById('setmode').onchange=e=>{document.getElementById('modehint').textContent=MODE_HINTS[e.target.value]||'';};
document.getElementById('savesettings').onclick=async()=>{
  const roots=document.getElementById('roots').value.split('\n').map(x=>x.trim()).filter(Boolean);
  const body={sandboxRoots:roots,destructiveAction:document.getElementById('destr').value};
  const mode=document.getElementById('setmode').value;
  // The server requires confirm:'YES' to enter bypass mode. It is sent only
  // after the human typed YES; an unchanged mode is not re-sent at all.
  if(mode!==CUR_MODE){body.mode=mode;
    if(mode==='bypass'){
      if(!await askYes('Switch to BYPASS mode? Every destructive command will run without a block or a confirm step (protected paths excepted).')){toast('Not confirmed; nothing saved',true);return;}
      body.confirm='YES';}}
  await api('/settings','POST',body);
  toast('Settings saved');loadStatus();loadSettings();};
// rules
function renderRules(){document.getElementById('rulelist').innerHTML=RULES.map((r,i)=>
  '<div class=chip><span class="tag '+esc(r.action)+'">'+esc(r.action)+'</span>'+
  esc(JSON.stringify({tool:r.tool,path:r.path,command:r.command}))+
  '<button data-i="'+i+'">×</button></div>').join('')||'<p class=hint>No rules.</p>';
  document.querySelectorAll('#rulelist .chip button').forEach(b=>b.onclick=()=>{RULES.splice(+b.dataset.i,1);renderRules();});}
async function loadClassifiers(){const c=await api('/classifiers');
  const tierTag=t=>'<span class="tag '+(t==='high'?'deny':t==='medium'?'ask':'')+'">'+esc(t)+'</span>';
  const kw=(c.delete_keywords||[]).map(k=>'<span class=chip>'+esc(k)+'</span>').join(' ');
  const wb=(c.word_blocks||[]).map(k=>'<span class=chip>'+esc(k)+'</span>').join(' ');
  const hb=(c.hard_blocks||[]).map(k=>'<span class=chip>'+esc(k)+'</span>').join(' ');
  const pt=Object.entries(c.pattern_tiers||{}).map(([k,v])=>'<tr><td class=cmd>'+esc(k)+'</td><td>'+tierTag(v)+'</td></tr>').join('');
  document.getElementById('classifiers').innerHTML=
    '<p class=hint>Delete keywords (auto-staged to _DELETE_ when leading):</p><div class=row>'+kw+'</div>'+
    '<p class="hint mt6">Always-blocked, every mode (catastrophic):</p><div class=row>'+hb+' '+wb+'</div>'+
    '<p class="hint mt6">Tiered regex patterns:</p><table><tbody>'+pt+'</tbody></table>';}
async function loadRules(){const {rules}=await api('/rules');RULES=rules||[];renderRules();}
document.getElementById('addrule').onclick=()=>{try{const r=JSON.parse(document.getElementById('newrule').value);
  if(!['allow','ask','deny'].includes((r.action||'').toLowerCase())){toast('action must be allow|ask|deny',true);return;}
  RULES.push(r);renderRules();document.getElementById('newrule').value='';}catch(e){toast('rule must be valid JSON',true);}};
document.getElementById('saverules').onclick=async()=>{await api('/rules','POST',{rules:RULES});toast('Rules saved');};
// profiles
let PROF=null,SEL=null,CUSTOM_GROUPS=[];
async function loadProfiles(){try{PROF=await api('/profile');}catch(e){PROF=null;return;}
  SEL=PROF.active;CUSTOM_GROUPS=(PROF.custom_groups||[]).slice();renderProfiles();}
function renderProfiles(){
  const act=PROF.profiles.find(p=>p.name===PROF.active);
  document.getElementById('profactive').textContent='Active: '+(act?act.title:PROF.active);
  document.getElementById('proflist').innerHTML=PROF.profiles.map(p=>
    '<label class=profrow>'+
    '<input type=radio name=prof value="'+esc(p.name)+'"'+(p.name===SEL?' checked':'')+' class="wauto fnone">'+
    '<span><b>'+esc(p.title)+'</b>'+(p.name===PROF.active?' <span class="tag allow">active</span>':'')+
    ' <span class=hint>'+(p.tool_count==null?'':p.tool_count+' tools · ')+esc(p.description)+'</span></span></label>').join('');
  document.querySelectorAll('input[name=prof]').forEach(r=>r.onchange=()=>{SEL=r.value;renderProfGroups();});
  renderProfGroups();
}
function renderProfGroups(){
  const p=PROF.profiles.find(x=>x.name===SEL);const host=document.getElementById('profgroups');
  if(!p){host.innerHTML='';return;}
  if(p.name==='custom'){
    host.innerHTML='<p class=hint>Tick the groups this session may use. <b>meta</b> is always on (introspection).</p><div class=row>'+
      PROF.groups.map(g=>'<label class=grouprow>'+
      '<input type=checkbox data-g="'+esc(g.name)+'" class=wauto'+(g.name==='meta'?' checked disabled':(CUSTOM_GROUPS.includes(g.name)?' checked':''))+' title="'+esc(g.description)+'">'+esc(g.name)+'</label>').join('')+'</div>';
    host.querySelectorAll('input[data-g]').forEach(c=>c.onchange=()=>{
      CUSTOM_GROUPS=[...host.querySelectorAll('input[data-g]:checked')].map(x=>x.dataset.g);});
  }else if(p.name==='readonly'){
    host.innerHTML='<p class=hint>Computed per-tool from the curated MCP annotations — every tool with <code>readOnlyHint=true</code>. No group list applies.</p>';
  }else{
    host.innerHTML='<p class=hint>Groups in this profile:</p><div class=row>'+
      (p.groups||[]).map(g=>'<span class=chip>'+esc(g)+'</span>').join('')+'</div>';
  }
}
document.getElementById('applyprofile').onclick=async()=>{
  // Sent without confirm first. The server answers confirm_required when
  // the switch would expose currently-hidden tools (escalation); only then,
  // and only after the human typed YES, is it re-sent with confirm:'YES'.
  const body={profile:SEL};
  if(SEL==='custom')body.groups=CUSTOM_GROUPS.filter(g=>g!=='meta');
  let res=await call('/profile','POST',body);
  if(!res.ok&&res.j.confirm_required){
    if(!await askYes(res.j.error||'This switch exposes more tools to the session.')){toast('Not confirmed; profile unchanged',true);return;}
    body.confirm='YES';res=await call('/profile','POST',body);}
  if(!res.ok){toast(res.j.error||('HTTP '+res.status),true);return;}
  const r=res.j;
  const act=r.profiles.find(p=>p.name===r.active);
  toast('Profile: '+r.active+' ('+(act&&act.tool_count!=null?act.tool_count+' tools':'')+')');
  loadProfiles();};
// ── cockpit: read-only tool visualizers ──────────────────────────────
const COCKPIT={
  server:[{k:'health',l:'Health'},{k:'metrics',l:'Live metrics'},
          {k:'tool_usage',l:'Tool usage',wide:1},{k:'tool_stats',l:'Tool stats',wide:1},
          {k:'recent_calls',l:'Recent tool calls',wide:1}],
  brain:[{k:'peers',l:'Agents on the mesh',wide:1},{k:'memory_stats',l:'Memory'},
         {k:'milestones',l:'Milestones'},{k:'recent_calls',l:'Live tool calls',wide:1}],
  network:[{k:'netstat',l:'Connections',wide:1},{k:'open_ports',l:'Listening ports'},{k:'arp',l:'ARP table'}],
  procs:[{k:'system',l:'System'},{k:'processes',l:'Processes',wide:1},{k:'autoruns',l:'Autostart entries',wide:1}],
  security:[{k:'defender',l:'Endpoint protection'},{k:'firewall',l:'Firewall'},{k:'eventlog',l:'Event log',wide:1}],
  screen:[{k:'screen',l:'Live screen glance'},{k:'windows',l:'Windows',wide:1},{k:'ocr',l:'Screen OCR',wide:1}],
};
const AUTORUN=new Set(['health','metrics','system','tool_usage','screen','peers','memory_stats','milestones']);
let CATALOG=null;
async function ensureCatalog(){if(CATALOG===null){try{CATALOG=(await api('/cockpit')).views||{};}catch(e){CATALOG={};}}}
function tableHTML(rows){
  if(!rows||!rows.length)return '<p class=hint>empty</p>';
  const cols=[...rows.reduce((s,r)=>{Object.keys(r).forEach(k=>s.add(k));return s;},new Set())];
  const numc={};cols.forEach(c=>numc[c]=rows.every(r=>r[c]==null||typeof r[c]==='number'));
  return '<table><thead><tr>'+cols.map(c=>'<th>'+esc(c)+'</th>').join('')+'</tr></thead><tbody>'+
    rows.map(r=>'<tr>'+cols.map(c=>{const v=r[c];const cell=v==null?'':typeof v==='object'?JSON.stringify(v):String(v);
      return '<td'+(numc[c]?' class=num':'')+'>'+esc(cell)+'</td>';}).join('')+'</tr>').join('')+'</tbody></table>';
}
function kvHTML(o){return '<dl class=kv>'+Object.entries(o).map(([k,v])=>
  '<dt>'+esc(k)+'</dt><dd>'+esc(typeof v==='object'?JSON.stringify(v):String(v))+'</dd>').join('')+'</dl>';}
function metaHTML(m){const e=Object.entries(m||{}).filter(([,v])=>v!=null&&v!=='');
  return e.length?'<div class=metarow>'+e.map(([k,v])=>'<span class=chip>'+esc(k)+': '+esc(String(v))+'</span>').join('')+'</div>':'';}
function renderResult(el,r){
  if(!r){el.innerHTML='<p class="hint err">no response</p>';return;}
  if(r.kind==='error'){el.innerHTML='<p class="hint err">'+esc(r.error||'error')+'</p>';return;}
  if(r.kind==='image'){el.innerHTML=metaHTML(r.meta)+'<img class=shot src="data:image/jpeg;base64,'+esc(r.image)+'">';return;}
  if(r.kind==='table'){el.innerHTML=metaHTML(r.meta)+tableHTML(r.rows);return;}
  if(r.kind==='keyvals'){el.innerHTML=kvHTML(r.pairs||{});return;}
  el.innerHTML='<pre class=out>'+esc(r.text||'(empty)')+'</pre>';
}
async function runView(key,bodyEl){
  bodyEl.innerHTML='<span class=spin>running…</span>';
  try{renderResult(bodyEl,await api('/cockpit?view='+encodeURIComponent(key)));}
  catch(e){bodyEl.innerHTML='<p class="hint err">'+esc(e.message||'failed')+'</p>';}
}
function buildPane(pane){
  const host=document.getElementById('cards-'+pane);
  if(!host||host.dataset.built)return;
  host.dataset.built='1';
  COCKPIT[pane].forEach(c=>{
    const info=CATALOG&&CATALOG[c.k];const avail=!info||info.available!==false;
    const tool=info?info.tool:'';
    const card=document.createElement('div');
    card.className='card'+(c.wide?' wide':'')+(avail?'':' na');
    card.innerHTML='<div class=chead><h3>'+esc(c.l)+'</h3><span class=tool>'+esc(tool)+'</span>'+
      (avail?'<button class=mini>↻ run</button>':'<span class=chip>not in this tier</span>')+
      '</div><div class=cbody><span class=hint>'+(avail?'click run':'tool not loaded')+'</span></div>';
    host.appendChild(card);
    if(avail){const body=card.querySelector('.cbody');
      card.querySelector('.mini').onclick=()=>runView(c.k,body);
      if(AUTORUN.has(c.k))runView(c.k,body);}
  });
}
async function showPane(pane){await ensureCatalog();buildPane(pane);}
// init
function init(){[loadStatus,loadEvents,loadSettings,loadClassifiers,loadRules,loadProfiles].forEach(f=>f().catch(()=>{}));}
document.getElementById('authok').onclick=()=>{const v=document.getElementById('authinput').value.trim();
  if(!v)return;TOKEN=v;try{sessionStorage.setItem(TOKEN_KEY,v);}catch(e){}
  document.getElementById('authinput').value='';document.getElementById('authbox').hidden=true;init();};
if(TOKEN)init();else needToken();
</script>
</body></html>
"""
