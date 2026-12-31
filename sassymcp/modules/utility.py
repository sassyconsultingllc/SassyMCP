# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Utility - Environment variables, notifications, archives, diffs, HTTP requests.

Lightweight tools that fill gaps between the heavier modules.
No external dependencies beyond stdlib + httpx (optional).
"""

import asyncio
import difflib
import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

from sassymcp import _platform
from sassymcp.modules import audit as _audit
from sassymcp.modules.fileops import (
    _check_path,
    _check_write_path,
    _refuse_sensitive_tree,
)
from sassymcp.modules._security import (
    safe_async_client,
    safe_urlopen,
    is_sensitive_read_path,
    validate_url as _raw_validate_url,
)


def _validate_url(url: str, allow_private: bool = False) -> tuple[bool, str | None]:
    """validate_url that refuses instead of raising on an unencodable host
    (a DNS label over 63 characters makes the resolver raise UnicodeError)."""
    try:
        return _raw_validate_url(url, allow_private=allow_private)
    except (UnicodeError, ValueError) as e:
        return False, f"Blocked: invalid hostname in URL ({e})"


# ── Sensitive-read safety floor ─────────────────────────────────────
#
# is_sensitive_read_path() is the denylist for credential/secret material
# (~/.ssh, ~/.aws, SassyMCP tokens, /etc/shadow, browser login DBs, ...).
# It is a SAFETY FLOOR, not a permission rule: it runs before any
# permission-mode / allowlist logic and before the file is touched, so it
# holds in bypass, standard, and sandbox modes alike. Every tool below that
# surfaces file bytes to the MCP client calls _refuse_sensitive_read()
# first; the refusal is audit-logged and reaches the client as an error.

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


def _archive_source_error(tool_name: str, source: str) -> str | None:
    """Read-side checks for an archive source; error string or None.

    Same floor as the file tools: the source must pass the path policy and
    must not be, or contain, credential material. Packing ~/.ssh (or ~) into
    an archive is a read of every key in it, so it is refused, naming the
    first offending member.
    """
    refusal = _refuse_sensitive_read(tool_name, source)
    if refusal:
        return refusal
    err = _check_path(source)
    if err:
        return f"Error: {err}"
    return _refuse_sensitive_tree(tool_name, source)


def _extract_target_error(tool_name: str, destination: str, members) -> str | None:
    """Write-side checks for an extraction; error string or None.

    The destination and EVERY member's resolved target must pass the same
    write check sassy_write_file uses, and no member may escape the
    destination. Without the per-member check, extracting into ~ could
    create ~/.ssh/authorized_keys even though ~ itself is writable.
    """
    err = _check_write_path(destination)
    if err:
        return f"Error: {err}"
    dest_resolved = os.path.realpath(destination)
    for member in members:
        member_path = os.path.realpath(os.path.join(destination, member))
        # Compare with os.path.commonpath(), NOT a bare str.startswith():
        # a sibling-prefix collision (destination /tmp/x, member
        # ../xevil/pwned -> /tmp/xevil/pwned) passes a startswith check
        # while still escaping the destination.
        try:
            inside = os.path.commonpath([dest_resolved, member_path]) == dest_resolved
        except ValueError:
            inside = False  # e.g. different drive letters on Windows
        if not inside:
            return f"Zip-slip detected: {member} escapes destination"
        err = _check_write_path(member_path)
        if err:
            _audit.log_intercept(tool_name, "extract_member_refused",
                                 str(destination), [member_path], [err])
            return f"Refused: archive member {member!r} would be written to {member_path}: {err}"
    return None


# ── Environment variable guards ─────────────────────────────────────

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Names a tool caller must not be able to change in the server process:
# they select the code other tools execute (PATH, loader and interpreter
# hooks, the ssh command git runs), where SassyMCP keeps its state and
# policy, or the SSH target/credentials sassy_linux_exec connects with.
_ENV_SET_DENY_EXACT = frozenset({"PATH", "HOME"})
_ENV_SET_DENY_PREFIXES = ("SSH_", "GIT_SSH", "LD_", "DYLD_", "PYTHON", "SASSYMCP_")

_ENV_SECRET_SUBSTRINGS = ("token", "key", "secret", "password", "passwd",
                          "api", "credential")
# Short markers match whole underscore-separated words only, so PATH,
# AUTHOR or COMPATIBLE are not masked while GH_PAT / DB_PASS / X_AUTH are.
_ENV_SECRET_WORDS = frozenset({"pass", "pwd", "pat", "auth"})
_URL_USERINFO_RE = re.compile(r"(://[^/@\s:]*):[^/@\s]*@")


def _env_set_refusal(name: str) -> str | None:
    if not isinstance(name, str) or not _ENV_NAME_RE.match(name):
        return ("invalid environment variable name: use letters, digits and "
                "underscore, not starting with a digit")
    upper = name.upper()
    if upper in _ENV_SET_DENY_EXACT or upper.startswith(_ENV_SET_DENY_PREFIXES):
        return (f"refused: {name} controls what the server executes, where it "
                "keeps its state, or its SSH target, and cannot be changed by a "
                "tool call. Set it in the environment the server is started with.")
    return None


def _env_name_is_secret(name: str) -> bool:
    lowered = name.lower()
    if any(s in lowered for s in _ENV_SECRET_SUBSTRINGS):
        return True
    return any(w in _ENV_SECRET_WORDS for w in re.split(r"[^a-z0-9]+", lowered))


def _mask_env_value(name: str, val: str) -> tuple[str, bool]:
    """(display value, was_masked). Secret-looking names are masked whole;
    any other value only has `://user:password@` credentials blanked."""
    if _env_name_is_secret(name):
        return (val[:4] + "..." + val[-4:] if len(val) > 12 else "****"), True
    scrubbed = _URL_USERINFO_RE.sub(r"\1:****@", val)
    return scrubbed, scrubbed != val


_MAX_HTTP_BODY_BYTES = 5_000_000
_MAX_DIFF_BYTES = 5_000_000


def register(server):

    # ── Environment Variables ─────────────────────────────────────────

    @server.tool()
    def sassy_env_get(name: str) -> dict[str, Any]:
        """Get an environment variable value. Returns error if not set."""
        val = os.environ.get(name)
        if val is None:
            return {"error": f"'{name}' not set"}
        # Mask anything that looks like a token/key (show first 4 + last 4
        # chars), and credentials embedded in a URL value.
        shown, masked = _mask_env_value(name, val)
        if masked:
            return {"name": name, "value": shown, "note": "masked for security, full value available to tools"}
        return {"name": name, "value": val}

    @server.tool()
    def sassy_env_set(name: str, value: str) -> dict[str, Any]:
        """Set an environment variable for the current SassyMCP process.

        Persists for the lifetime of the server. Does NOT modify system env.
        For permanent changes, use the registry or system settings.

        Refused for names that steer what the server executes or where it
        keeps its state: PATH, HOME, SSH_*, GIT_SSH*, LD_*, DYLD_*, PYTHON*,
        SASSYMCP_*. Names must match [A-Za-z_][A-Za-z0-9_]*.
        """
        refusal = _env_set_refusal(name)
        if refusal:
            _audit.log_intercept("sassy_env_set", "env_set_refused",
                                 str(name), [str(name)], [refusal])
            return {"error": refusal}
        try:
            os.environ[name] = value
        except (ValueError, TypeError) as e:
            return {"error": f"could not set {name}: {e}"}
        return {"set": name, "scope": "process", "note": "Effective until server restart"}

    @server.tool()
    def sassy_env_list(filter_str: str = "") -> dict[str, Any]:
        """List environment variables. Optional filter by name substring.
        Sensitive values (tokens, keys, secrets) are masked."""
        results = {}
        for k, v in sorted(os.environ.items()):
            if filter_str and filter_str.lower() not in k.lower():
                continue
            shown, masked = _mask_env_value(k, v)
            if masked and _env_name_is_secret(k):
                results[k] = shown
            else:
                results[k] = shown[:200] + "..." if len(shown) > 200 else shown
        return {"count": len(results), "variables": results}

    # ── Windows Toast Notifications ───────────────────────────────────

    @server.tool()
    async def sassy_toast(title: str, message: str, duration: str = "short") -> dict[str, Any]:
        """Show a desktop notification. duration: short or long.

        Useful for alerting when a long-running task completes. Routed at the
        head: Windows toast (BurntToast -> .NET -> msg.exe), macOS osascript
        notification, Linux notify-send.
        """
        if duration not in ("short", "long"):
            duration = "short"

        # ── macOS / Linux native notifications ────────────────────────
        if not _platform.IS_WINDOWS:
            if _platform.IS_MACOS:
                # Pass title/message as AppleScript run-args so no escaping is
                # needed regardless of quotes/newlines in the content.
                argv = ["osascript",
                        "-e", "on run argv",
                        "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                        "-e", "end run",
                        message, title]
                method = "osascript"
            elif _platform.which("notify-send"):
                argv = ["notify-send",
                        "-u", "normal" if duration == "short" else "critical",
                        title, message]
                method = "notify-send"
            else:
                return {"status": "failed",
                                   "error": "No notifier found (install libnotify / notify-send)."}
            try:
                from sassymcp import _desktop
                proc = await asyncio.create_subprocess_exec(
                    # The user's own session, not the isolated desktop.
                    *argv, env=_desktop.host_env(), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
                if proc.returncode == 0:
                    return {"status": "sent", "method": method, "title": title}
                return {"status": "failed", "method": method,
                                   "error": stderr.decode("utf-8", errors="replace").strip()}
            except TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                return {"status": "failed", "method": method, "error": "timed out"}

        # ── Windows toast ─────────────────────────────────────────────
        # title/message reach PowerShell ONLY through environment variables,
        # never as script text. Quote-escaping them into the script is not
        # enough: PowerShell also treats U+2018/U+2019/U+201A/U+201B as single
        # quotes, so a title like "done’; calc; ’" ended the string and ran
        # code. A $env: read is a value, so its content is never parsed.
        import xml.sax.saxutils
        _xml_entities = {'"': "&quot;", "'": "&apos;"}
        toast_env = {
            **os.environ,
            "SASSYMCP_TOAST_TITLE": title,
            "SASSYMCP_TOAST_MESSAGE": message,
            "SASSYMCP_TOAST_TITLE_XML": xml.sax.saxutils.escape(title, _xml_entities),
            "SASSYMCP_TOAST_MESSAGE_XML": xml.sax.saxutils.escape(message, _xml_entities),
        }

        # Try BurntToast first (most capable)
        ps_bt = "New-BurntToastNotification -Text $env:SASSYMCP_TOAST_TITLE, $env:SASSYMCP_TOAST_MESSAGE"
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-Command", ps_bt, env=toast_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            if proc.returncode == 0:
                return {"status": "sent", "method": "BurntToast", "title": title}
        except TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass

        # Fallback: PowerShell .NET toast.
        # (A `dur_ms` millisecond value was computed here and never used — the
        # toast XML takes the "short"/"long" keyword in its duration attribute,
        # which `duration` already supplies. Dead assignment removed.)
        ps_net = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null; "
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType=WindowsRuntime] | Out-Null; "
            # `duration` is pinned to "short"/"long" above, so it is safe inline;
            # the XML-escaped text is concatenated from $env:, not spliced in.
            f"$xml = '<toast duration=\"{duration}\"><visual><binding template=\"ToastGeneric\"><text>' + "
            "$env:SASSYMCP_TOAST_TITLE_XML + '</text><text>' + $env:SASSYMCP_TOAST_MESSAGE_XML + "
            "'</text></binding></visual></toast>'; "
            "$xdoc = [Windows.Data.Xml.Dom.XmlDocument]::new(); $xdoc.LoadXml($xml); "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xdoc); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('SassyMCP').Show($toast)"
        )
        proc2 = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-Command", ps_net, env=toast_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            _, _stderr2 = await asyncio.wait_for(proc2.communicate(), timeout=10)
            if proc2.returncode == 0:
                return {"status": "sent", "method": ".NET Toast", "title": title}
        except TimeoutError:
            try:
                proc2.kill()
                await proc2.wait()
            except Exception:
                pass

        # Last resort: msg.exe to console
        proc3 = await asyncio.create_subprocess_exec(
            "msg.exe", "*", f"{title}: {message}", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(proc3.communicate(), timeout=5)
            return {"status": "sent", "method": "msg.exe", "title": title}
        except TimeoutError:
            try:
                proc3.kill()
                await proc3.wait()
            except Exception:
                pass
            return {"status": "failed", "error": "All notification methods failed"}

    # ── Archive Operations ────────────────────────────────────────────

    @server.tool()
    def sassy_zip(source: str, output: str = "", compression: str = "deflated") -> dict[str, Any]:
        """Create a zip archive from a file or directory.

        source: path to file or directory to zip
        output: output zip path (defaults to source + .zip)
        compression: deflated (default), stored (no compression), bzip2, lzma

        Archiving is a read of every file packed, so the source gets the
        same checks as the file tools: a source that is, or contains,
        credential material on the sensitive-read denylist (SSH keys,
        credential stores, ...) is refused, naming the first such member.
        The output path gets the same write check as sassy_write_file.
        """
        err = _archive_source_error("sassy_zip", source)
        if err:
            return {"error": err}
        p = Path(source)
        if not p.exists():
            return {"error": f"{source} does not exist"}

        if not output:
            output = str(p.with_suffix(".zip")) if p.is_file() else str(p) + ".zip"
        err = _check_write_path(output)
        if err:
            return {"error": f"Error: {err}"}

        comp_map = {
            "deflated": zipfile.ZIP_DEFLATED,
            "stored": zipfile.ZIP_STORED,
            "bzip2": zipfile.ZIP_BZIP2,
            "lzma": zipfile.ZIP_LZMA,
        }
        comp = comp_map.get(compression, zipfile.ZIP_DEFLATED)

        count = 0
        total_size = 0
        try:
            with zipfile.ZipFile(output, "w", compression=comp) as zf:
                if p.is_file():
                    zf.write(p, p.name)
                    count = 1
                    total_size = p.stat().st_size
                else:
                    out_real = os.path.realpath(output)
                    for root, dirs, files in os.walk(p):
                        for f in files:
                            fp = Path(root) / f
                            if os.path.realpath(fp) == out_real:
                                continue  # the archive itself, when written inside source
                            arcname = fp.relative_to(p)
                            zf.write(fp, arcname)
                            count += 1
                            total_size += fp.stat().st_size
        except OSError as e:
            return {"error": f"could not create {output}: {e}"}

        zip_size = Path(output).stat().st_size
        ratio = round((1 - zip_size / max(total_size, 1)) * 100, 1)
        result: dict[str, Any] = {
            "created": output,
            "files": count,
            "original_bytes": total_size,
            "zip_bytes": zip_size,
            "compression_ratio": f"{ratio}%",
        }
        return result

    @server.tool()
    def sassy_unzip(archive: str, destination: str = "", password: str = "") -> dict[str, Any]:
        """Extract a zip archive.

        archive: path to .zip file
        destination: extract to this directory (defaults to archive parent)
        password: for encrypted zips

        Extraction is a write: the destination and every member's target get
        the same check as sassy_write_file, so nothing can be unpacked into
        a credential store (~/.ssh, ...) or a protected root (the SassyMCP
        home and source tree).
        """
        err = _refuse_sensitive_read("sassy_unzip", archive) or _check_path(archive)
        if err:
            return {"error": err}
        p = Path(archive)
        if not p.exists():
            return {"error": f"{archive} does not exist"}

        if not destination:
            destination = str(p.parent / p.stem)

        try:
            pwd = password.encode() if password else None
            with zipfile.ZipFile(p, "r") as zf:
                # Zip-slip + write-policy check on every entry BEFORE any
                # byte is extracted.
                err = _extract_target_error("sassy_unzip", destination, zf.namelist())
                if err:
                    return {"error": err}
                zf.extractall(destination, pwd=pwd)
                names = zf.namelist()
            return {
                "extracted_to": destination,
                "files": len(names),
                "sample": names[:20],
            }
        except Exception as e:
            return {"error": str(e)}

    @server.tool()
    def sassy_tar(source: str, output: str = "", compress: str = "gz") -> dict[str, Any]:
        """Create a tar archive. compress: gz, bz2, xz, or none.

        Same checks as sassy_zip: a source that is, or contains, credential
        material on the sensitive-read denylist is refused (naming the first
        such member), and the output path gets the write check.
        """
        import tarfile

        err = _archive_source_error("sassy_tar", source)
        if err:
            return {"error": err}
        p = Path(source)
        if not p.exists():
            return {"error": f"{source} does not exist"}

        ext_map = {"gz": ".tar.gz", "bz2": ".tar.bz2", "xz": ".tar.xz", "none": ".tar"}
        mode_map = {"gz": "w:gz", "bz2": "w:bz2", "xz": "w:xz", "none": "w"}

        if compress not in ext_map:
            return {"error": f"Unknown compression: {compress}. Use: gz, bz2, xz, none"}

        if not output:
            output = str(p) + ext_map[compress]
        err = _check_write_path(output)
        if err:
            return {"error": f"Error: {err}"}

        # count is files only, directories excluded.
        member_paths: list[str] = []
        if p.is_dir():
            for root, _dirs, files in os.walk(p):
                for f in files:
                    member_paths.append(str(Path(root) / f))
        else:
            member_paths = [str(p)]
        count = len(member_paths)

        out_real = os.path.realpath(output)
        try:
            with tarfile.open(output, mode_map[compress]) as tf:
                # Skip the archive itself when it is written inside source.
                tf.add(p, arcname=p.name,
                       filter=lambda ti, _src=p: None
                       if os.path.realpath(_src.parent / ti.name) == out_real else ti)
        except OSError as e:
            return {"error": f"could not create {output}: {e}"}

        result: dict[str, Any] = {
            "created": output,
            "files": count,
            "size_bytes": Path(output).stat().st_size,
        }
        return result

    @server.tool()
    def sassy_untar(archive: str, destination: str = "") -> dict[str, Any]:
        """Extract a tar/tar.gz/tar.bz2/tar.xz archive.

        Same write checks as sassy_unzip: the destination and every member's
        target must be writable under the file-tool policy.
        """
        import tarfile

        err = _refuse_sensitive_read("sassy_untar", archive) or _check_path(archive)
        if err:
            return {"error": err}
        p = Path(archive)
        if not p.exists():
            return {"error": f"{archive} does not exist"}

        if not destination:
            destination = str(p.parent / p.stem.replace(".tar", ""))

        try:
            with tarfile.open(p, "r:*") as tf:
                err = _extract_target_error("sassy_untar", destination, tf.getnames())
                if err:
                    return {"error": err}
                tf.extractall(destination, filter="data")
                names = tf.getnames()
            return {
                "extracted_to": destination,
                "files": len(names),
                "sample": names[:20],
            }
        except Exception as e:
            return {"error": str(e)}

    # ── File Diff ─────────────────────────────────────────────────────

    @server.tool()
    def sassy_diff(path_a: str, path_b: str, context_lines: int = 3) -> dict[str, Any]:
        """Compare two files and return a unified diff.

        context_lines: number of surrounding lines to show (default 3).
        Returns the diff text plus stats (added, removed, changed lines).
        """
        # Safety floor: refuse credential/secret material before touching
        # either file, regardless of permission mode.
        for _which, _pth in (("path_a", path_a), ("path_b", path_b)):
            _refusal = _refuse_sensitive_read("sassy_diff", _pth)
            if _refusal:
                return {"error": _refusal}
            _err = _check_path(_pth)
            if _err:
                return {"error": f"Error: {_err}"}
        pa, pb = Path(path_a), Path(path_b)
        if not pa.exists():
            return {"error": f"{path_a} does not exist"}
        if not pb.exists():
            return {"error": f"{path_b} does not exist"}
        for _pth, _p in ((path_a, pa), (path_b, pb)):
            # Regular files only (a FIFO blocks, /dev/zero never ends), and
            # bounded: difflib is quadratic and both files are held in memory.
            if not _p.is_file():
                return {"error": f"{_pth} is not a regular file"}
            if _p.stat().st_size > _MAX_DIFF_BYTES:
                return {"error": f"{_pth} is larger than the {_MAX_DIFF_BYTES}-byte diff limit"}

        try:
            lines_a = pa.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            lines_b = pb.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        except Exception as e:
            return {"error": str(e)}

        diff = list(difflib.unified_diff(
            lines_a, lines_b,
            fromfile=path_a, tofile=path_b,
            n=context_lines,
        ))

        added = sum(1 for l in diff if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in diff if l.startswith("-") and not l.startswith("---"))

        diff_text = "".join(diff)
        if len(diff_text) > 20000:
            diff_text = diff_text[:20000] + "\n...(truncated)"

        return {
            "files": [path_a, path_b],
            "identical": len(diff) == 0,
            "lines_added": added,
            "lines_removed": removed,
            "diff": diff_text if diff else "(files are identical)",
        }

    # ── HTTP Requests ─────────────────────────────────────────────────

    @server.tool()
    async def sassy_http(url: str, method: str = "GET", headers: str = "", body: str = "", timeout_seconds: int = 15, allow_mutating: bool = False) -> dict[str, Any]:
        """Make an HTTP request. Lightweight alternative to web_inspector for quick API calls.

        method: GET, HEAD, OPTIONS, POST, PUT, PATCH, DELETE
        headers: JSON object of headers, e.g. {"Authorization": "Bearer xxx"}
        body: request body (string or JSON)
        allow_mutating: required True for state-changing verbs (POST, PUT,
          PATCH, DELETE). The MCP tool surface is reachable by an LLM that
          may be partially adversarial; gating mutating verbs behind an
          explicit flag stops an "innocent fetch" prompt from being steered
          into a DELETE against an internal service.
        """
        ok, err = _validate_url(url)
        if not ok:
            return {"error": err}

        method_upper = method.upper().strip()
        _READ_VERBS = {"GET", "HEAD", "OPTIONS"}
        _ALL_VERBS = _READ_VERBS | {"POST", "PUT", "PATCH", "DELETE"}
        if method_upper not in _ALL_VERBS:
            return {"error": f"Unsupported HTTP method: {method!r}"}
        if method_upper not in _READ_VERBS and not allow_mutating:
            return {
                "error": (
                    f"{method_upper} requires allow_mutating=True. Read-only "
                    "verbs (GET / HEAD / OPTIONS) run without the flag."
                ),
                "method": method_upper,
            }

        try:
            import httpx  # noqa: F401 - availability probe; client comes from safe_async_client
        except ImportError:
            # Fallback to urllib
            import urllib.error
            import urllib.request
            try:
                hdrs = json.loads(headers) if headers else {}
                req = urllib.request.Request(url, method=method.upper())
                for k, v in hdrs.items():
                    req.add_header(k, v)
                data = body.encode("utf-8") if body else None

                # urllib is fully blocking and this tool is `async def`, so calling
                # it inline would stall the event loop for the whole request —
                # wedging every other session for up to `timeout_seconds`. Do the
                # connect AND the read on a worker thread.
                def _blocking_fetch() -> dict:
                    with safe_urlopen(req, data=data, timeout=timeout_seconds) as resp:
                        return {
                            "status": resp.status,
                            "headers": dict(resp.headers),
                            # Bounded read: the body is cut to 10000 chars
                            # anyway, never pull an endless stream into memory.
                            "body": resp.read(_MAX_HTTP_BODY_BYTES).decode("utf-8", errors="replace")[:10000],
                            "method": method.upper(),
                            "url": url,
                        }

                return await asyncio.to_thread(_blocking_fetch)
            except urllib.error.HTTPError as e:
                return {"status": e.code, "error": e.reason, "body": e.read(_MAX_HTTP_BODY_BYTES).decode("utf-8", errors="replace")[:5000]}
            except Exception as e:
                return {"error": str(e)}

        try:
            hdrs = json.loads(headers) if headers else {}
            async with safe_async_client(timeout=timeout_seconds, follow_redirects=True) as client:
                # Stream with a byte cap: client.request() would buffer the
                # whole body, so a multi-GB or endless response exhausted
                # memory before the 10000-char cut below ever applied.
                async with client.stream(
                    method.upper(), url,
                    headers=hdrs,
                    content=body.encode("utf-8") if body else None,
                ) as resp:
                    raw = bytearray()
                    truncated = False
                    async for chunk in resp.aiter_bytes():
                        room = _MAX_HTTP_BODY_BYTES - len(raw)
                        if len(chunk) > room:
                            raw += chunk[:room]
                            truncated = True
                            break
                        raw += chunk
            text = bytes(raw).decode(resp.encoding or "utf-8", errors="replace")
            # Try to parse response as JSON for cleaner output
            try:
                if truncated:
                    raise ValueError("truncated body")
                resp_body = json.loads(text)
            except Exception:
                resp_body = text[:10000]

            result = {
                "status": resp.status_code,
                "headers": dict(resp.headers),
                "body": resp_body,
                "method": method.upper(),
                "url": url,
            }
            if truncated:
                result["truncated"] = f"body exceeded {_MAX_HTTP_BODY_BYTES} bytes; the rest was not downloaded"
            return json.loads(json.dumps(result, default=str))
        except Exception as e:
            return {"error": str(e)}

    @server.tool()
    async def sassy_http_ping(urls: str) -> dict[str, Any]:
        """Quick health check on multiple URLs. Returns status code and response time for each.

        urls: comma-separated list of URLs to check.
        """
        import time as _time
        url_list = [u.strip() for u in urls.split(",") if u.strip()]
        results = []

        try:
            import httpx  # noqa: F401 - availability probe; client comes from safe_async_client
            async with safe_async_client(timeout=5, follow_redirects=True) as client:
                for url in url_list:
                    ok, err = _validate_url(url)
                    if not ok:
                        results.append({"url": url, "status": "blocked", "error": err})
                        continue
                    try:
                        start = _time.monotonic()
                        resp = await client.head(url)
                        elapsed = round((_time.monotonic() - start) * 1000)
                        results.append({"url": url, "status": resp.status_code, "ms": elapsed})
                    except Exception as e:
                        results.append({"url": url, "status": "error", "error": str(e)})
        except ImportError:
            import urllib.request
            for url in url_list:
                ok, err = _validate_url(url)
                if not ok:
                    results.append({"url": url, "status": "blocked", "error": err})
                    continue
                try:
                    start = _time.monotonic()
                    req = urllib.request.Request(url, method="HEAD")
                    # Blocking urlopen inside an async tool, and inside a loop:
                    # without the thread hop a list of N unreachable hosts would
                    # freeze the whole server for N x 5s.
                    resp = await asyncio.to_thread(safe_urlopen, req, timeout=5)
                    elapsed = round((_time.monotonic() - start) * 1000)
                    results.append({"url": url, "status": resp.status, "ms": elapsed})
                except Exception as e:
                    results.append({"url": url, "status": "error", "error": str(e)})

        return {"results": results, "count": len(results)}
