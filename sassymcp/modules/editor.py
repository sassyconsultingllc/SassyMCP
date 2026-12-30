# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Editor - Surgical diff-based file editing.

Provides edit_block functionality: find exact text in a file and replace it
without rewriting the entire file. Includes fuzzy matching fallback with
character-level diff reporting when exact match fails.

v1.1.2: refuses edits on protected paths (SassyMCP source, ~/.sassymcp) and
snapshots existing content to _DELETE_/<name>.pre-edit.<ts><ext> before
applying so destructive edits can always be undone.
"""

import difflib
import shutil
import time
from pathlib import Path

from sassymcp._atomic import atomic_write_bytes
from sassymcp.modules import audit as _audit
from sassymcp.modules._security import is_protected_path, is_sensitive_read_path
from sassymcp.modules.fileops import _check_write_path

_STAGING_FOLDER = "_DELETE_"


# ── Sensitive-read safety floor ─────────────────────────────────────
#
# is_sensitive_read_path() is the denylist for credential/secret material
# (~/.ssh, ~/.aws, SassyMCP tokens, /etc/shadow, browser login DBs, ...).
# Editing a file requires reading it (and _guard_edit snapshots it), so the
# floor is enforced in _guard_edit: it runs before any permission-mode /
# allowlist logic and before the file is touched, holding in bypass,
# standard, and sandbox modes alike. Refusals are audit-logged and reach
# the client as "Refused: ...".

_SENSITIVE_READ_LABELS = (
    (".ssh", "SSH private key material"),
    (".gnupg", "PGP/GPG key material"),
    (".aws", "AWS credential file"),
    (".kube", "Kubernetes credential file"),
    (".docker", "Docker credential file"),
    (".netrc", "stored credential file"),
    (".pypirc", "stored credential file"),
    (".npmrc", "stored credential file"),
    ("tokens", "SassyMCP token/credential file"),
    ("license", "SassyMCP license file"),
    ("login data", "browser credential database"),
    ("cookies", "browser cookie store"),
    ("keychains", "OS keychain"),
    ("credentials", "OS credential vault"),
    ("profiles", "browser profile data"),
    ("shadow", "OS password hash store"),
    ("gshadow", "OS password hash store"),
    ("sudoers", "OS privilege configuration"),
    ("sam", "Windows SAM credential hive"),
    ("security", "Windows SECURITY credential hive"),
)


def _sensitive_read_label(reason: str) -> str:
    """Best-effort human class name for a sensitive-read denylist match."""
    lowered = reason.lower()
    for fragment, label in _SENSITIVE_READ_LABELS:
        if fragment in lowered:
            return label
    return "sensitive credential material"


def _refuse_sensitive_read(tool_name: str, path: str) -> str | None:
    """Safety-floor refusal for file-content reads of credential material.

    Runs BEFORE any permission-mode / allowlist logic and before the file
    is touched (no existence probe, no bytes read), so it holds in bypass,
    standard, and sandbox modes alike. Every refusal attempt is written to
    the audit log. Returns the client-facing refusal string, or None when
    the path is not on the denylist.
    """
    try:
        denied, reason = is_sensitive_read_path(path)
    except Exception as e:  # the floor must never crash a tool
        _audit.log_intercept(tool_name, "sensitive_read_check_error",
                             str(path), [str(path)], [repr(e)])
        return None
    if not denied:
        return None
    label = _sensitive_read_label(reason or "")
    _audit.log_intercept(tool_name, "sensitive_read_refused",
                         str(path), [str(path)], [reason or label])
    return f"Refused: will not read {label} ({path}): {reason}"


def _snapshot_before_edit(p: Path) -> tuple[bool, str]:
    """Copy p into its adjacent _DELETE_/ as <stem>.pre-edit.<ts><suffix>.

    Returns (ok, path_or_error). Failure is returned so the caller can
    refuse the edit rather than proceed without a rollback point.
    """
    try:
        staging = p.parent / _STAGING_FOLDER
        staging.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        snap = staging / f"{p.stem}.pre-edit.{stamp}{p.suffix}"
        counter = 1
        while snap.exists():
            snap = staging / f"{p.stem}.pre-edit.{stamp}_{counter}{p.suffix}"
            counter += 1
        shutil.copy2(str(p), str(snap))
        return True, str(snap)
    except OSError as e:
        return False, f"snapshot failed: {e}"


def _guard_edit(path_str: str, tool_name: str) -> tuple[bool, str, Path | None]:
    """Sensitive-read floor + protection + write-policy gate for edit tools.

    The sensitive-read floor runs first: credential/secret material is
    refused before the file is touched (no existence probe, no content
    read, no snapshot), regardless of permission mode. The path then gets
    the same write check as sassy_write_file (allowedDirectories, the
    permission policy, protected roots).

    No snapshot is taken here: _commit_edit() snapshots only when a change
    is actually about to be written, so a failed match leaves no litter in
    _DELETE_/.

    Returns (ok, error, absolute_path).
    If ok is False, the caller must return error.
    """
    # Sensitive-read floor: refuse before touching the file.
    refusal = _refuse_sensitive_read(tool_name, path_str)
    if refusal:
        return False, refusal, None
    p = Path(path_str).absolute()
    if not p.exists():
        return False, f"Error: {path_str} does not exist", None
    if not p.is_file():
        return False, f"Error: {path_str} is not a file", None

    prot, reason = is_protected_path(p)
    if prot:
        _audit.log_intercept(tool_name, "protected_edit", path_str, [str(p)], [reason or ""])
        return False, f"Refused: edit of protected path blocked ({reason}). Edit SassyMCP sources outside the running MCP server (PR / local checkout), not via tool calls.", None

    err = _check_write_path(path_str)
    if err:
        return False, f"Error: {err}", None
    return True, "", p


class _Doc:
    """A file's text plus what is needed to write it back byte-faithfully."""

    def __init__(self, text: str, encoding: str, crlf: bool):
        self.text = text          # newlines normalised to \n when crlf is True
        self.encoding = encoding  # "utf-8" or "latin-1"
        self.crlf = crlf          # every line ending in the file is \r\n

    def norm(self, s: str) -> str:
        """Bring caller-supplied text to the document's newline convention."""
        return s.replace("\r\n", "\n") if self.crlf else s

    def encode(self, text: str) -> bytes:
        if self.crlf:
            text = text.replace("\n", "\r\n")
        return text.encode(self.encoding)


def _load_doc(p: Path) -> _Doc:
    """Read `p` without changing a byte of what an edit leaves untouched.

    Bytes are decoded strictly as UTF-8. A file that is not valid UTF-8 is
    read as latin-1, which maps every byte to one character and back, so it
    round-trips exactly (the old errors="replace" read turned each such byte
    into U+FFFD and wrote that back). Line endings are never translated: a
    file that uses CRLF throughout is matched with \n for convenience and
    written back with CRLF; a file with mixed endings is edited verbatim.
    """
    raw = p.read_bytes()
    try:
        text, encoding = raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        text, encoding = raw.decode("latin-1"), "latin-1"
    crlf = "\r\n" in text and "\n" not in text.replace("\r\n", "")
    if crlf:
        text = text.replace("\r\n", "\n")
    return _Doc(text, encoding, crlf)


def _commit_edit(p: Path, doc: _Doc, new_text: str, path_str: str, tool_name: str) -> str | None:
    """Snapshot, then atomically write. Returns an error string or None."""
    try:
        data = doc.encode(new_text)
    except UnicodeEncodeError as e:
        return (f"Error: {path_str} is not UTF-8 (edited as latin-1 to keep its "
                f"bytes intact) and the new text cannot be encoded that way: {e}")
    ok, snap = _snapshot_before_edit(p)
    if not ok:
        return f"Refused: {snap}"
    _audit.log_intercept(tool_name, "snapshot_before_edit", path_str, [str(p)], [f"snapshot -> {snap}"])
    try:
        atomic_write_bytes(p, data)
    except (OSError, PermissionError) as e:
        return f"Error writing {path_str}: {e}"
    return None


def _find_best_match(content: str, search_text: str, threshold: float = 0.8):
    """Find the best fuzzy match for search_text in content.

    Returns (start_index, end_index, similarity, matched_text) or None.
    """
    search_lines = search_text.splitlines()
    content_lines = content.splitlines()
    search_len = len(search_lines)

    if search_len == 0:
        return None

    best_ratio = 0.0
    best_start = -1
    best_end = -1
    best_matched = ""

    for i in range(len(content_lines) - search_len + 1):
        candidate_lines = content_lines[i : i + search_len]
        candidate = "\n".join(candidate_lines)
        ratio = difflib.SequenceMatcher(None, search_text, candidate).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = i
            best_end = i + search_len
            best_matched = candidate

    if best_ratio >= threshold:
        # Convert line indices to character indices
        lines = content.splitlines(keepends=True)
        char_start = sum(len(lines[i]) for i in range(best_start))
        char_end = sum(len(lines[i]) for i in range(best_end))
        return (char_start, char_end, best_ratio, best_matched)
    return None


def _char_diff(expected: str, actual: str) -> str:
    """Produce a character-level diff showing what's different."""
    sm = difflib.SequenceMatcher(None, expected, actual)
    parts = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            text = expected[i1:i2]
            # Show abbreviated context for long equal sections
            if len(text) > 60:
                parts.append(text[:25] + "..." + text[-25:])
            else:
                parts.append(text)
        elif op == "replace":
            parts.append(f"{{-{expected[i1:i2]}-}}{{+{actual[j1:j2]}+}}")
        elif op == "insert":
            parts.append(f"{{+{actual[j1:j2]}+}}")
        elif op == "delete":
            parts.append(f"{{-{expected[i1:i2]}-}}")
    return "".join(parts)


def register(server):
    @server.tool()
    def sassy_edit_block(path: str, old_text: str, new_text: str) -> str:
        """Surgical file edit: find old_text and replace with new_text.

        - Exact match preferred; fuzzy fallback with diff reporting
        - Fails if multiple exact matches found (provide more context)
        - Preserves file encoding and line endings (non-UTF-8 files are
          edited byte-faithfully; CRLF files stay CRLF)
        - Returns a preview of the change with surrounding context
        - Refuses edits on protected paths
        - Snapshots existing content to _DELETE_/ before applying (only
          when the edit is actually written), then writes atomically
        """
        ok, msg, p = _guard_edit(path, "sassy_edit_block")
        if not ok:
            return msg

        try:
            doc = _load_doc(p)
        except (OSError, PermissionError) as e:
            return f"Error reading {path}: {e}"
        content = doc.text
        old_text, new_text = doc.norm(old_text), doc.norm(new_text)
        if not old_text:
            return "Error: old_text is empty"

        # Try exact match
        count = content.count(old_text)

        if count == 1:
            # Single exact match — apply the edit
            new_content = content.replace(old_text, new_text, 1)
            if new_content == content:
                return f"No change: old_text and new_text are identical ({path} left untouched)."
            err = _commit_edit(p, doc, new_content, path, "sassy_edit_block")
            if err:
                return err

            # Build context preview
            idx = content.index(old_text)
            lines_before = content[:idx].splitlines()
            start_line = len(lines_before)
            preview_start = max(0, start_line - 2)
            new_lines = new_content.splitlines()
            end_line = start_line + len(new_text.splitlines())
            preview_end = min(len(new_lines), end_line + 2)
            preview = "\n".join(
                f"{i + 1:>4} | {new_lines[i]}"
                for i in range(preview_start, preview_end)
            )
            return f"Edit applied to {path} (line {start_line + 1}):\n{preview}"

        elif count > 1:
            # Multiple matches — need more context
            positions = []
            start = 0
            for _ in range(min(count, 5)):
                idx = content.index(old_text, start)
                line_num = content[:idx].count("\n") + 1
                positions.append(line_num)
                start = idx + 1
            return (
                f"Error: found {count} matches for the search text in {path}. "
                f"Matches at lines: {positions}. "
                f"Include more surrounding context in old_text to make it unique."
            )

        else:
            # No exact match — try fuzzy
            match = _find_best_match(content, old_text)
            if match:
                _, _, similarity, matched_text = match
                diff = _char_diff(old_text, matched_text)
                return (
                    f"No exact match found in {path}. "
                    f"Closest match ({similarity:.0%} similar):\n"
                    f"Diff: {diff}\n\n"
                    f"Use the exact text from the file for old_text."
                )
            return f"No match found for the search text in {path}."

    @server.tool()
    def sassy_edit_multi(path: str, edits: str) -> str:
        """Apply multiple edits to a file in one call.

        edits format (JSON string):
        [{"old": "text to find", "new": "replacement"}, ...]

        Edits are applied in order. Each must have exactly one match.
        Refuses edits on protected paths and snapshots existing content
        to _DELETE_/ before applying (only when all edits match and the
        file is actually written). The write is atomic and keeps the file's
        encoding and line endings.
        """
        import json as _json

        ok, msg, p = _guard_edit(path, "sassy_edit_multi")
        if not ok:
            return msg

        try:
            edit_list = _json.loads(edits)
        except _json.JSONDecodeError as e:
            return f"Error: invalid JSON in edits: {e}"

        if not isinstance(edit_list, list):
            return "Error: edits must be a JSON array of {old, new} objects"

        try:
            doc = _load_doc(p)
        except (OSError, PermissionError) as e:
            return f"Error reading {path}: {e}"
        original = content = doc.text

        applied = 0
        for i, edit in enumerate(edit_list):
            if not isinstance(edit, dict):
                return f"Error: edit {i} is not an object with 'old' and 'new'"
            old = edit.get("old", "")
            new = edit.get("new", "")
            if not isinstance(old, str) or not isinstance(new, str):
                return f"Error: edit {i} — 'old' and 'new' must be strings"
            old, new = doc.norm(old), doc.norm(new)
            if not old:
                return f"Error: edit {i} has empty 'old' field"
            count = content.count(old)
            if count == 0:
                return f"Error: edit {i} — no match found for old text"
            if count > 1:
                return f"Error: edit {i} — {count} matches found, need more context"
            content = content.replace(old, new, 1)
            applied += 1

        if content == original:
            return f"No change: the edits leave {path} identical (file left untouched)."
        err = _commit_edit(p, doc, content, path, "sassy_edit_multi")
        if err:
            return err

        return f"Applied {applied} edits to {path}"
