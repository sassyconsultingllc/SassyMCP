# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""SassyMCP Security — Input validation for paths, commands, and network targets.

Enforces:
- allowedDirectories: restrict file operations to specific directories
- blockedCommands: prevent execution of dangerous shell commands
- SSRF protection: block requests to private/internal IPs
- ADB device validation
- Registry path restrictions

All checks return (ok: bool, error: str | None).
On failure, the tool should return the error message and NOT proceed.
"""

import ipaddress
import logging
import os
import re
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger("sassymcp.security")


def _get_config_value(key: str, default=None):
    """Lazy-load a runtime config value."""
    try:
        from sassymcp.modules.runtime_config import get
        return get(key, default)
    except Exception:
        return default


# ── Path Validation ──────────────────────────────────────────────────

def validate_path(path: str) -> tuple[bool, str | None]:
    """Check if a path is within allowedDirectories.

    If allowedDirectories is empty or not configured, all paths are allowed
    (backwards compatible). When configured, paths must resolve to within
    one of the allowed directories.
    """
    allowed = _get_config_value("allowedDirectories", [])
    if not allowed:
        return True, None

    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError) as e:
        return False, f"Invalid path: {e}"

    for allowed_dir in allowed:
        try:
            allowed_resolved = Path(allowed_dir).resolve()
            if resolved == allowed_resolved or allowed_resolved in resolved.parents:
                return True, None
        except (OSError, ValueError):
            continue

    return False, f"Path '{path}' is outside allowed directories: {allowed}"


# ── Command Validation ───────────────────────────────────────────────

# Always blocked regardless of config — these are never safe to run from an
# MCP tool. Multi-token entries (with spaces/slashes) match as substrings;
# single-word entries are matched with word boundaries via the regex map
# below so PowerShell verbs like `Format-Table` / `-Format` don't trip
# `format`, and `Restart-Service` doesn't trip `restart` (if added later).
_HARDCODED_BLOCKS = {
    "format", "diskpart", "cipher /w",
    "rm -rf /", "rm -rf /*", "dd if=/dev/zero",
    "mkfs", ":(){ :|:& };:",
    "shutdown", "reboot", "halt", "init 0", "init 6",
}

# Single-word entries that must match a STANDALONE token, not a substring.
# Lower-case; matched against the lowered command. Entries containing
# whitespace, slashes, or punctuation fall through to substring matching
# (multi-token patterns are unambiguous and don't need boundary protection).
_WORD_MATCH_BLOCKS: frozenset[str] = frozenset({
    "format", "diskpart", "mkfs", "shutdown", "reboot", "halt",
})
# Compiled lookup so we can do the boundary scan once per blocked needle.
# Boundary is "not preceded/followed by a word character" — Format-Table
# has `-` between `Format` and `Table` which IS a word boundary in the
# regex sense, so we additionally require that the match is NOT followed
# by `-` (PowerShell verb-Noun) and NOT preceded by `-` (CLI flag).
_WORD_BOUNDARY_CACHE: dict[str, "re.Pattern"] = {}


def _word_boundary_pattern(needle: str):
    """Cached compile of a 'standalone token' regex for `needle`.

    Matches `needle` only when:
      - it sits at a word boundary on both sides, AND
      - it is not immediately preceded by `-` (would be a CLI flag like
        `-Format`), AND
      - it is not immediately followed by `-` (would be a PowerShell verb
        like `Format-Table` / `Reboot-Server`).
    """
    pat = _WORD_BOUNDARY_CACHE.get(needle)
    if pat is None:
        pat = re.compile(rf"(?<![-\w]){re.escape(needle)}(?![-\w])", re.IGNORECASE)
        _WORD_BOUNDARY_CACHE[needle] = pat
    return pat


# ── SSH local-execution option guard ─────────────────────────────────
#
# OpenSSH runs the VALUE of a handful of options on the LOCAL machine,
# through the local shell, while setting up a connection. They turn a
# benign-looking `ssh user@host` into an arbitrary local command runner.
#
# This is a complete bypass of every other gate in this module, because:
#   - the payload lives inside a quoted option value, and
#     validate_command_tiered() downgrades block-list hits inside string
#     literals to "low" — which sassy_shell logs and then RUNS; and
#   - detect_delete_intent() only recurses into the shells listed in
#     _WRAPPER_CMDS, and `ssh` is not one of them, so nothing inside the
#     option value is ever scanned at all.
#
# Net effect before this guard: `ssh -o ProxyCommand="rm -rf /" u@h`
# passed the interceptor as a clean command and executed. Reported as
# RCE against the sassy_shell gate, 2026-09-19.
#
# ProxyJump (-J host) is the safe replacement for jump hosts — ssh wires
# the hop internally and spawns no shell — so the refusal below always
# has somewhere to send the caller.

_SSH_BINARIES = frozenset({
    "ssh", "scp", "sftp", "slogin", "sshpass", "autossh", "ssh-copy-id",
    # PuTTY family — first-class SSH client on Windows (sassy_linux_exec,
    # setup wizard). -proxycmd is the local-exec sibling of OpenSSH
    # ProxyCommand; omitting these binaries left the same RCE class open
    # on the default Windows path.
    "plink", "pscp", "psftp", "putty",
})

# Options whose value ssh executes locally. PermitLocalCommand is the
# switch that arms LocalCommand; it is useless on its own but always part
# of that chain, so refusing it keeps the diagnostic honest.
_SSH_EXEC_OPTIONS = frozenset({
    "proxycommand", "localcommand", "permitlocalcommand", "knownhostscommand",
})

# Accepts every spelling ssh does: `-o Name=v`, `-oName=v`, `-o "Name v"`.
_SSH_EXEC_OPTION_RE = re.compile(
    r"-o\s*[\"']?\s*(" + "|".join(sorted(_SSH_EXEC_OPTIONS)) + r")\b",
    re.IGNORECASE,
)

# Command substitution in the -o OPTION-NAME position:
#   `ssh -o `echo ProxyCommand=id` u@h`
#   `ssh -o $(echo ProxyCommand=id) u@h`
# The substitution is executed by the CALLER's shell before ssh ever parses
# its options, so the guard can never see the option name the attacker
# produced (e.g. ProxyCommand=...) — refusing the pattern itself is the
# only static fix. Legitimate -o spellings never need substitution:
# option names are static words, so this has no effect on real workflows.
#
# This is deliberately NARROWER than "any substitution in an ssh command":
# `ssh user@host "echo $(hostname)"` must keep working, so substitution
# anywhere except the -o option-name position is untouched. Known residual
# false-positive shape: `-o` inside the REMOTE command colliding with the
# pattern, e.g. `ssh u@h 'grep -o "$(cmd)" f'` — refused with a clear
# diagnostic; erring toward refusal is the right default for a local-RCE
# shape.
_SSH_SUBST_OPTION_RE = re.compile(r"-o\s*[\"']?\s*(?:`|\$\()")

# PuTTY: `plink -proxycmd <local command>` (also -ProxyCmd). The value is
# executed on the local host before any remote connection — identical class
# to OpenSSH ProxyCommand. Glued forms (`-proxycmdcalc`) are not valid
# PuTTY syntax; require a delimiter so we do not false-positive on an
# unrelated flag prefix.
_PLINK_PROXYCMD_RE = re.compile(
    r"(?:^|[\s\"'])-proxycmd(?:\s+|=)",
    re.IGNORECASE,
)

# `-F path` / `-Fpath` and `-o Include=path` both pull in a client config
# that can itself carry ProxyCommand — the same RCE, one hop removed.
# Refused only when the file is outside the user's own ~/.ssh, so real
# multi-config workflows (`ssh -F ~/.ssh/config.work`) keep working.
#
# -F is deliberately CASE-SENSITIVE: lowercase `-f` is "go to background",
# an ordinary flag whose next token is the destination, not a config file.
# Matching it case-insensitively would refuse every `ssh -f user@host cmd`.
_SSH_CONFIG_FLAG_RE = re.compile(r"(?:^|\s)-F\s*([^\s\"';|&]+)")
_SSH_INCLUDE_OPT_RE = re.compile(
    r"-o\s*[\"']?\s*include\s*[=\s]\s*([^\s\"';|&]+)",
    re.IGNORECASE,
)

# A bare `ssh` token, not `sshd` and not a substring of some other word.
# The boundary class includes the backtick: on POSIX, `` `ssh -o
# ProxyCommand=... u@h` `` is command substitution, so a backtick-wrapped
# invocation still runs the payload locally (F1, 2026-09-21).
_SSH_BINARY_RE = re.compile(
    r"(?:^|[\s\"'/\\=(;|&`])(" + "|".join(sorted(_SSH_BINARIES)) + r")(?:\.exe)?\b",
    re.IGNORECASE,
)


_IS_WINDOWS = os.name == "nt"


def _is_trusted_ssh_config(path: str) -> bool:
    """True when `path` resolves inside the user's own ~/.ssh directory.

    Expands %VARS%/$VARS and `~` first so `%USERPROFILE%\\.ssh\\config` and
    `$HOME/.ssh/config` are recognised, and resolves so that
    `~/.ssh/../../tmp/evil` cannot pose as trusted.
    """
    # A variable or substitution in the path is expanded by the CALLER's
    # shell, whose environment this process cannot see: `~/.ssh/$X` with
    # X=../../tmp/evil looks trusted here and is not. Only the home-dir
    # prefixes below are resolvable statically; anything else dynamic is
    # untrusted.
    for prefix in ("${HOME}", "$HOME", "%USERPROFILE%", "$env:USERPROFILE"):
        if path[: len(prefix)].lower() == prefix.lower():
            path = str(Path.home()) + path[len(prefix):]
            break
    if any(ch in path for ch in "$`%"):
        return False
    try:
        if _IS_WINDOWS:
            path = path.replace("\\", "/")
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = Path.cwd() / p
        p = p.resolve(strict=False)
        ssh_dir = (Path.home() / ".ssh").resolve(strict=False)
    except (OSError, ValueError):
        return False
    return p == ssh_dir or ssh_dir in p.parents


# ── argv-level layer (2026-12-20) ────────────────────────────────────
#
# The regexes above match the RAW text, so any shell spelling that splits
# the option name survives them while the shell glues it back together:
#   ssh -o Proxy""Command=calc u@h        (empty quotes)
#   ssh -o 'Proxy'Command=calc u@h        (adjacent quoted segment)
#   ssh -o Proxy\Command=calc u@h         (backslash escape)
#   ssh -o Proxy`Command=calc u@h         (PowerShell escape)
#   ssh -o Proxy^Command=calc u@h         (cmd.exe escape)
#   ssh -o $X=calc u@h / -o${IFS}Proxy... (variable in the name position)
#   ssh -vo ProxyCommand=calc u@h         (bundled short flags)
#   ssh -F "/tmp/evil" / -vF /tmp/evil    (quoted / bundled config path)
# The layer below dequotes the command the way a shell does, walks each
# ssh-family argv with that client's real getopt table, and judges the
# option VALUE the client will actually receive.

# Local-exec / local-load options beyond _SSH_EXEC_OPTIONS:
#   PKCS11Provider / SecurityKeyProvider dlopen() a local library;
#   XAuthLocation is the xauth binary ssh runs for X11 forwarding.
_SSH_ARGV_EXEC_OPTIONS = _SSH_EXEC_OPTIONS | frozenset({
    "pkcs11provider", "securitykeyprovider", "xauthlocation",
})

# getopt tables (OpenSSH 10.x). Flags not listed in either set end the
# cluster: the client would reject them, so nothing after can matter.
_SSH_GETOPT = {
    "ssh": ("1246afgknqstvxyACGKMNTVXY", "BDEFIJLOPQRSWbceilmopw"),
    "scp": ("346ABCOTpqrsv", "DFJPSXcilo"),
    "sftp": ("46ACNafpqrv", "BDFJPRSXbcilos"),
}

# Environment variables naming a program/library the client runs locally.
_SSH_ENV_EXEC_RE = re.compile(r"\b(?:SSH_ASKPASS|SSH_SK_PROVIDER)\s*=", re.IGNORECASE)

_SHELL_SEPARATORS = frozenset({";", "|", "&", "(", ")", "\n"})
_DYNAMIC_CHARS = "$`%"


def _shell_words(command: str, backslash_escapes: bool = True) -> list[tuple[str, bool]]:
    """Split like a POSIX shell / cmd.exe would, removing quoting.

    Returns (word, was_quoted) pairs. Separators come back as their own
    words. `$`, backtick and `%` are KEPT so callers can see that a word
    is built dynamically. `^` outside quotes is a cmd.exe escape and is
    dropped. With backslash_escapes=False, `\\` is literal, as it is in
    cmd.exe and PowerShell (`C:\\Windows\\...\\ssh.exe`). Never raises:
    unbalanced quotes run to end of input.
    """
    words: list[tuple[str, bool]] = []
    buf: list[str] = []
    quoted = False
    in_word = False
    quote = ""
    i, n = 0, len(command)

    def flush() -> None:
        nonlocal buf, quoted, in_word
        if in_word:
            words.append(("".join(buf), quoted))
        buf, quoted, in_word = [], False, False

    while i < n:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
            else:
                buf.append(c)
        elif quote == '"':
            if c == '"':
                quote = ""
            elif c == "\\" and backslash_escapes and i + 1 < n and command[i + 1] in '"\\$`':
                i += 1
                buf.append(command[i])
            else:
                buf.append(c)
        elif c in "'\"":
            quote, quoted, in_word = c, True, True
        elif (c == "\\" and backslash_escapes) or c == "^":
            in_word = True
            if i + 1 < n:
                i += 1
                buf.append(command[i])
        elif c.isspace() and c != "\n":
            flush()
        elif c in _SHELL_SEPARATORS:
            flush()
            words.append((c, False))
        else:
            in_word = True
            buf.append(c)
        i += 1
    flush()
    return words


def _ssh_basename(word: str) -> str:
    base = word.lstrip("`$(").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base.removesuffix(".exe")


def _ssh_family(word: str) -> str | None:
    """Return the getopt-table key for an ssh-family binary word, else None."""
    base = _ssh_basename(word)
    if base not in _SSH_BINARIES:
        return None
    return base if base in _SSH_GETOPT else "ssh"


def _judge_ssh_value(
    flag: str, value: str, following: str, skip_paths: bool = False,
) -> tuple[bool, str, str]:
    """Judge the argument the client will receive for -o / -F / -I.

    skip_paths: leave -F / Include paths to the other reading (see
    _detect_ssh_exec_argv).
    """
    if flag == "F":
        if not skip_paths and not _is_trusted_ssh_config(value):
            return True, "ssh-exec-option:config-file", (
                f"ssh would load client config from '{value}', which is "
                f"outside {Path.home() / '.ssh'} and can set ProxyCommand"
            )
        return False, "", ""
    if flag == "I":
        return True, "ssh-exec-option:pkcs11provider", (
            "ssh -I loads a PKCS#11 provider library into the local process; "
            "set PKCS11Provider in ~/.ssh/config instead"
        )
    # flag == "o": ssh splits name from value at the first '=' or whitespace.
    raw = value.strip()
    name = re.split(r"[=\s]", raw, maxsplit=1)[0]
    if any(ch in name for ch in _DYNAMIC_CHARS):
        return True, "ssh-exec-option:substitution", (
            "ssh -o option name is built from a variable or substitution the "
            "local shell expands before ssh parses it, so the resulting option "
            "(e.g. ProxyCommand) is invisible to this guard. Spell option "
            "names literally."
        )
    lname = name.lower()
    if lname in _SSH_ARGV_EXEC_OPTIONS:
        return True, f"ssh-exec-option:{lname}", (
            f"ssh option '{name}' runs or loads its value on the local machine, "
            "and that value is invisible to the command interceptor"
        )
    if lname == "include":
        rest = raw[len(name):].lstrip(" \t=")
        target = rest or following
        if not skip_paths and not _is_trusted_ssh_config(target):
            return True, "ssh-exec-option:config-file", (
                f"ssh would load client config from '{target}', which is "
                f"outside {Path.home() / '.ssh'} and can set ProxyCommand"
            )
    return False, "", ""


def _walk_ssh_argv(
    words: list[str], start: int, family: str, skip_paths: bool = False,
) -> tuple[bool, str, str]:
    """Walk one client's argv the way its getopt does."""
    noarg, witharg = _SSH_GETOPT[family]
    j, n = start, len(words)
    seen_dest = False
    while j < n:
        w = words[j]
        if w in _SHELL_SEPARATORS or w == "--":
            break
        if w.startswith("-") and len(w) > 1:
            k = 1
            while k < len(w):
                c = w[k]
                if c in witharg:
                    value = w[k + 1:]
                    if not value:
                        j += 1
                        value = words[j] if j < n else ""
                    following = words[j + 1] if j + 1 < n else ""
                    if c in "oFI" and (family == "ssh" or c != "I"):
                        hit = _judge_ssh_value(c, value, following, skip_paths)
                        if hit[0]:
                            return hit
                    break
                if c not in noarg:
                    break
                k += 1
            j += 1
            continue
        # ssh restarts getopt once after the destination (`ssh host -o X`)
        # and stops at the first non-option after that: the remote command.
        if family == "ssh":
            if seen_dest:
                break
            seen_dest = True
        j += 1
    return False, "", ""


def _detect_ssh_exec_argv(command: str, depth: int = 0) -> tuple[bool, str, str]:
    # Judge both readings of `\\`: POSIX escape and Windows path separator.
    hit = _detect_ssh_exec_argv_once(command, depth, True)
    if "\\" not in command:
        return hit
    literal = _detect_ssh_exec_argv_once(command, depth, False)
    if hit[0] and os.name == "nt" and hit[1] == "ssh-exec-option:config-file" and not literal[0]:
        # On Windows the shells SassyMCP drives (PowerShell, cmd) keep `\`
        # literal, so `ssh -F C:\Users\me\.ssh\config` names the user's own
        # config. The POSIX reading strips the separators and sees an
        # untrusted relative path; only the config-file verdict is relaxed,
        # and only when the literal reading finds nothing at all.
        return literal
    return hit if hit[0] else literal


def _detect_ssh_exec_argv_once(
    command: str, depth: int, backslash_escapes: bool,
) -> tuple[bool, str, str]:
    pairs = _shell_words(command, backslash_escapes)
    # On Windows, a backslash in a path is a separator for cmd.exe and
    # PowerShell, so `-F C:/Users/me/.ssh/config` spelled with backslashes
    # must be judged by the Windows
    # reading alone (the POSIX reading strips it to `C:Usersme.sshconfig`).
    # A POSIX-reading path that collapses to a `..` segment is still
    # judged, so backslash-dot escape tricks under Git Bash stay refused.
    posix_on_windows = _IS_WINDOWS and backslash_escapes and "\\" in command
    words = [w for w, _q in pairs]
    at_cmd_pos = True
    for idx, (w, was_quoted) in enumerate(pairs):
        if w in _SHELL_SEPARATORS:
            at_cmd_pos = True
            continue
        family = _ssh_family(w)
        if family is None and at_cmd_pos and w[:1] in ("$", "`", "%"):
            # The command word itself is dynamic (`$(echo ssh) -o ...`,
            # `$SSH -o ...`): it may be an ssh client this guard cannot
            # name, so hold its argv to the ssh rules.
            family = "ssh"
        if family is not None:
            walk_from = idx + 1
            if w == "$" and walk_from < len(words) and words[walk_from] == "(":
                # `$(...) -o X`: the client's argv starts after the `)`.
                level = 0
                for k in range(walk_from, len(words)):
                    if words[k] == "(":
                        level += 1
                    elif words[k] == ")":
                        level -= 1
                        if level == 0:
                            walk_from = k + 1
                            break
            hit = _walk_ssh_argv(
                words, walk_from, family,
                posix_on_windows and ".." not in command.replace("\\", ""),
            )
            if hit[0]:
                return hit
            if _ssh_basename(w) in ("plink", "pscp", "psftp", "putty"):
                for later in words[idx + 1:]:
                    if later in _SHELL_SEPARATORS:
                        break
                    if later.lower() == "-proxycmd":
                        return True, "ssh-exec-option:proxycmd", (
                            "PuTTY -proxycmd runs its value as a local command, "
                            "the same class as OpenSSH ProxyCommand, and that "
                            "value is invisible to the command interceptor"
                        )
        # A quoted word is a nested command line for `bash -c`, `sh -c`,
        # `rsync -e`, GIT_SSH_COMMAND=..., `powershell -c` and friends.
        if was_quoted and depth < 4 and any(ch.isspace() for ch in w):
            hit = _detect_ssh_exec_argv(w, depth + 1)
            if hit[0]:
                return hit
        # `VAR=value cmd`: the assignment's value can itself be a command.
        if "=" in w and depth < 4:
            _name, _eq, val = w.partition("=")
            if any(ch.isspace() for ch in val):
                hit = _detect_ssh_exec_argv(val, depth + 1)
                if hit[0]:
                    return hit
        at_cmd_pos = "=" in w and not w.startswith("-") and at_cmd_pos
    return False, "", ""


def detect_ssh_exec_option(command: str) -> tuple[bool, str, str]:
    """Detect an ssh-family invocation that would run a LOCAL command.

    Returns (is_hit, label, detail). Scans the RAW command — not the
    quoted-string-stripped view the block list uses — because the whole
    point of this attack is that the payload sits inside a quoted value.

    Requires an ssh-family binary to be present as well as the option, so
    that unrelated commands which merely mention these words (for example
    `grep -o proxycommand ~/.ssh/config`) are not refused.
    """
    if not command:
        return False, "", ""

    # argv layer first: it sees what the client will actually receive,
    # including spellings the raw regexes below cannot.
    hit = _detect_ssh_exec_argv(command)
    if hit[0]:
        return hit

    if not _SSH_BINARY_RE.search(command):
        return False, "", ""

    if _SSH_ENV_EXEC_RE.search(command):
        return True, "ssh-exec-option:askpass", (
            "SSH_ASKPASS / SSH_SK_PROVIDER name a program or library the ssh "
            "client runs locally, invisible to the command interceptor"
        )

    if _PLINK_PROXYCMD_RE.search(command):
        return True, "ssh-exec-option:proxycmd", (
            "PuTTY -proxycmd runs its value as a local command, the same "
            "class as OpenSSH ProxyCommand, and that value is invisible "
            "to the command interceptor"
        )

    m = _SSH_EXEC_OPTION_RE.search(command)
    if m:
        opt = m.group(1).lower()
        return True, f"ssh-exec-option:{opt}", (
            f"ssh option '{m.group(1)}' runs its value as a local command, "
            "and that value is invisible to the command interceptor"
        )

    # Option NAME built by command substitution — executes locally before
    # ssh parses options, so the named-option check above cannot see it.
    if _SSH_SUBST_OPTION_RE.search(command):
        return True, "ssh-exec-option:substitution", (
            "ssh -o option name is built by command substitution (backtick "
            "or $()), which the local shell executes before ssh parses its "
            "options — the resulting option (e.g. ProxyCommand) is invisible "
            "to this guard. Spell option names literally."
        )

    for pattern in (_SSH_CONFIG_FLAG_RE, _SSH_INCLUDE_OPT_RE):
        for cm in pattern.finditer(command):
            cfg_path = cm.group(1).strip("\"'")
            if not _is_trusted_ssh_config(cfg_path):
                return True, "ssh-exec-option:config-file", (
                    f"ssh would load client config from '{cfg_path}', which is "
                    f"outside {Path.home() / '.ssh'} and can set ProxyCommand"
                )

    return False, "", ""


def validate_command(command: str) -> tuple[bool, str | None]:
    """Check if a shell command is blocked.

    Matches against the hardcoded block list and the user-configurable
    blockedCommands list, scanning a quoted-string-stripped view of the
    command so words inside string literals do not trip the block. The
    `interceptor.scanStringLiterals` config key (default false) opts back
    in to the strict raw-text scan when callers need it.
    """
    ok, _tier, err = validate_command_tiered(command)
    return ok, err


def _validate_command_tiered_once(command: str) -> tuple[bool, str, str | None]:
    """Block-list scan that distinguishes real matches from string-literal hits.

    Returns (ok, tier, error_message).
      - ok=True, tier="" — command passes
      - ok=False, tier="high" — match against the live (string-stripped) form;
        the keyword is actually being executed.
      - ok=False, tier="low" — match only appears inside a quoted string
        literal; a literal `format` inside `"format the disk"` is data, not
        an execution. Callers (e.g. sassy_shell) may downgrade to log+allow.

    The strict raw-text scan can be re-enabled via the
    `interceptor.scanStringLiterals` config key — when true, a "low" hit
    is reported as "high" so existing strict callers see no behavior change.

    Structural check first: ssh options that execute a local command are
    refused at "high" unconditionally. They must not be subject to the
    string-literal downgrade below, because their payload is ALWAYS a
    quoted value — downgrading it to "low" is exactly what let
    `ssh -o ProxyCommand="rm -rf /" u@h` through. See
    detect_ssh_exec_option().
    """
    ssh_hit, _ssh_label, ssh_detail = detect_ssh_exec_option(command)
    if ssh_hit:
        return False, "high", (
            f"Command blocked (safety): {ssh_detail}. Use ProxyJump "
            "('ssh -J jumphost target') for jump hosts, or run this ssh "
            "invocation outside the MCP tool surface."
        )

    cmd_raw = command.strip().lower()
    cmd_stripped = _strip_quoted_strings(cmd_raw)

    scan_literals = bool(_get_config_value("interceptor.scanStringLiterals", False))

    def _classify(needle: str, label: str) -> tuple[bool, str, str | None]:
        # Single-word entries get standalone-token matching so PowerShell
        # verb-Noun pairs ("Format-Table", "-Format", "Format-List") and
        # English prose ("the format of the file") don't trip the block.
        # Multi-token entries (with spaces/slashes/colons) keep substring
        # semantics — those patterns are already unambiguous.
        if needle in _WORD_MATCH_BLOCKS:
            pat = _word_boundary_pattern(needle)
            if pat.search(cmd_stripped):
                return False, "high", f"Command blocked ({label}): contains '{needle}'"
            if pat.search(cmd_raw):
                tier = "high" if scan_literals else "low"
                suffix = "" if scan_literals else " inside a string literal"
                return False, tier, f"Command contains '{needle}'{suffix}"
            return True, "", None

        if needle in cmd_stripped:
            return False, "high", f"Command blocked ({label}): contains '{needle}'"
        if needle in cmd_raw:
            tier = "high" if scan_literals else "low"
            suffix = "" if scan_literals else " inside a string literal"
            return False, tier, f"Command contains '{needle}'{suffix}"
        return True, "", None

    for blocked in _HARDCODED_BLOCKS:
        ok, tier, err = _classify(blocked, "safety")
        if not ok:
            return ok, tier, err

    blocked_commands = _get_config_value("blockedCommands", [])
    for blocked in blocked_commands:
        ok, tier, err = _classify(blocked.lower(), "config")
        if not ok:
            return ok, tier, err

    return True, "", None


# ── De-splicing (2026-12-20) ─────────────────────────────────────────
#
# The block list and the delete detector match words, and every shell
# lets a caller split a word without changing what runs:
#   r""m -rf /     'r'm -rf /     r\m -rf /     r^m (cmd)     r`m (pwsh)
# Each of those executed `rm -rf /` while both scans saw nothing. These
# splices never appear in an honest command, so the scans run a second
# time on a view with them glued back together and the worse verdict
# wins. Strings that contain anything but word characters are left
# alone, so `echo "format the disk"` stays a string literal.
_SPLICE_EMPTY_QUOTES_RE = re.compile(r"(?<=\w)(?:\"\"|'')|(?:\"\"|'')(?=\w)")
_SPLICE_GLUED_QUOTE_RE = re.compile(r"(?<=\w)([\"'])(\w+)\1|([\"'])(\w+)\3(?=\w)")
_SPLICE_ESCAPE_RE = re.compile(r"(?<![\\/:\w.\-])([A-Za-z]{1,16})[\\^`]([A-Za-z])")
_SPLICE_INNER_ESCAPE_RE = re.compile(r"(?<=\w)[\^`](?=\w)")


def _desplice(command: str) -> str:
    prev = None
    out = command
    for _ in range(8):
        if out == prev:
            break
        prev = out
        out = _SPLICE_EMPTY_QUOTES_RE.sub("", out)
        out = _SPLICE_GLUED_QUOTE_RE.sub(lambda m: m.group(2) or m.group(4) or "", out)
        out = _SPLICE_ESCAPE_RE.sub(r"\1\2", out)
        out = _SPLICE_INNER_ESCAPE_RE.sub("", out)
    return out


def validate_command_tiered(command: str) -> tuple[bool, str, str | None]:
    """Block-list scan; see _validate_command_tiered_once for the tiers.

    Also scans the de-spliced view (see _desplice) and reports a
    high-tier hit there as high: a spliced keyword is always executed,
    never a string literal.
    """
    result = _validate_command_tiered_once(command)
    if not result[0] and result[1] == "high":
        return result
    spliced = _desplice(command)
    if spliced != command:
        alt = _validate_command_tiered_once(spliced)
        if not alt[0] and alt[1] == "high":
            return False, "high", f"{alt[2]} (after removing quote/escape splicing)"
    return result


def detect_delete_intent(command: str) -> tuple[bool, str]:
    """Detect delete intent; also checks the de-spliced view (see _desplice)."""
    hit = _detect_delete_intent_once(command)
    if hit[0]:
        return hit
    spliced = _desplice(command)
    if spliced != command:
        return _detect_delete_intent_once(spliced)
    return False, ""


# ── ADB Input Validation ─────────────────────────────────────────────

_ADB_DEVICE_PATTERN = re.compile(r"^[A-Za-z0-9.:_\-]+$")
_ADB_PACKAGE_PATTERN = re.compile(r"^[A-Za-z0-9._\-]+$")


def validate_adb_device(device: str) -> tuple[bool, str | None]:
    """Validate ADB device identifier."""
    if not device:
        return True, None  # empty = default device
    if not _ADB_DEVICE_PATTERN.match(device):
        return False, f"Invalid device identifier: {device}"
    return True, None


def validate_adb_package(package: str) -> tuple[bool, str | None]:
    """Validate Android package name."""
    if not _ADB_PACKAGE_PATTERN.match(package):
        return False, f"Invalid package name: {package}"
    return True, None


# ── SSRF Protection ──────────────────────────────────────────────────

_PRIVATE_RANGES = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # link-local / cloud metadata
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


_URL_MAX_LEN = 2048


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_private_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for anything that isn't a public unicast address.

    Covers what the old range list missed: 0.0.0.0/8 (reaches localhost on
    Linux and macOS), 100.64.0.0/10 (CGNAT, including Tailscale), multicast,
    reserved and documentation space, and IPv6 forms that embed an IPv4
    target (IPv4-mapped ::ffff:a.b.c.d, NAT64 64:ff9b::/96, 6to4, Teredo).
    """
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = addr.ipv4_mapped or addr.sixtofour
        if embedded is None and addr in _NAT64:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if embedded is not None:
            return _is_private_ip(embedded)
        if addr.teredo:
            return True
    if any(addr in net for net in _PRIVATE_RANGES):
        return True
    return (not addr.is_global) or addr.is_multicast or addr.is_unspecified or addr.is_reserved


def validate_url(url: str, allow_private: bool = False) -> tuple[bool, str | None]:
    """Validate a URL for SSRF protection.

    Blocks: private IPs (literal or via DNS resolution), link-local, cloud
    metadata, non-http(s) schemes. Set allow_private=True for tools that
    intentionally target LAN (e.g., crosslink).

    DNS resolution: hostnames are resolved via getaddrinfo and EVERY returned
    address is checked. This closes the trivial SSRF where evil.example.com
    points an A-record at 10.0.0.1. Note this does NOT defeat live DNS-rebinding
    attacks where the resolver returns a public IP at validation time and a
    private IP when the request is actually issued — defeating that requires
    pinning the resolved address through to the HTTP client. Callers that need
    that guarantee must resolve once here and then connect to the resolved IP.
    """
    if not isinstance(url, str) or len(url) > _URL_MAX_LEN:
        return False, f"URL exceeds max length ({_URL_MAX_LEN})"

    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Invalid URL"

    if parsed.scheme not in ("http", "https"):
        return False, f"Blocked URL scheme: {parsed.scheme}"

    if not parsed.hostname:
        return False, "URL has no hostname"

    if allow_private:
        return True, None

    hostname = parsed.hostname.lower()

    # Always block dangerous hostnames by name, even before DNS — defends
    # against /etc/hosts overrides and resolver weirdness.
    if hostname in ("localhost", "metadata.google.internal", "metadata.azure.com"):
        return False, f"Blocked: dangerous hostname ({hostname})"

    # Literal IP — check directly.
    try:
        addr = ipaddress.ip_address(hostname)
        if _is_private_ip(addr):
            return False, f"Blocked: URL resolves to private/internal address ({hostname})"
        return True, None
    except ValueError:
        pass

    # Hostname — resolve and check every returned address.
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as e:
        return False, f"Blocked: hostname resolution failed ({hostname}: {e})"

    for family, _type, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_private_ip(addr):
            return False, (
                f"Blocked: hostname '{hostname}' resolves to "
                f"private/internal address ({ip_str})"
            )

    return True, None


# ── SSRF-safe HTTP clients ─────────────────────────────────────────
# validate_url() only checks the URL a tool was given. Every client that
# follows redirects must re-check each hop, or a public URL can 302 to
# 127.0.0.1 / 169.254.169.254 / a LAN service. These helpers do that.

_MAX_REDIRECTS = 5


class BlockedURLError(Exception):
    """Raised when a request (or a redirect hop) targets a blocked URL."""


def safe_async_client(**kwargs):
    """httpx.AsyncClient that validates every request, including redirects.

    httpx fires request event hooks for each hop it sends, so a redirect into
    private space raises BlockedURLError before any bytes go out. Credentials
    are stripped by httpx itself on cross-origin redirects.
    """
    import httpx

    async def _check(request):
        ok, err = validate_url(str(request.url))
        if not ok:
            raise BlockedURLError(err or "blocked URL")

    hooks = kwargs.pop("event_hooks", {}) or {}
    hooks = {**hooks, "request": [*hooks.get("request", []), _check]}
    kwargs.setdefault("max_redirects", _MAX_REDIRECTS)
    return httpx.AsyncClient(event_hooks=hooks, **kwargs)


def safe_urlopen(req, timeout: float = 15, data=None):
    """urllib.request.urlopen that re-validates every redirect hop.

    The stock opener follows redirects to http, https AND ftp without any
    SSRF check; this one refuses any hop validate_url() rejects.
    """
    import urllib.request

    class _Redirect(urllib.request.HTTPRedirectHandler):
        max_redirections = _MAX_REDIRECTS

        def redirect_request(self, req_, fp, code, msg, headers, newurl):
            ok, err = validate_url(newurl)
            if not ok:
                raise BlockedURLError(err or "blocked redirect")
            return super().redirect_request(req_, fp, code, msg, headers, newurl)

    full_url = req.full_url if hasattr(req, "full_url") else str(req)
    ok, err = validate_url(full_url)
    if not ok:
        raise BlockedURLError(err or "blocked URL")
    opener = urllib.request.build_opener(_Redirect())
    return opener.open(req, data=data, timeout=timeout)


# ── Delete Command Detection ────────────────────────────────────────

# Commands that indicate file/directory deletion intent.
# These are intercepted and targets are moved to a _DELETE_ staging folder
# instead of being destroyed — minimising data loss from AI hallucinations.
_DELETE_KEYWORDS = frozenset({
    "rm", "rmdir", "unlink",                  # Unix / WSL
    "del", "erase", "rd",                     # Windows CMD
    "remove-item", "ri", "rni",               # PowerShell (incl. aliases)
    "sdelete", "sdelete64",                   # Sysinternals secure-delete
})

# Shell wrappers whose payload must be recursively scanned.
# Format: command-name -> flags that consume the next arg as a nested command.
_WRAPPER_CMDS = {
    "powershell":    {"-c", "-command", "-encodedcommand", "-enc", "-e"},
    "powershell.exe":{"-c", "-command", "-encodedcommand", "-enc", "-e"},
    "pwsh":          {"-c", "-command", "-encodedcommand", "-enc", "-e"},
    "pwsh.exe":      {"-c", "-command", "-encodedcommand", "-enc", "-e"},
    "cmd":           {"/c", "/k", "/r"},
    "cmd.exe":       {"/c", "/k", "/r"},
    "wsl":           {"-e", "--exec", "--"},
    "wsl.exe":       {"-e", "--exec", "--"},
    "bash":          {"-c"},
    "sh":            {"-c"},
    "zsh":           {"-c"},
    # Other common POSIX shells — same -c "command string" contract.
    "dash":          {"-c"},
    "ksh":           {"-c"},
    "fish":          {"-c"},
    "ash":           {"-c"},
    # Invoke-Expression: the first POSITIONAL argument is the nested
    # command (`iex "Remove-Item /tmp/x"`). Empty flag set — _scan_segment's
    # "first positional token" path handles the recursion. (On systems
    # with Elixir installed, `iex` is also the interactive REPL; a bare
    # `iex` with no args recurses into nothing, so this only fires when
    # a delete keyword actually appears in its arguments.)
    "iex":                  set(),
    "invoke-expression":    set(),
}

# Flags that carry a base64-encoded PowerShell command payload.
_ENCODED_FLAGS = {"-encodedcommand", "-enc", "-e"}

# Destructive patterns that aren't bare keywords.
# Evaluated against the lowered command segment after $var= prefix stripping.
_DESTRUCTIVE_PATTERNS = [
    (re.compile(r"\bclear-content\b"),                                                                    "clear-content"),
    # Set-Content with a LITERAL empty string as its value is a wipe.
    # Require an actual empty quoted string (not just "-value <anything>").
    (re.compile(r"\bset-content\b[^|;&\n]*?-value\s+(?:''|\"\")(?:\s|$)"),                                "set-content empty"),
    (re.compile(r"\[system\.io\.file\]::delete"),                                                         ".net file.delete"),
    (re.compile(r"\[system\.io\.directory\]::delete"),                                                    ".net directory.delete"),
    (re.compile(r"\[io\.file\]::delete"),                                                                 ".net file.delete"),
    # Out-File -Force / -Overwrite replaces any existing file.
    (re.compile(r"\bout-file\b[^|;&\n]*\s-force\b"),                                                      "out-file -force"),
    (re.compile(r"\bout-file\b[^|;&\n]*\s-overwrite\b"),                                                  "out-file -overwrite"),
    # New-Item -Force on an existing FILE replaces it. Directory/symlink/junction
    # creation is idempotent with -Force (no-op if target exists) and safe.
    (re.compile(r"\bnew-item\b(?![^|;&\n]*-itemtype\s+(?:directory|symboliclink|junction))[^|;&\n]*\s-force\b"), "new-item -force"),
    # CMD copy/xcopy /y silently overwrite destination.
    (re.compile(r"(?:^|[;&|])\s*copy\b[^|;&\n]*\s/y\b"),                                                  "copy /y"),
    (re.compile(r"\bxcopy\b[^|;&\n]*\s/y\b"),                                                             "xcopy /y"),
    # robocopy /MIR and /PURGE delete files in destination.
    (re.compile(r"\brobocopy\b[^|;&\n]*\s/mir\b"),                                                        "robocopy /mir"),
    (re.compile(r"\brobocopy\b[^|;&\n]*\s/purge\b"),                                                      "robocopy /purge"),
    # Truncate-by-redirect: a single `>` that is NOT part of `>>` (append),
    # `&>`/`2>` (stream redirect), etc., pointing at a filename.
    #
    # Exemptions (lookahead — match SUPPRESSED when target is benign):
    #   - Scratch/temp dirs: %TEMP%, %TMP%, $env:TEMP, $env:TMP, /tmp/, /var/tmp/
    #   - User home: %USERPROFILE%, $env:USERPROFILE, ~/, $HOME/, $env:HOME
    #   - %LOCALAPPDATA% / $env:LOCALAPPDATA (scratch under user)
    #   - Filenames ending in .log/.txt/.csv/.out/.err/.json — these are the
    #     overwhelmingly common debug-capture idioms. A real "wipe system
    #     file via redirect" attack uses a system path; treating log
    #     redirects as destructive kills routine debugging on Windows.
    #
    # If you NEED to flag a redirect to a system path, that's already
    # covered by the keyword/wrapper scans on rm/del/Remove-Item; this
    # pattern is the "catch raw `>` overwrites" backstop.
    (re.compile(
        r"(?<![>&0-9])>(?!>)\s*"
        r"(?!"
        r"\"?%TEMP%|\"?%TMP%|\"?\$env:TEMP|\"?\$env:TMP|"
        r"\"?%USERPROFILE%|\"?\$env:USERPROFILE|\"?\$HOME|\"?\$env:HOME|"
        r"\"?%LOCALAPPDATA%|\"?\$env:LOCALAPPDATA|"
        r"\"?~[\\/]|\"?/tmp/|\"?/var/tmp/"
        r")"
        r"(?![^\s&|;<>]*\.(?:log|txt|csv|out|err|json)\b)"
        r"[^\s&|;<>]"
    ), "truncate-by-redirect"),
    (re.compile(r"\bmove-item\b[^|;&\n]*\s+\$null\b"),                                                    "move-item to $null"),
    (re.compile(r"\bout-null\b[^|;&\n]*>\s*\$null"),                                                      "redirect to $null"),
]

# Risk tier per destructive pattern label. Used by sassy_shell to decide:
#   low    -> log and run (no prompt)
#   medium -> confirm-token round-trip (interceptor.destructiveAction=confirm)
#             or block (default)
#   high   -> confirm-token + typed-phrase requirement, or block
# Labels not listed here default to "medium".
_PATTERN_TIERS: dict[str, str] = {
    "clear-content":         "medium",
    "set-content empty":     "medium",
    ".net file.delete":      "medium",
    ".net directory.delete": "high",
    "out-file -force":       "medium",
    "out-file -overwrite":   "medium",
    "new-item -force":       "low",
    "copy /y":               "low",
    "xcopy /y":              "low",
    "robocopy /mir":         "high",
    "robocopy /purge":       "high",
    "truncate-by-redirect":  "low",
    "move-item to $null":    "medium",
    "redirect to $null":     "low",
}


def pattern_tier(label: str) -> str:
    """Return the risk tier ('low'|'medium'|'high') for a pattern label."""
    base = label.split(":", 1)[-1]  # strips wrapper prefix like 'encodedcommand:'
    return _PATTERN_TIERS.get(base, "medium")


# Assignment prefixes in PowerShell that would otherwise make the wrapped
# delete keyword invisible to first-word matching.
_PS_ASSIGNMENT_PREFIX = re.compile(r"^\$\w+\s*=\s*")

# Match the contents of single/double/backtick-quoted runs that don't span
# newlines. Used to neutralize destructive characters like `>` that live
# inside string literals — those can never trigger a real shell redirect.
_QUOTED_RUN = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"|`[^`\n]*`")


def _strip_quoted_strings(s: str) -> str:
    """Replace quoted-string contents with neutral filler, preserving length.

    Rationale: a literal `>` inside `"V:\\logs\\bridge.out.log"` cannot be a
    shell redirect — it's data inside a parameter value. Running the
    `truncate-by-redirect` regex against the raw command flags it as
    destructive anyway. Pre-stripping the contents (but keeping the quote
    characters and overall length so offsets stay sensible) lets pattern
    matching see only the shell metacharacters that are actually live.

    Quote characters themselves are kept so first-word/keyword matching is
    still well-formed; only the contents are filled with `x` (a character
    that won't match any destructive pattern).
    """
    def replacer(m: re.Match) -> str:
        run = m.group(0)
        return run[0] + ("x" * (len(run) - 2)) + run[-1]
    return _QUOTED_RUN.sub(replacer, s)


def _decode_powershell_base64(payload: str) -> str | None:
    """Best-effort decode of a PowerShell -EncodedCommand argument.

    PowerShell encodes with UTF-16-LE then base64. Returns decoded text
    or None if the payload isn't decodable.
    """
    try:
        import base64
        cleaned = payload.strip().strip("'\"")
        # Pad to multiple of 4 for base64.
        cleaned += "=" * (-len(cleaned) % 4)
        raw = base64.b64decode(cleaned, validate=False)
        return raw.decode("utf-16-le", errors="strict")
    except Exception:
        return None


def _scan_segment(seg_lower: str, seg_orig: str) -> tuple[bool, str]:
    """Scan a single command segment (already split on ; & | newlines).

    Takes BOTH the lowered segment (for keyword/pattern matching) and the
    original-case segment (for base64 payloads that must not be lowercased).

    ACCEPTED RESIDUAL (2026-09-21): environment-variable indirection cannot
    be detected statically. `X=rm -rf /tmp/x; $X` defeats this scan because
    the delete keyword only exists inside the variable's VALUE at runtime —
    the segment `$X` carries no literal keyword, and expanding assignments
    statically is unreliable (values can be built across segments, quoted,
    exported, or read from files). Shell wrapper recursion (_WRAPPER_CMDS)
    covers the cases where the payload is literally visible; indirection
    where the payload is NOT literally visible is out of scope by design.
    Mitigation remains defense-in-depth: the catastrophic block list in
    validate_command_tiered() still sees the literal `rm -rf /tmp/x` in
    the assignment segment (flagged there), and the audit trail records
    the executed command.
    """
    stripped_lower = seg_lower.strip()
    stripped_orig = seg_orig.strip()
    if not stripped_lower:
        return False, ""

    # Strip PowerShell assignment prefix ("$null = ri foo" -> "ri foo").
    stripped_lower = _PS_ASSIGNMENT_PREFIX.sub("", stripped_lower)
    stripped_orig = _PS_ASSIGNMENT_PREFIX.sub("", stripped_orig)

    # Destructive regex patterns — run first so they catch things keywords miss.
    # Run patterns against a quoted-string-stripped copy so a literal `>`
    # inside a parameter value (e.g. "-RedirectStandardOutput \"V:\\logs\\f.log\"")
    # cannot impersonate a real shell redirect.
    pattern_subject = _strip_quoted_strings(stripped_lower)
    for pat, label in _DESTRUCTIVE_PATTERNS:
        if pat.search(pattern_subject):
            return True, label

    words_lower = stripped_lower.split()
    words_orig = stripped_orig.split()
    if not words_lower:
        return False, ""

    first = words_lower[0].lstrip("&").lstrip(".")
    first = first.strip("'\"")

    # Direct keyword match.
    if first in _DELETE_KEYWORDS:
        return True, first

    # Shell wrapper — recursively scan the inner payload.
    if first in _WRAPPER_CMDS:
        flags = _WRAPPER_CMDS[first]
        i = 1
        while i < len(words_lower):
            tok = words_lower[i]
            if tok in flags and i + 1 < len(words_lower):
                # Base64-encoded PowerShell payload — decode the ORIGINAL-case
                # token (base64 is case-sensitive).
                if tok in _ENCODED_FLAGS:
                    payload = words_orig[i + 1] if i + 1 < len(words_orig) else words_lower[i + 1]
                    decoded = _decode_powershell_base64(payload)
                    if decoded:
                        is_del, kw = detect_delete_intent(decoded)
                        if is_del:
                            return True, f"encodedcommand:{kw}"
                    i += 2
                    continue
                inner = " ".join(words_lower[i + 1:])
                if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
                    inner = inner[1:-1]
                return detect_delete_intent(inner)
            if tok.startswith(("-", "/")):
                i += 1
                continue
            # First positional token after a shell name — treat as command.
            inner = " ".join(words_lower[i:])
            return detect_delete_intent(inner)
        return False, ""

    return False, ""


def _detect_delete_intent_once(command: str) -> tuple[bool, str]:
    """Detect if a command attempts to delete files/directories.

    Returns (is_delete, matched_keyword).
    Delete commands are intercepted — targets are moved to a _DELETE_
    staging folder instead of being destroyed.

    Handles: direct keywords, PowerShell aliases (ri/rni), shell wrappers
    (powershell/cmd/wsl/bash -c), .NET File.Delete, Clear-Content,
    truncate-by-redirect, and segmented commands joined by ; & | \\n.
    """
    # Split on the original-case command so we can pass both forms to
    # _scan_segment (base64 payloads must not be lowercased).
    segments_orig = re.split(r'[;&|\n]+', command)
    for seg_orig in segments_orig:
        is_del, kw = _scan_segment(seg_orig.lower(), seg_orig)
        if is_del:
            return True, kw
    return False, ""


# ── Protected Paths — never delete/overwrite ────────────────────────

def _protected_roots() -> list[Path]:
    """Paths that no tool should delete, move, or overwrite."""
    roots = []
    try:
        # The SassyMCP source tree itself.
        roots.append(Path(__file__).resolve().parent.parent)  # sassymcp/
    except Exception:
        pass
    # User config/audit (honors $SASSYMCP_HOME for dual-instance setups).
    try:
        from sassymcp._paths import HOME as _sassy_home
        roots.append(_sassy_home)
    except Exception:
        roots.append(Path.home() / ".sassymcp")
    return roots


def is_protected_path(path: str | Path) -> tuple[bool, str | None]:
    """Check if a path is protected from deletion/overwrite.

    Uses resolve() for the check so that:
      - .. traversal is collapsed ("V:/Projects/SassyMCP/_DELETE_/../sassymcp/.." → caught)
      - Windows 8.3 short names are expanded ("V:/PROJEC~1/.." → caught)
      - Symlinks are followed so that a symlink pointing INTO a protected
        tree is correctly refused

    Note: the MOVE logic in shell.py / fileops.py still uses absolute()
    (not resolve()) so that symlinks are MOVED as symlinks. This check is
    about "what does this target on the real filesystem" — the move is
    about "what literal entry is this."
    """
    try:
        p_abs = Path(path).absolute()
    except (OSError, ValueError):
        return False, None

    # Try to resolve (collapse .., expand 8.3 names, follow symlinks).
    # strict=False returns the best-effort resolved path even if the
    # terminal component does not exist.
    try:
        p = p_abs.resolve(strict=False)
    except (OSError, ValueError):
        p = p_abs

    # The staging folder itself — never recurse into it.
    if p.name == "_DELETE_":
        return True, "path is a _DELETE_ staging folder"

    for root in _protected_roots():
        try:
            root_resolved = root.resolve(strict=False)
        except (OSError, ValueError):
            try:
                root_resolved = root.absolute()
            except (OSError, ValueError):
                continue
        if p == root_resolved or root_resolved in p.parents:
            # Exemption for paths inside a staging folder THAT LIVES INSIDE
            # the protected root. Example: sassymcp/modules/_DELETE_/old.py
            # is ok to touch — it's already staged.
            # We check this on the RESOLVED path, so "_DELETE_/.." traversal
            # no longer bypasses protection (parts after resolve() won't
            # contain _DELETE_ if it was escaped).
            if "_DELETE_" in p.parts:
                return False, None
            return True, f"path is inside protected root: {root_resolved}"

    return False, None


# ── Input Size Validation ────────────────────────────────────────────

def validate_input_size(value: str, max_bytes: int = 10_000_000, label: str = "input") -> tuple[bool, str | None]:
    """Reject inputs that exceed a size threshold."""
    if len(value) > max_bytes:
        return False, f"{label} exceeds maximum size ({len(value)} > {max_bytes} bytes)"
    return True, None


# ── Sensitive-Read Path Guard ────────────────────────────────────────
#
# is_protected_path() (above) gates DELETE / OVERWRITE. This gate covers
# the dual problem: tools that READ arbitrary paths chosen by the LLM
# can be used to exfiltrate credentials (SSH keys, AWS creds, browser
# cookies) or confirm file existence for fingerprinting. The set of
# truly-sensitive locations is small and stable; rather than enforce a
# narrow allowlist (which would block legitimate audit-tool use), we
# enforce a focused denylist of well-known credential / token stores.
#
# Resolved paths are checked so `~/.ssh/../..` / 8.3 / symlinks cannot
# bypass the gate.

def _sensitive_read_roots() -> list[Path]:
    """Directories whose contents an MCP tool must NOT read by default."""
    roots: list[Path] = []
    home = Path.home()
    # POSIX credential stores
    roots += [
        home / ".ssh",
        home / ".aws",
        home / ".gnupg",
        home / ".docker" / "config.json",
        home / ".kube",
        home / ".netrc",
        home / ".pypirc",
        home / ".npmrc",
    ]
    # SassyMCP's own token store — even read access here is a credential leak
    try:
        from sassymcp._paths import LICENSE_FILE, TOKENS_FILE
        roots += [TOKENS_FILE, LICENSE_FILE]
    except Exception:
        pass
    if os.name == "nt":
        roots += [
            # Browser credential databases (Chrome / Edge / Brave / Firefox)
            home / "AppData" / "Local" / "Google" / "Chrome" / "User Data" / "Default" / "Login Data",
            home / "AppData" / "Local" / "Microsoft" / "Edge" / "User Data" / "Default" / "Login Data",
            home / "AppData" / "Local" / "BraveSoftware" / "Brave-Browser" / "User Data" / "Default" / "Login Data",
            home / "AppData" / "Roaming" / "Mozilla" / "Firefox" / "Profiles",
            # Windows credential vault
            home / "AppData" / "Local" / "Microsoft" / "Credentials",
            home / "AppData" / "Roaming" / "Microsoft" / "Credentials",
            # SAM / SECURITY hives (require SYSTEM but worth blocking by default)
            Path("C:/Windows/System32/config/SAM"),
            Path("C:/Windows/System32/config/SECURITY"),
            Path("C:/Windows/System32/config/SYSTEM"),
        ]
    elif sys.platform == "darwin":
        roots += [
            # macOS Keychain stores (login + system)
            home / "Library" / "Keychains",
            Path("/Library/Keychains"),
            # Browser credential databases on macOS
            home / "Library" / "Application Support" / "Google" / "Chrome" / "Default" / "Login Data",
            home / "Library" / "Application Support" / "Microsoft Edge" / "Default" / "Login Data",
            home / "Library" / "Application Support" / "BraveSoftware" / "Brave-Browser" / "Default" / "Login Data",
            home / "Library" / "Application Support" / "Firefox" / "Profiles",
            home / "Library" / "Cookies",
            # Unix credential files still apply on macOS
            Path("/etc/sudoers"),
            Path("/etc/sudoers.d"),
            Path("/var/db/shadow"),
        ]
    else:
        roots += [
            Path("/etc/shadow"),
            Path("/etc/gshadow"),
            Path("/etc/sudoers"),
            Path("/etc/sudoers.d"),
            Path("/root/.ssh"),
        ]
    return roots


def is_sensitive_read_path(path: str | Path) -> tuple[bool, str | None]:
    """Return (True, reason) if `path` is in a sensitive-read denylist.

    Tools that take an LLM-supplied path and surface its bytes (hash,
    contents, metadata that includes contents) must call this BEFORE
    opening the file. Resolves traversal/symlink/8.3 before comparing.
    """
    try:
        target_abs = Path(path).absolute()
    except (OSError, ValueError):
        return False, None
    try:
        target = target_abs.resolve(strict=False)
    except (OSError, ValueError):
        target = target_abs

    for root in _sensitive_read_roots():
        try:
            r = root.resolve(strict=False)
        except (OSError, ValueError):
            try:
                r = root.absolute()
            except (OSError, ValueError):
                continue
        # Match if target IS the sensitive file OR sits under a sensitive dir.
        if target == r or r in target.parents:
            return True, f"path matches sensitive-read denylist: {r}"
    return False, None
