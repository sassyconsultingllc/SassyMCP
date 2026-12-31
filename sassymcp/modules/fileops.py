# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Enhanced FileOps — Full DC-parity file I/O.

Covers: read, write, read_multiple, list_dir, search, move, copy,
file_info, mkdir.  Adds Excel-sheet awareness to file_info,
read_multiple_files for batch reads, and image rendering support.
"""

import json
import os
import re
import shutil
import time
from pathlib import Path

from sassymcp._atomic import atomic_write_bytes
from sassymcp.modules import audit as _audit
from sassymcp.modules._security import (
    is_protected_path,
    is_sensitive_read_path,
    validate_path,
)


def _check_path(path: str) -> str | None:
    """Validate path against allowedDirectories. Returns error string or None.

    allowedDirectories is the explicit, user-configured allowlist. If
    it's not set, we fall back to a denylist: anything matching
    is_sensitive_read_path or is_protected_path is refused for write
    operations. The result is a tool surface that's "permissive by
    default, with a hard floor" — convenient for power users, but the
    floor prevents an LLM from clobbering credential files.
    """
    ok, err = validate_path(path)
    if not ok:
        return err
    # Permission engine: sandbox jail + allow/ask/deny rules. In the
    # default (strict) mode with no sandbox configured this is a no-op —
    # a path with no command always resolves to "allow" — so existing
    # behaviour is unchanged until the operator opts into sandbox/rules.
    # The engine must never crash a tool, but a failing engine must not
    # silently disable the sandbox either: an error here FAILS CLOSED.
    try:
        from sassymcp import policy
        d = policy.evaluate(path=path)
        # The protected-path floor is already enforced downstream by each
        # tool's own is_protected_path check (with its established message
        # and audit entry) and by _check_write_path. Don't pre-empt it here
        # — that would also start blocking protected-path *reads*. Surface
        # only the NEW engine verdicts: the sandbox jail and explicit rules.
        if d.action != "allow" and not d.reason.startswith("protected path"):
            return f"refused by permission policy ({d.mode}): {d.reason}"
    except Exception as e:
        return f"refused: permission policy check failed ({e!r})"
    return None


def _check_write_path(path: str) -> str | None:
    """Stricter check for write/move/delete: refuse sensitive-read paths
    AND protected-write paths even when allowedDirectories is empty.

    Reads still use _check_path; the extra denylist is only for tools
    that mutate the filesystem.
    """
    err = _check_path(path)
    if err:
        return err
    denied, reason = is_sensitive_read_path(path)
    if denied:
        return f"Refused: write to sensitive-read path. {reason}"
    prot, prot_reason = is_protected_path(path)
    if prot:
        return f"Refused: write to protected path. {prot_reason}"
    return None


# ── Sensitive-read safety floor ─────────────────────────────────────
#
# is_sensitive_read_path() is the denylist for credential/secret material
# (~/.ssh, ~/.aws, SassyMCP tokens, /etc/shadow, browser login DBs, ...).
# It is a SAFETY FLOOR, not a permission rule: it runs before any
# permission-mode / allowlist logic and before the file is touched, so it
# holds in bypass, standard, and sandbox modes alike. Every tool below that
# surfaces or relocates file bytes (copy/move are read-equivalent — the
# bytes leave their controlled location) calls _refuse_sensitive_read()
# first; the refusal is audit-logged and reaches the client as "Refused: ...".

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


def _find_sensitive_member(path: str | Path, _seen: set | None = None) -> str | None:
    """First path at or under `path` that is on the sensitive-read denylist.

    The denylist matches a path or its DESCENDANTS, so relocating an
    ANCESTOR (copy ~ elsewhere, zip ~/.., stage ~/.ssh's parent) would carry
    the credential files out from under it. Tools that relocate or pack a
    whole tree call this and refuse when it returns a path.

    Symlinked directories are followed (copytree does), with a visited set
    so a link cycle terminates.
    """
    if is_sensitive_read_path(path)[0]:
        return str(path)
    p = Path(path).absolute()
    try:
        if not p.is_dir():
            return None
        resolved = p.resolve(strict=False)
    except OSError:
        return None
    seen = _seen if _seen is not None else set()
    if resolved in seen:
        return None
    seen.add(resolved)

    # Fast path: the denylist is a short list of roots, so "does this tree
    # contain one" is a handful of lexists() calls rather than one predicate
    # call (~0.3 ms) per file of a home directory. With the roots known,
    # only symlinks can still reach a sensitive path, so only they need the
    # predicate. If the roots cannot be read, every entry is checked.
    fast = False
    try:
        from sassymcp.modules._security import _sensitive_read_roots
        for root in _sensitive_read_roots():
            try:
                r = root.resolve(strict=False)
            except (OSError, ValueError):
                r = root.absolute()
            if resolved in r.parents and os.path.lexists(r):
                return str(r)
        fast = True
    except Exception:
        fast = False

    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
        for name in (*dirnames, *filenames):
            full = os.path.join(dirpath, name)
            is_link = os.path.islink(full)
            if fast and not is_link:
                continue
            if is_sensitive_read_path(full)[0]:
                return full
            if is_link and os.path.isdir(full):
                hit = _find_sensitive_member(os.path.realpath(full), seen)
                if hit:
                    return f"{full} -> {hit}"
    return None


def _refuse_sensitive_tree(tool_name: str, path: str | Path) -> str | None:
    """Refusal string when `path` is, or contains, credential material."""
    try:
        member = _find_sensitive_member(path)
    except Exception as e:  # fail closed: an unscannable tree is not relocated
        member = f"{path} (scan failed: {e!r})"
    if not member:
        return None
    _audit.log_intercept(tool_name, "sensitive_tree_refused",
                         str(path), [str(member)], ["contains sensitive-read path"])
    return (f"Refused: {path} contains credential/secret material on the "
            f"sensitive-read denylist (first match: {member}). Relocating or "
            "archiving it would move those files out of their protected location.")


# Whole-file reads are capped: a multi-GB log must not be pulled into memory.
_MAX_READ_BYTES = 5_000_000


def _read_text_capped(p: Path, tail: bool = False) -> tuple[str, int]:
    """Read at most _MAX_READ_BYTES of a REGULAR file as UTF-8 text.

    Returns (text, bytes_not_read). Raises OSError for anything that is not
    a regular file: a FIFO blocks forever and /dev/zero never ends. With
    tail=True the LAST _MAX_READ_BYTES are read, so tail reads of a large
    log still work.
    """
    if not p.is_file():
        raise OSError("not a regular file (device, FIFO or socket)")
    with open(p, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        skipped = max(0, size - _MAX_READ_BYTES)
        if tail and skipped:
            f.seek(skipped)
        data = f.read(_MAX_READ_BYTES)
    return data.decode("utf-8", errors="replace"), skipped


_STAGING_FOLDER = "_DELETE_"


def register(server):

    @server.tool()
    def sassy_safe_delete(path: str) -> str:
        """Move a file or directory to a _DELETE_ staging folder for review.

        Instead of permanent deletion, items are moved to a _DELETE_ folder
        in the same parent directory. This minimises data loss from AI
        hallucinations or accidental deletions.
        """
        err = _check_path(path)
        if err:
            return f"Error: {err}"
        # absolute(), NOT resolve() — move the symlink itself, not its target.
        p = Path(path).absolute()
        if not p.exists() and not p.is_symlink():
            return f"Error: {path} does not exist"

        # Refuse to touch the SassyMCP source tree, .sassymcp config dir,
        # or anything named _DELETE_ (staging recursion).
        prot, reason = is_protected_path(p)
        if prot:
            _audit.log_intercept("sassy_safe_delete", "protected", str(p), [str(p)], [reason or "protected"])
            return f"Refused: {p} is protected ({reason})"

        # Staging is a MOVE: ~/.ssh would become ~/_DELETE_/.ssh, which the
        # sensitive-read denylist no longer covers. Refuse credential
        # material and any directory that contains it.
        refusal = _refuse_sensitive_tree("sassy_safe_delete", p)
        if refusal:
            return refusal

        staging = p.parent / _STAGING_FOLDER
        try:
            staging.mkdir(exist_ok=True)
        except OSError as e:
            return f"Error creating staging folder {staging}: {e}"
        dest = staging / p.name

        # Handle name collisions
        if dest.exists():
            stem = p.stem
            suffix = p.suffix if p.is_file() else ""
            counter = 1
            while dest.exists():
                new_name = f"{stem}_{counter}{suffix}" if suffix else f"{p.name}_{counter}"
                dest = staging / new_name
                counter += 1

        try:
            shutil.move(str(p), str(dest))
            _audit.log_intercept("sassy_safe_delete", "safe_delete", str(p), [str(p)], [f"moved to {dest}"])
            return f"Moved to staging: {p} -> {dest}"
        except (OSError, shutil.Error) as e:
            return f"Error moving to staging: {e}"

    @server.tool()
    def sassy_read_file(path: str, offset: int = 0, length: int = 1000) -> str:
        """Read file contents with line-based pagination.

        offset >= 0 : start from that line (0-based)
        offset < 0  : read last N lines (tail)
        length      : max lines to return (ignored when offset < 0)
        """
        # Safety floor: credential/secret material is refused before any
        # permission-mode logic and before the file is touched.
        refusal = _refuse_sensitive_read("sassy_read_file", path)
        if refusal:
            return refusal
        err = _check_path(path)
        if err:
            return f"Error: {err}"
        p = Path(path)
        if not p.exists():
            return f"Error: {path} does not exist"
        if p.is_dir():
            return f"Error: {path} is a directory — use sassy_list_dir"
        try:
            text, skipped = _read_text_capped(p, tail=offset < 0)
        except (OSError, PermissionError) as e:
            return f"Error reading {path}: {e}"

        lines = text.splitlines()
        total = len(lines)

        if offset < 0:
            selected = lines[offset:]
            start_line = max(0, total + offset)
        else:
            selected = lines[offset : offset + length]
            start_line = offset

        remaining = total - start_line - len(selected)
        header = f"[Reading {len(selected)} lines from line {start_line} (total: {total}, {remaining} remaining)]"
        if skipped:
            where = "first" if offset < 0 else "last"
            header += (f"\n[TRUNCATED: file exceeds the {_MAX_READ_BYTES}-byte read cap; "
                       f"the {where} {skipped} bytes were not read and line numbers "
                       "count only the part that was]")
        numbered = [f"  {start_line + i + 1:>5}\t{line}" for i, line in enumerate(selected)]
        return header + "\n" + "\n".join(numbered)

    @server.tool()
    def sassy_read_multiple(paths: str) -> str:
        """Read multiple files at once. paths = JSON array of file paths."""
        try:
            file_list = json.loads(paths)
        except json.JSONDecodeError:
            file_list = None
        if isinstance(file_list, str):
            file_list = [file_list]
        elif not isinstance(file_list, list):
            # Not JSON, or JSON that is not an array (paths="5" parses to an
            # int): treat the argument as a comma-separated list of paths.
            file_list = [p.strip() for p in str(paths).split(",") if p.strip()]

        results = []
        for fp in file_list:
            fp = str(fp)
            # Safety floor first: never surface credential/secret bytes,
            # regardless of permission mode.
            refusal = _refuse_sensitive_read("sassy_read_multiple", fp)
            if refusal:
                results.append(f"--- {fp} ---\n{refusal}")
                continue
            fp_err = _check_path(fp)
            if fp_err:
                results.append(f"--- {fp} ---\nError: {fp_err}")
                continue
            p = Path(fp)
            if not p.exists():
                results.append(f"--- {fp} ---\nError: file not found")
                continue
            try:
                text, skipped = _read_text_capped(p)
                note = (f"\n[TRUNCATED: {skipped} bytes beyond the "
                        f"{_MAX_READ_BYTES}-byte read cap were not read]") if skipped else ""
                results.append(f"--- {fp} ({len(text.splitlines())} lines) ---\n{text}{note}")
            except Exception as e:
                results.append(f"--- {fp} ---\nError: {e}")
        return "\n\n".join(results)

    @server.tool()
    def sassy_write_file(
        path: str,
        content: str,
        mode: str = "rewrite",
        encoding: str = "utf-8",
        line_endings: str = "preserve",
    ) -> str:
        """Write or append to a file. mode: rewrite | append.

        encoding: any Python codec name (utf-8, utf-16, ascii, latin-1, ...).
        line_endings: 'preserve' (default — write content verbatim),
                      'lf' (normalize all CRLF/CR to LF before writing),
                      'crlf' (normalize all to CRLF — useful for Windows
                      .bat / .ps1 files generated from a model that emits LF).

        Rewrite mode on an existing file first snapshots the prior contents
        into the adjacent _DELETE_/ staging folder so destructive overwrites
        can always be undone. Protected paths (SassyMCP source tree,
        ~/.sassymcp) are refused.

        Bypasses the shell-keyword interceptor entirely — content with
        words like 'format' or 'rm -rf' as data inside scripts is fine.
        Path validation runs `_check_write_path` (allowedDirectories +
        sensitive-read denylist + protected roots) so an LLM cannot
        write into ~/.ssh, ~/.aws, the SassyMCP source tree, etc. even
        when allowedDirectories is empty.
        """
        err = _check_write_path(path)
        if err:
            return f"Error: {err}"
        p = Path(path).absolute()

        if mode == "rewrite":
            prot, reason = is_protected_path(p)
            if prot:
                _audit.log_intercept(
                    "sassy_write_file", "protected_overwrite",
                    f"rewrite {path}", [str(p)], [reason or "protected"],
                )
                return (
                    f"Refused: rewrite of protected path blocked ({reason}). "
                    "Edit SassyMCP sources outside the running MCP server "
                    "(PR / local checkout), not via tool calls."
                )
            # Snapshot the existing file into _DELETE_ before overwriting.
            if p.exists() and p.is_file():
                try:
                    staging = p.parent / _STAGING_FOLDER
                    staging.mkdir(exist_ok=True)
                    stamp = time.strftime("%Y%m%dT%H%M%S")
                    snap = staging / f"{p.stem}.overwrite.{stamp}{p.suffix}"
                    counter = 1
                    while snap.exists():
                        snap = staging / f"{p.stem}.overwrite.{stamp}_{counter}{p.suffix}"
                        counter += 1
                    shutil.copy2(str(p), str(snap))
                    _audit.log_intercept(
                        "sassy_write_file", "snapshot_before_overwrite",
                        f"rewrite {path}", [str(p)], [f"snapshot -> {snap}"],
                    )
                except OSError as e:
                    return f"Error snapshotting {p} before overwrite: {e}"

        # Normalize line endings BEFORE encoding so the byte count below
        # reflects what actually hits disk.
        le = (line_endings or "preserve").lower()
        if le == "lf":
            content = content.replace("\r\n", "\n").replace("\r", "\n")
        elif le == "crlf":
            content = content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
        elif le != "preserve":
            return f"Error: unknown line_endings={le!r}. Use: preserve | lf | crlf"

        try:
            data = content.encode(encoding)
        except (LookupError, UnicodeEncodeError) as e:
            return f"Error encoding to {encoding!r}: {e}"

        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            if mode == "append":
                with open(p, "ab") as f:
                    f.write(data)
            else:
                # temp file + fsync + rename: a crash or a full disk mid-write
                # cannot leave the target truncated.
                atomic_write_bytes(p, data)
        except OSError as e:
            return f"Error writing {p}: {e}"
        lines = content.count("\n") + (0 if content.endswith("\n") else 1)
        return f"Written {lines} lines, {len(data)} bytes to {path} ({mode}, {encoding}, {le})"

    @server.tool()
    def sassy_list_dir(path: str, depth: int = 2) -> str:
        """List directory contents. [FILE]/[DIR] prefixes. depth controls recursion."""
        refused = _refuse_sensitive_read("sassy_list_dir", path)
        if refused:
            return refused
        err = _check_path(path)
        if err:
            return f"Error: {err}"
        depth = min(max(depth, 1), 10)
        results = []
        p = Path(path)
        if not p.is_dir():
            return f"Error: {path} is not a directory"

        def _walk(current, d, prefix=""):
            if d > depth:
                return
            try:
                entries = sorted(
                    current.iterdir(),
                    key=lambda e: (not e.is_dir(), e.name.lower()),
                )
            except PermissionError:
                results.append(f"[DENIED] {prefix}{current.name}")
                return
            limit = 100 if d > 1 else 500
            shown = 0
            total_items = 0
            for entry in entries:
                if entry.name.startswith(".") and d > 1:
                    continue
                if entry.name in ("node_modules", "__pycache__", ".git") and d > 1:
                    continue
                total_items += 1
                if shown >= limit:
                    continue
                rel = f"{prefix}{entry.name}"
                if entry.is_dir():
                    results.append(f"[DIR] {rel}")
                    _walk(entry, d + 1, f"{rel}/")
                else:
                    results.append(f"[FILE] {rel}")
                shown += 1
            if total_items > shown:
                results.append(f"  [WARNING] {total_items - shown} items hidden (showing {shown} of {total_items})")

        _walk(p, 1)
        return "\n".join(results[:1000])

    @server.tool()
    def sassy_search_files(
        path: str,
        pattern: str,
        search_type: str = "files",
        file_pattern: str = "",
        ignore_case: bool = True,
        max_results: int = 50,
        context_lines: int = 0,
    ) -> str:
        """Search for files by name or content.

        search_type: files | content
        file_pattern: glob filter e.g. '*.py', '*.js'
        context_lines: lines of context around content matches
        """
        err = _check_path(path)
        if err:
            return f"Error: {err}"
        # Safety floor: refuse to search inside credential/secret stores
        # (e.g. ~/.ssh) before any permission-mode logic runs.
        refusal = _refuse_sensitive_read("sassy_search_files", path)
        if refusal:
            return refusal
        max_results = min(max(max_results, 1), 500)
        results = []
        p = Path(path)
        flags = re.IGNORECASE if ignore_case else 0
        try:
            pat = re.compile(pattern, flags)
        except (re.error, TypeError) as e:
            return f"Error: invalid regular expression {pattern!r}: {e}"

        if search_type == "files":
            glob_pat = file_pattern or "*"
            for match in p.rglob(glob_pat):
                if pat.search(match.name):
                    results.append(str(match))
                    if len(results) >= max_results:
                        break
        else:
            glob_pat = file_pattern or "*"
            for fpath in p.rglob(glob_pat):
                if not fpath.is_file() or fpath.stat().st_size > 5_000_000:
                    continue
                # Safety floor: skip credential/secret material found under
                # the search root (e.g. ~/.aws/credentials inside a ~
                # search). The skip is audit-logged; it is not surfaced in
                # results so no existence signal leaks to the client.
                if _refuse_sensitive_read("sassy_search_files", str(fpath)):
                    continue
                try:
                    lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
                    for i, line in enumerate(lines):
                        if pat.search(line):
                            ctx_before = lines[max(0, i - context_lines) : i]
                            ctx_after = lines[i + 1 : i + 1 + context_lines]
                            match_str = f"{fpath}:{i + 1}: {line.strip()[:200]}"
                            if context_lines > 0:
                                ctx = "\n".join(
                                    [f"  {l.strip()[:200]}" for l in ctx_before]
                                    + [f"> {line.strip()[:200]}"]
                                    + [f"  {l.strip()[:200]}" for l in ctx_after]
                                )
                                match_str = f"{fpath}:{i + 1}\n{ctx}"
                            results.append(match_str)
                            if len(results) >= max_results:
                                return "\n".join(results)
                except Exception:
                    continue

        return "\n".join(results) if results else "No matches found"

    @server.tool()
    def sassy_move(source: str, destination: str) -> str:
        """Move or rename a file/directory.

        Blocks moves from/to protected paths and refuses to overwrite an
        existing destination without an explicit sassy_safe_delete first.
        Relocating credential/secret material is read-equivalent
        exfiltration, so sensitive sources are refused like content reads.
        """
        # Safety floor: the source is refused exactly like a content read —
        # moving bytes out of their controlled location is exfiltration.
        # Runs before any permission-mode / allowlist logic.
        refusal = _refuse_sensitive_read("sassy_move", source)
        if refusal:
            return refusal
        # ... and so is a directory that CONTAINS such material (~, /etc):
        # the denylist only matches a path or its descendants, so the walk
        # is what stops "relocate the ancestor, then read the copy".
        refusal = _refuse_sensitive_tree("sassy_move", source)
        if refusal:
            return refusal
        # A destination inside a credential store is a write there.
        dst_denied, dst_reason = is_sensitive_read_path(destination)
        if dst_denied:
            return f"Refused: destination is a sensitive path. {dst_reason}"
        for p in (source, destination):
            err = _check_path(p)
            if err:
                return f"Error: {err}"

        src = Path(source).absolute()
        dst = Path(destination).absolute()

        prot_src, reason_src = is_protected_path(src)
        if prot_src:
            _audit.log_intercept("sassy_move", "protected_source", f"{source} -> {destination}", [str(src)], [reason_src or ""])
            return f"Refused: source is protected ({reason_src})"
        prot_dst, reason_dst = is_protected_path(dst)
        if prot_dst:
            _audit.log_intercept("sassy_move", "protected_destination", f"{source} -> {destination}", [str(dst)], [reason_dst or ""])
            return f"Refused: destination is protected ({reason_dst})"

        # Refuse silent overwrite — destination must not exist.
        if dst.exists():
            return (
                f"Refused: destination {dst} already exists. "
                "Use sassy_safe_delete to stage the destination first, then retry."
            )

        try:
            shutil.move(source, destination)
            return f"Moved {source} -> {destination}"
        except (OSError, shutil.Error) as e:
            return f"Error moving: {e}"

    @server.tool()
    def sassy_copy(source: str, destination: str) -> str:
        """Copy a file or directory tree.

        Refuses protected src/dst and refuses to silently overwrite an
        existing destination (use sassy_safe_delete on the destination
        first if you really need to replace it). Copying credential/secret
        material is read-equivalent exfiltration, so sensitive sources
        are refused like content reads.
        """
        # Safety floor: the source is refused exactly like a content read —
        # copying bytes out of their controlled location is exfiltration.
        # Runs before any permission-mode / allowlist logic.
        refusal = _refuse_sensitive_read("sassy_copy", source)
        if refusal:
            return refusal
        # ... and so is a directory that CONTAINS such material (~, /etc):
        # the denylist only matches a path or its descendants, so the walk
        # is what stops "relocate the ancestor, then read the copy".
        refusal = _refuse_sensitive_tree("sassy_copy", source)
        if refusal:
            return refusal
        # A destination inside a credential store is a write there.
        dst_denied, dst_reason = is_sensitive_read_path(destination)
        if dst_denied:
            return f"Refused: destination is a sensitive path. {dst_reason}"
        for p in (source, destination):
            err = _check_path(p)
            if err:
                return f"Error: {err}"

        src = Path(source).absolute()
        dst = Path(destination).absolute()

        prot_src, reason_src = is_protected_path(src)
        if prot_src:
            _audit.log_intercept("sassy_copy", "protected_source", f"{source} -> {destination}", [str(src)], [reason_src or ""])
            return f"Refused: source is protected ({reason_src})"
        prot_dst, reason_dst = is_protected_path(dst)
        if prot_dst:
            _audit.log_intercept("sassy_copy", "protected_destination", f"{source} -> {destination}", [str(dst)], [reason_dst or ""])
            return f"Refused: destination is protected ({reason_dst})"

        if dst.exists():
            return (
                f"Refused: destination {dst} already exists. "
                "Use sassy_safe_delete to stage the destination first, then retry."
            )

        try:
            if src.is_dir():
                shutil.copytree(source, destination)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
            return f"Copied {source} -> {destination}"
        except (OSError, shutil.Error) as e:
            return f"Error copying: {e}"

    @server.tool()
    def sassy_file_info(path: str) -> str:
        """Get detailed file/directory metadata.

        Includes: size, timestamps, line count (text), sheet info (Excel).
        """
        # Safety floor: line counts / sheet metadata are derived from file
        # contents, so credential/secret stores are refused before touching
        # the file, regardless of permission mode.
        refusal = _refuse_sensitive_read("sassy_file_info", path)
        if refusal:
            return refusal
        err = _check_path(path)
        if err:
            return f"Error: {err}"
        p = Path(path)
        if not p.exists():
            return f"Error: {path} does not exist"
        stat = p.stat()
        info = {
            "path": str(p.resolve()),
            "type": "directory" if p.is_dir() else "file",
            "size_bytes": stat.st_size,
            "modified": stat.st_mtime,
            "created": stat.st_ctime,
        }
        if p.is_file():
            # Line count for text files
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    line_count = sum(1 for _ in f)
                info["line_count"] = line_count
                info["last_line"] = line_count - 1
            except Exception:
                pass
            # Excel sheet metadata
            suffix = p.suffix.lower()
            if suffix in (".xlsx", ".xls", ".xlsm"):
                try:
                    import openpyxl
                    wb = openpyxl.load_workbook(str(p), read_only=True)
                    info["sheets"] = [
                        {"name": ws.title, "rows": ws.max_row, "cols": ws.max_column}
                        for ws in wb.worksheets
                    ]
                    wb.close()
                except Exception:
                    info["sheets"] = "(openpyxl not available)"
        elif p.is_dir():
            try:
                items = list(p.iterdir())
                info["item_count"] = len(items)
                info["files"] = sum(1 for i in items if i.is_file())
                info["directories"] = sum(1 for i in items if i.is_dir())
            except PermissionError:
                info["item_count"] = "(access denied)"

        return json.dumps(info, indent=2)

    @server.tool()
    def sassy_mkdir(path: str) -> str:
        """Create a directory (and any missing parents).

        A write like any other: refused inside credential stores and
        protected roots (the SassyMCP source tree, the SassyMCP home).
        """
        err = _check_write_path(path)
        if err:
            return f"Error: {err}"
        p = Path(path)
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return f"Error creating {path}: {e}"
        return f"Created {p.resolve()}"
