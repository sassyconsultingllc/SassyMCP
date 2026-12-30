# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Audit - Tool call logging with automatic rotation.

Logs every MCP tool invocation with timestamp, tool name, and sanitized
arguments. Logs are stored in $SASSYMCP_HOME/audit.log (default
~/.sassymcp/audit.log) and rotated at 10MB.

Secret masking happens at TWO layers:

  1. sassymcp/server.py::audit_tool wraps every tool and redacts kwargs
     whose names look like secrets (password, token, etc.) BEFORE calling
     log_tool_call. That covers the common case.

  2. This module additionally scans values for token-shaped strings and
     known prefixes (ghp_, github_pat_, sk-, AKIA...). Layer 2 is the
     defense-in-depth pass for callers that bypass the server wrapper
     (e.g., crosslink, or anything imported as audit.log_tool_call).
"""

import json
import re
import time

from sassymcp._audit_io import append_audit
from sassymcp._paths import HOME as _LOG_DIR

_LOG_FILE = _LOG_DIR / "audit.log"
_JSONL_FILE = _LOG_DIR / "audit.jsonl"
_MAX_LOG_SIZE = 10 * 1024 * 1024  # 10 MB
_MAX_ROTATIONS = 5

# In-memory counters for get_stats()
_stats = {
    "total_calls": 0,
    "successful_calls": 0,
    "failed_calls": 0,
    "tool_counts": {},
    "session_start": time.time(),
}


def get_stats() -> dict:
    """Return session usage statistics."""
    return {
        "total_calls": _stats["total_calls"],
        "successful_calls": _stats["successful_calls"],
        "failed_calls": _stats["failed_calls"],
        "tool_counts": dict(sorted(
            _stats["tool_counts"].items(),
            key=lambda x: x[1], reverse=True
        )),
        "session_uptime_seconds": int(time.time() - _stats["session_start"]),
    }


def _rotate_if_needed():
    """Rotate log file if it exceeds max size."""
    if not _LOG_FILE.exists():
        return
    try:
        if _LOG_FILE.stat().st_size < _MAX_LOG_SIZE:
            return
    except OSError:
        return

    # Rotate: audit.log -> audit.log.1 -> audit.log.2 -> ...
    for i in range(_MAX_ROTATIONS - 1, 0, -1):
        src = _LOG_DIR / f"audit.log.{i}"
        dst = _LOG_DIR / f"audit.log.{i + 1}"
        if src.exists():
            try:
                src.rename(dst)
            except OSError:
                pass

    try:
        _LOG_FILE.rename(_LOG_DIR / "audit.log.1")
    except OSError:
        pass


def _rotate_jsonl_if_needed():
    """Rotate JSONL file if it exceeds max size."""
    if not _JSONL_FILE.exists():
        return
    try:
        if _JSONL_FILE.stat().st_size < _MAX_LOG_SIZE:
            return
    except OSError:
        return
    for i in range(_MAX_ROTATIONS - 1, 0, -1):
        src = _LOG_DIR / f"audit.jsonl.{i}"
        dst = _LOG_DIR / f"audit.jsonl.{i + 1}"
        if src.exists():
            try:
                src.rename(dst)
            except OSError:
                pass
    try:
        _JSONL_FILE.rename(_LOG_DIR / "audit.jsonl.1")
    except OSError:
        pass


def log_pattern_event(event: str, tool_name: str, pattern: str, command: str, extra: dict | None = None):
    """Log a pattern-detection event (block or bypass) for forensic review.

    event: 'pattern_block' (interceptor refused to run) or
           'pattern_bypass' (allow_pattern opt-in let it through).
    pattern: the matched pattern label, e.g. 'truncate-by-redirect'.

    Both forms are written to audit.log/audit.jsonl with a stable
    'pattern_event' field so users can grep for false-positive candidates
    via sassy_audit_search('pattern_block') or the dedicated
    sassy_audit_false_positives tool.
    """
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed()
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "timestamp": time.time(),
            "event": event,
            "pattern_event": True,
            "tool": tool_name,
            "pattern": pattern,
            # Same value-level masking as log_tool_call: a command line can
            # carry a PAT, a password flag or a credentialed URL.
            "command": _redact_value(command)[:500],
        }
        if extra:
            for k, v in extra.items():
                if is_sensitive_name(k):
                    continue  # confirm tokens and the like never reach the log
                entry[k] = v if isinstance(v, (int, float, bool)) else _redact_value(v)[:300]
        append_audit(_LOG_FILE, entry)
        _rotate_jsonl_if_needed()
        append_audit(_JSONL_FILE, entry)
    except OSError:
        pass


def log_intercept(tool_name: str, keyword: str, command: str, targets: list, results: list):
    """Log a delete-interception event to audit.log + audit.jsonl.

    Forensic record of every time the safe-delete interceptor fires.
    Keeps the raw command, detected keyword, and what was moved/skipped.
    """
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed()
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "timestamp": time.time(),
            "event": "intercept_delete",
            "tool": tool_name,
            "keyword": keyword,
            "command": _redact_value(command)[:500],
            "targets": [_redact_value(t)[:300] for t in targets],
            "results": [_redact_value(r)[:300] for r in results],
        }
        append_audit(_LOG_FILE, entry)
        _rotate_jsonl_if_needed()
        append_audit(_JSONL_FILE, entry)
    except OSError:
        pass


# Argument names that carry a secret. Matched against the SEGMENTS of a
# snake_case / camelCase / UPPER_CASE name, never as substrings: substring
# matching redacted `key_path`, `keyword`, `author` and `bypass`, and still
# missed `pwd`, `pat`, `dsn` and `cookie`.
_SENSITIVE_SEGMENTS = frozenset({
    "password", "passwords", "passwd", "passphrase", "pass", "pwd", "pw",
    "secret", "secrets", "token", "pat", "auth", "authorization", "bearer",
    "credential", "credentials", "cred", "creds", "cookie", "cookies",
    "dsn", "apikey", "privkey", "privatekey", "accesskey", "secretkey",
})
# `key` alone is an ordinary name (state key, registry key); it is a secret
# only when qualified.
_SENSITIVE_KEY_QUALIFIERS = frozenset({
    "api", "private", "priv", "access", "secret", "license", "licence",
    "signing", "encryption", "ssh", "auth", "master",
})
_SENSITIVE_SUFFIXES = (
    "password", "passwd", "passphrase", "secret", "token", "apikey",
    "cookie", "credential", "credentials",
)
_NAME_SEGMENT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


def is_sensitive_name(name) -> bool:
    """True when an argument / variable / header name denotes a secret."""
    segs = [m.lower() for m in _NAME_SEGMENT_RE.findall(str(name))]
    for i, seg in enumerate(segs):
        if seg in _SENSITIVE_SEGMENTS or seg.endswith(_SENSITIVE_SUFFIXES):
            return True
        if seg in ("key", "keys") and i and segs[i - 1] in _SENSITIVE_KEY_QUALIFIERS:
            return True
        if seg == "id" and i and segs[i - 1] == "session":
            return True
    return False


# Value-level regex matches for shapes that are credentials regardless of
# what key they came in under (catches `command="ssh -p ghp_..." too).
#
# Conservative by design: only prefixes/shapes with near-zero collision
# risk against ordinary prose. RESIDUAL (accepted, 2026-09-21): arbitrary
# non-standard secrets echoed in exception text (custom token formats,
# passwords, API keys with no distinctive prefix) cannot be recognized
# here — no regex distinguishes them from ordinary words. Key-based
# masking (is_sensitive_name) is the backstop for those; values
# under innocuous keys with no recognizable shape remain visible.
_VALUE_SECRET_PATTERNS = (
    re.compile(r"\bghp_[A-Za-z0-9]{30,}\b"),           # GitHub fine-grained PAT prefix
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b"),   # GitHub fine-grained PAT
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),         # OpenAI/Anthropic-style
    re.compile(r"\bxoxb-[A-Za-z0-9-]{20,}\b"),         # Slack bot token
    re.compile(r"\bxoxp-[A-Za-z0-9-]{20,}\b"),         # Slack user token
    re.compile(r"\bxoxe-[A-Za-z0-9-]{20,}\b"),         # Slack external/enterprise token
    re.compile(r"\bAIza[A-Za-z0-9_\-]{35}\b"),         # Google API key
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),               # AWS access key id
    re.compile(r"\bASIA[A-Z0-9]{16}\b"),               # AWS STS key id
    # A secret argument inside a JSON payload, such as one operation of
    # sassy_batch. The closing quote may have been cut off by truncation.
    re.compile(r'"[^"]*(?:password|secret|token|api_key)[^"]*"\s*:\s*"(?:[^"\\]|\\.)*"?', re.IGNORECASE),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----"),
)

# Shapes where only PART of the match is the secret: group 1 is kept.
_VALUE_SECRET_KEEP_PREFIX = (
    # scheme://user:password@host
    re.compile(r"(://[^/\s:@]*:)[^@\s/]+(?=@)"),
    # Credential-bearing HTTP headers, in a header line, a curl -H argument
    # or a JSON object. The value runs to the closing quote or line end.
    re.compile(
        r"((?:proxy-)?authorization|(?:set-)?cookie|x-api-key|x-auth-token)"
        r"(\\?[\"']?\s*[:=]\s*\\?[\"']?)[^\"'\n\\]+",
        re.IGNORECASE,
    ),
    # --password VALUE / --token=VALUE style flags
    re.compile(
        r"(--?(?:password|passwd|passphrase|token|secret|api[-_]?key)(?:=|\s+))"
        r"(?:\"[^\"]*\"|'[^']*'|\S+)",
        re.IGNORECASE,
    ),
    # NAME_TOKEN=value / $env:API_KEY = "value" assignments
    re.compile(
        r"(\b\w*(?:password|passwd|secret|token|api_?key|credentials?)\w*\s*=\s*)"
        r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)",
        re.IGNORECASE,
    ),
)


def _redact_value(value) -> str:
    """Apply value-level masking. Returns the (possibly stringified) value
    with credential-shaped substrings replaced by ***REDACTED***."""
    s = str(value)
    for pat in _VALUE_SECRET_PATTERNS:
        s = pat.sub("***REDACTED***", s)
    for pat in _VALUE_SECRET_KEEP_PREFIX:
        s = pat.sub(lambda m: "".join(g for g in m.groups() if g) + "***REDACTED***", s)
    return s


def _redact_headers(value):
    """Redact credential header values in a dict or a JSON-object string."""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return _redact_value(value)
        if not isinstance(parsed, dict):
            return _redact_value(value)
        return json.dumps(_redact_headers(parsed))
    if isinstance(value, dict):
        return {
            k: ("***REDACTED***" if is_sensitive_name(k) or str(k).lower() == "x-api-key"
                else _redact_value(v))
            for k, v in value.items()
        }
    return _redact_value(value)


def redact_args(args: dict) -> dict:
    """Redact one tool call's arguments, by name and by value.

    Shared by server.audit_tool and log_tool_call. Returns the original
    value when nothing in it needed masking, so callers keep its type.
    """
    names = [args.get(k) for k in ("name", "key", "variable", "var") if isinstance(args.get(k), str)]
    sibling_sensitive = any(is_sensitive_name(n) for n in names)
    out: dict = {}
    for k, v in args.items():
        k_lower = str(k).lower()
        if is_sensitive_name(k):
            out[k] = "***REDACTED***"
        elif sibling_sensitive and k_lower in ("value", "val", "new_value"):
            # sassy_env_set(name="API_TOKEN", value=<the secret>)
            out[k] = "***REDACTED***"
        elif k_lower == "headers":
            out[k] = _redact_headers(v)
        else:
            s = str(v)
            red = _redact_value(s)
            out[k] = v if red == s else red
    return out


def _mask_args(args: dict) -> dict:
    """Mask both key-based and value-based secrets, then truncate.

    server.audit_tool already redacts most credential-shaped kwargs, but
    we re-check here so callers that bypass the wrapper (crosslink, etc.)
    can't accidentally write a raw password into audit.log.
    """
    out: dict = {}
    for k, v in redact_args(args).items():
        s = str(v)
        if len(s) > 200:
            s = s[:200] + "...(truncated)"
        out[k] = s
    return out


def log_tool_call(tool_name: str, args: dict, elapsed_ms: int = 0, error: str | None = None):
    """Log a tool invocation. Called by the audit wrapper in server.py.

    Args:
        tool_name: Name of the tool that was called.
        args: Sanitized arguments dict (this module re-masks anyway).
        elapsed_ms: Execution time in milliseconds.
        error: Error message if the tool raised an exception.
    """
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed()

        # Two-layer masking (see module docstring).
        sanitized = _mask_args(args)

        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "timestamp": time.time(),
            "tool": tool_name,
            "args": sanitized,
            "ms": elapsed_ms,
        }
        if error:
            # Apply value-level masking to the exception text too — some
            # subprocess errors echo the offending argv (passwords, PATs)
            # in their message, and the raw message lands here.
            entry["error"] = _redact_value(error)[:500]

        # Update in-memory stats
        _stats["total_calls"] += 1
        if error:
            _stats["failed_calls"] += 1
        else:
            _stats["successful_calls"] += 1
        _stats["tool_counts"][tool_name] = _stats["tool_counts"].get(tool_name, 0) + 1

        append_audit(_LOG_FILE, entry)

        # Also write JSONL for structured queries (rotate same as log)
        _rotate_jsonl_if_needed()
        append_audit(_JSONL_FILE, entry)
    except OSError:
        pass  # Don't let logging failures break tools


# Rows one audit read may return. `lines[-0:]` is the whole list, so an
# unclamped count=0 returned the entire 10 MB log.
_MAX_READ_ROWS = 1000


def _clamp_count(count) -> int:
    try:
        n = int(count)
    except (TypeError, ValueError):
        n = 50
    return max(1, min(n, _MAX_READ_ROWS))


def register(server):
    @server.tool()
    def sassy_audit_log(count: int = 50) -> str:
        """Read recent audit log entries."""
        if not _LOG_FILE.exists():
            return "No audit log entries yet"

        try:
            lines = _LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as e:
            return f"Error reading audit log: {e}"

        count = _clamp_count(count)
        recent = lines[-count:] if len(lines) > count else lines
        return "\n".join(recent)

    @server.tool()
    def sassy_audit_search(keyword: str, count: int = 50) -> str:
        """Search audit log for a keyword."""
        if not _LOG_FILE.exists():
            return "No audit log entries yet"

        try:
            lines = _LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as e:
            return f"Error reading audit log: {e}"

        count = _clamp_count(count)
        needle = keyword.lower()
        matches = [line for line in lines if needle in line.lower()]
        recent = matches[-count:] if len(matches) > count else matches
        return "\n".join(recent) if recent else f"No entries matching '{keyword}'"

    @server.tool()
    def sassy_audit_false_positives(count: int = 20, include_bypasses: bool = True) -> str:
        """Show recent shell-interceptor pattern matches (blocks + bypasses).

        Surfaces the noisy-pattern events you'd otherwise have to grep for.
        Each row: timestamp | event | pattern | command (truncated).

        Args:
            count: max rows to return (newest last).
            include_bypasses: if False, show only blocks (commands that
                actually got refused). True also includes pattern_bypass
                entries — useful for auditing what the allow_pattern flag
                has been used to let through.
        """
        if not _JSONL_FILE.exists():
            return "No audit entries yet"
        try:
            lines = _JSONL_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as e:
            return f"Error reading audit log: {e}"

        wanted = {"pattern_block"}
        if include_bypasses:
            wanted.add("pattern_bypass")

        rows = []
        for line in lines:
            try:
                obj = json.loads(line)
            except (ValueError, json.JSONDecodeError):
                continue
            if obj.get("event") in wanted:
                rows.append(obj)

        if not rows:
            return "No pattern_block / pattern_bypass entries yet"

        rows = rows[-_clamp_count(count):]
        out = []
        for r in rows:
            out.append(
                f"{r.get('ts','?')} | {r.get('event','?'):<15} | "
                f"{r.get('pattern','?')!s:<25} | {str(r.get('command',''))[:120]}"
            )
        return "\n".join(out)

    @server.tool()
    def sassy_audit_clear(confirm: str = "") -> str:
        """Rotate the audit log to a timestamped archive.

        The log is NEVER unlinked — always renamed to audit.cleared.<ts>.log
        so forensic history is preserved. Pass confirm='YES' to proceed.
        """
        if confirm != "YES":
            return (
                "Refused: sassy_audit_clear requires confirm='YES' — "
                "and rotates the log rather than deleting it. "
                "Existing log is preserved as audit.cleared.<ts>.log"
            )
        try:
            stamp = time.strftime("%Y%m%dT%H%M%S")
            archived = []
            if _LOG_FILE.exists():
                dst = _LOG_DIR / f"audit.cleared.{stamp}.log"
                _LOG_FILE.rename(dst)
                archived.append(str(dst))
            if _JSONL_FILE.exists():
                dst = _LOG_DIR / f"audit.cleared.{stamp}.jsonl"
                _JSONL_FILE.rename(dst)
                archived.append(str(dst))
            # Record the rotation itself in the fresh log.
            log_tool_call("sassy_audit_clear", {"archived": str(archived)}, 0)
            return "Audit log rotated to:\n" + "\n".join(archived)
        except OSError as e:
            return f"Error rotating audit log: {e}"
