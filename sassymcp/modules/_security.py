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
# MCP tool. They are matched at COMMAND POSITION of each segment of the
# command (see _live_block_scan), not as substrings: substring matching
# blocked `git log --pretty=format:%h`, `ruff format .`, `grep shutdown f`,
# `adb reboot` and every `rm -rf /abs/path`, and still missed `rm -fr /`,
# `poweroff`, `wipefs` and `Format-Volume`.
_BLOCKED_COMMAND_WORDS = frozenset({
    "format", "diskpart", "shutdown", "reboot", "halt", "poweroff",
    "wipefs", "mke2fs",
    # PowerShell
    "format-volume", "clear-disk", "initialize-disk", "remove-partition",
    "stop-computer", "restart-computer",
})

# Still matched as substrings of the live (quote-stripped) command: these
# shapes are unambiguous wherever they appear.
_HARDCODED_BLOCKS = {
    "dd if=/dev/zero", ":(){ :|:& };:",
}

# Reported at "low" (log and run) when they appear ONLY inside a quoted
# string, as before: `echo "rm -rf / is dangerous"`.
_LITERAL_ONLY_NEEDLES = (
    "cipher /w", "rm -rf /", "dd if=/dev/zero", ":(){ :|:& };:", "init 0", "init 6",
)

# Single-word entries that must match a STANDALONE token, not a substring.
# Lower-case; matched against the lowered command. Entries containing
# whitespace, slashes, or punctuation fall through to substring matching
# (multi-token patterns are unambiguous and don't need boundary protection).
_WORD_MATCH_BLOCKS: frozenset[str] = frozenset({
    "format", "diskpart", "mkfs", "shutdown", "reboot", "halt",
    "poweroff", "wipefs",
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
    "scp": ("12346ABCORTdfpqrstv", "DFJMPSXcilo"),
    "sftp": ("1246ACNafhpqrv", "BDFJPRSXbcilos"),
}

# OpenSSH's own clients: their option tables above are complete, so a flag
# missing from them is refused rather than skipped. The wrappers and the
# PuTTY family have other flags and keep the lenient walk.
_SSH_STRICT_BINARIES = frozenset({"ssh", "scp", "sftp", "slogin"})

# The only values accepted where a client takes "the ssh program to run"
# (scp/sftp -S, rsync -e, GIT_SSH).
_PLAIN_SSH_PROGRAMS = frozenset({
    "ssh", "ssh.exe", "/usr/bin/ssh", "/bin/ssh", "/usr/local/bin/ssh",
    "/opt/homebrew/bin/ssh",
})

# Environment variables that make a later ssh / git / rsync / any dynamic
# binary run or load something local the gate never sees.
_EXEC_ENV_NAMES = frozenset({
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_PROXY_COMMAND", "GIT_ASKPASS",
    "SSH_ASKPASS", "SSH_SK_PROVIDER", "RSYNC_RSH",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
})
# ...of which these hold an ssh command line and may be a plain `ssh ...`.
_SSH_COMMAND_ENV_NAMES = frozenset({"GIT_SSH_COMMAND", "RSYNC_RSH", "GIT_SSH"})
_EXEC_ENV_WORD_RE = re.compile(r"^(?:\$env:)?([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?$", re.DOTALL)
_ASSIGNMENT_CONTEXT_WORDS = frozenset({
    "export", "env", "set", "setx", "declare", "typeset", "local", "readonly",
    "sudo", "doas", "nohup", "command", "exec", "time",
})
# sudo / doas / env long options whose value is the next word.
_CTX_LONG_VALUE_FLAGS = frozenset({
    "--user", "--group", "--host", "--prompt", "--chdir", "--role", "--type",
    "--other-user", "--close-from", "--chroot", "--command-timeout", "--unset",
})
_GIT_EXEC_CONFIG_KEYS = frozenset({"core.sshcommand", "core.gitproxy"})
_HOME_PREFIXES = ("${HOME}", "$HOME", "%USERPROFILE%", "$env:USERPROFILE")
_PERCENT_VAR_RE = re.compile(r"%\w+%")
_BRACE_EXPANSION_RE = re.compile(r"\{[^{}]*,[^{}]*\}")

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
        elif c == "\\" and backslash_escapes and command[i + 1:i + 2] == "\n":
            i += 1  # backslash-newline is a line continuation: it vanishes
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
        if any(ch in base for ch in "*?["):
            # `/usr/bin/ss? -o ...`: the shell expands the glob to a binary
            # this guard would have recognised by name.
            import fnmatch
            if any(fnmatch.fnmatchcase(b, base) for b in _SSH_BINARIES):
                return "ssh"
        return None
    return base if base in _SSH_GETOPT else "ssh"


def _has_substitution(word: str) -> bool:
    """True when the shell rewrites `word` before the client sees it."""
    for prefix in _HOME_PREFIXES:
        if word[: len(prefix)].lower() == prefix.lower():
            word = word[len(prefix):]
            break
    return "$" in word or "`" in word or bool(_PERCENT_VAR_RE.search(word))


_SUBSTITUTION_HIT = (True, "ssh-exec-option:substitution", (
    "an argument of this ssh-family command is built from a variable, "
    "command substitution, brace expansion or @file the local shell expands "
    "before the client parses it, so the resulting options (e.g. "
    "ProxyCommand) are invisible to this guard. Spell the arguments literally"
))


def _plain_ssh_command(value: str) -> bool:
    """True when `value` is `ssh` with only options that run nothing local."""
    pairs = _shell_words(value)
    words = [w for w, _q in pairs]
    if not words or words[0] not in _PLAIN_SSH_PROGRAMS:
        return False
    if any(w in _SHELL_SEPARATORS for w in words):
        return False
    return not _walk_ssh_argv(words, 1, "ssh", False, [q for _w, q in pairs], True)[0]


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
    # flag == "o": ssh skips leading whitespace and '=', accepts the keyword
    # in double quotes, and splits it from the value at the first '=' or
    # whitespace (readconf.c strdelim). `=ProxyCommand=x` and
    # `"ProxyCommand" x` are both ProxyCommand.
    raw = value.strip().lstrip("= \t")
    if raw[:1] in ("\"", "'") and raw[0] in raw[1:]:
        end = raw.index(raw[0], 1)
        name = raw[1:end]
        raw = name + " " + raw[end + 1:].lstrip("= \t")
    else:
        name = re.split(r"[=\s]", raw, maxsplit=1)[0]
    name = name.strip("\"'")
    if any(ch in name for ch in _DYNAMIC_CHARS + "{}*?[]"):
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
    if lname == "match":
        return True, "ssh-exec-option:match", (
            "ssh option 'Match' can carry 'exec', which runs a local command "
            "invisible to the command interceptor"
        )
    if lname == "include":
        rest = raw[len(name):].lstrip(" \t=").strip("\"'")
        target = rest or following
        if not skip_paths and not _is_trusted_ssh_config(target):
            return True, "ssh-exec-option:config-file", (
                f"ssh would load client config from '{target}', which is "
                f"outside {Path.home() / '.ssh'} and can set ProxyCommand"
            )
    return False, "", ""


def _walk_ssh_argv(
    words: list[str], start: int, family: str, skip_paths: bool = False,
    quoted: list[bool] | None = None, strict: bool = False,
) -> tuple[bool, str, str]:
    """Walk one client's argv the way its getopt does.

    quoted: per-word "was quoted" flags, parallel to `words`.
    strict: the binary is one of OpenSSH's own clients, so a flag missing
    from its table is refused instead of ending the cluster.
    """
    noarg, witharg = _SSH_GETOPT[family]
    j, n = start, len(words)
    seen_dest = False

    judge_substitution = quoted is not None

    def was_quoted(idx: int) -> bool:
        return bool(quoted and idx < len(quoted) and quoted[idx])

    while j < n:
        w = words[j]
        if w in _SHELL_SEPARATORS:
            break
        if w == "--":
            break
        if w.startswith("-") and len(w) > 1:
            if judge_substitution and not was_quoted(j) and _BRACE_EXPANSION_RE.search(w):
                return _SUBSTITUTION_HIT
            k = 1
            while k < len(w):
                c = w[k]
                if c in witharg:
                    value = w[k + 1:]
                    value_quoted = was_quoted(j)
                    if not value:
                        j += 1
                        value = words[j] if j < n else ""
                        value_quoted = was_quoted(j)
                    following = words[j + 1] if j + 1 < n else ""
                    if c in "oFI" and (family == "ssh" or c != "I"):
                        hit = _judge_ssh_value(c, value, following, skip_paths)
                        if hit[0]:
                            return hit
                    if family in ("scp", "sftp") and c == "D":
                        return True, "ssh-exec-option:program", (
                            f"{family} -D runs its value as a local program "
                            "instead of connecting over ssh"
                        )
                    if family == "sftp" and c == "b":
                        return True, "ssh-exec-option:batchfile", (
                            "sftp -b runs a batch file, and a line starting "
                            "with '!' in it runs a local command the command "
                            "interceptor cannot see"
                        )
                    if family in ("scp", "sftp") and c == "S" and value not in _PLAIN_SSH_PROGRAMS:
                        return True, "ssh-exec-option:program", (
                            f"{family} -S runs '{value}' as the local program "
                            "for the connection instead of ssh"
                        )
                    # An unquoted variable in a value is word-split by the
                    # shell and can add options of its own. -F / -o are
                    # judged above on what they name.
                    if judge_substitution and c != "F" and not value_quoted and (
                        _has_substitution(value) or _BRACE_EXPANSION_RE.search(value)
                    ):
                        return _SUBSTITUTION_HIT
                    break
                if c not in noarg:
                    if strict:
                        return True, "ssh-exec-option:unknown-flag", (
                            f"'-{c}' is not an option of this ssh client, so the "
                            "guard cannot tell how the rest of the command line "
                            "is parsed"
                        )
                    break
                k += 1
            j += 1
            continue
        # A positional word. While the client is still parsing options, a
        # word the shell rewrites can turn into one (`ssh $OPTS host`,
        # `ssh $(cat f) host`, `ssh {-o,ProxyCommand=x} host`, PowerShell
        # `ssh @splat host`).
        still_options = family == "ssh" or not seen_dest
        if judge_substitution and still_options:
            first_dynamic = w[:1] in ("$", "`") or (w[:1] == "%" and _PERCENT_VAR_RE.match(w))
            if first_dynamic or (not was_quoted(j) and (
                _has_substitution(w) or _BRACE_EXPANSION_RE.search(w) or w[:1] == "@"
            )):
                return _SUBSTITUTION_HIT
        # ssh restarts getopt once after the destination (`ssh host -o X`)
        # and stops at the first non-option after that: the remote command.
        if family == "ssh" and seen_dest:
            break
        seen_dest = True
        j += 1
    return False, "", ""


def _judge_rsync_argv(words: list[str], start: int) -> tuple[bool, str, str]:
    """rsync -e / --rsh names the local program rsync runs as its transport."""
    j, n = start, len(words)
    while j < n:
        w = words[j]
        if w in _SHELL_SEPARATORS:
            break
        value = None
        if w in ("-e", "--rsh"):
            j += 1
            value = words[j] if j < n else ""
        elif w.startswith("--rsh="):
            value = w[6:]
        elif w.startswith("-") and not w.startswith("--") and "e" in w[1:]:
            k = w.index("e", 1)
            if not any(ch in "fBTM" for ch in w[1:k]):
                value = w[k + 1:]
                if not value:
                    j += 1
                    value = words[j] if j < n else ""
        if value is not None and not _plain_ssh_command(value):
            return True, "ssh-exec-option:rsync-rsh", (
                f"rsync would run '{value}' as its local transport program; "
                "only a plain 'ssh' with options that run nothing locally is "
                "accepted here"
            )
        j += 1
    return False, "", ""


def _judge_git_argv(words: list[str], start: int) -> tuple[bool, str, str]:
    """git -c core.sshCommand=... and ext:: transports run a local command."""
    j, n = start, len(words)
    while j < n:
        w = words[j]
        if w in _SHELL_SEPARATORS:
            break
        setting = None
        if w == "-c" and j + 1 < n:
            setting = words[j + 1]
        elif w.startswith("-c") and "=" in w:
            setting = w[2:]
        elif w.startswith("--config-env="):
            setting = w.split("=", 1)[1]
        if setting is not None:
            key = setting.split("=", 1)[0].strip().lower()
            if key in _GIT_EXEC_CONFIG_KEYS or key.startswith("url.") and "ext::" in key:
                return True, "ssh-exec-option:git-config", (
                    f"git config '{key}' names a local command git runs to "
                    "connect, invisible to the command interceptor"
                )
        if "ext::" in w:
            return True, "ssh-exec-option:git-ext", (
                "git's ext:: transport runs the rest of the URL as a local "
                "command, invisible to the command interceptor"
            )
        j += 1
    return False, "", ""


def _judge_exec_env(word: str, following: str) -> tuple[bool, str, str]:
    """An assignment (or setx NAME value) of a run-this-locally variable."""
    m = _EXEC_ENV_WORD_RE.match(word)
    if not m or m.group(1).upper() not in _EXEC_ENV_NAMES:
        return False, "", ""
    name = m.group(1).upper()
    value = m.group(2) if m.group(2) is not None else following
    value = value.strip()
    if not value or value == "=":
        return False, "", ""  # unsetting it
    if name in _SSH_COMMAND_ENV_NAMES and _plain_ssh_command(value):
        return False, "", ""
    return True, "ssh-exec-option:env", (
        f"{name} names a program or library that ssh, git, rsync or the "
        "dynamic loader runs locally, invisible to the command interceptor"
    )


def _detect_ssh_exec_argv(command: str, depth: int = 0) -> tuple[bool, str, str]:
    # Judge both readings of `\\`: POSIX escape and Windows path separator.
    hit = _detect_ssh_exec_argv_once(command, depth, True)
    if "\\" not in command:
        return hit
    # Windows -F / Include paths are handled inside the POSIX pass (it
    # leaves them to this literal reading unless they collapse to `..`),
    # so a hit from either reading stands.
    literal = _detect_ssh_exec_argv_once(command, depth, False)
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
    quoted = [q for _w, q in pairs]
    at_cmd_pos = True
    assign_ctx = False
    # Short flags of the current sudo/env/doas-style word that take the
    # next word as their value (`sudo -u x GIT_SSH=... git`): that value
    # does not end the run of assignments.
    ctx_value_flags = ""
    ctx_value_next = False
    for idx, (w, was_quoted) in enumerate(pairs):
        if w in _SHELL_SEPARATORS:
            at_cmd_pos = True
            assign_ctx = False
            ctx_value_next = False
            continue
        if assign_ctx and ctx_value_next:
            ctx_value_next = False
            continue
        if assign_ctx and w[:2] == "--":
            ctx_value_next = w.lower() in _CTX_LONG_VALUE_FLAGS
        elif assign_ctx and w[:1] == "-" and len(w) > 1:
            ctx_value_next = w[-1] in ctx_value_flags
        if at_cmd_pos or assign_ctx or w[:5].lower() == "$env:":
            following = words[idx + 1] if idx + 1 < len(words) else ""
            if following == "=" and idx + 2 < len(words):
                following = words[idx + 2]
            if following in _SHELL_SEPARATORS:
                following = ""
            needs_value = "=" in w or assign_ctx or w[:5].lower() == "$env:"
            if needs_value:
                hit = _judge_exec_env(w, following)
                if hit[0]:
                    return hit
        if (at_cmd_pos or assign_ctx) and _ssh_basename(w) in _ASSIGNMENT_CONTEXT_WORDS:
            assign_ctx = True
            ctx_value_flags = _CMD_PREFIX_WORDS.get(_ssh_basename(w), "")
        elif assign_ctx and not (w.startswith(("-", "/")) or "=" in w or w.upper() in _EXEC_ENV_NAMES):
            assign_ctx = False
        base = _ssh_basename(w)
        if base == "rsync":
            hit = _judge_rsync_argv(words, idx + 1)
            if hit[0]:
                return hit
        elif base == "git":
            hit = _judge_git_argv(words, idx + 1)
            if hit[0]:
                return hit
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
                # A dynamic command word is only a guess at ssh: keep
                # that walk to the option judgements it always had.
                quoted if _ssh_family(w) is not None else None,
                _ssh_family(w) is not None
                and (base in _SSH_STRICT_BINARIES or base not in _SSH_BINARIES),
            )
            if hit[0]:
                return hit
            if _ssh_basename(w) in ("plink", "pscp", "psftp", "putty"):
                for later in words[idx + 1:]:
                    if later in _SHELL_SEPARATORS:
                        break
                    if later.lower() == "-b" and _ssh_basename(w) == "psftp":
                        return True, "ssh-exec-option:batchfile", (
                            "psftp -b runs a batch file, and a line starting "
                            "with '!' in it runs a local command the command "
                            "interceptor cannot see"
                        )
                    if later.lower() == "-load":
                        return True, "ssh-exec-option:saved-session", (
                            "PuTTY -load applies a saved session, which can "
                            "carry a local proxy command the command "
                            "interceptor cannot see"
                        )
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


# ── Command-position view (2026-12-30) ───────────────────────────────
#
# One tokenised reading of a command line shared by the catastrophic
# block list and the delete detector: split into simple commands at
# `; & | ( )` and newlines, drop assignments and the prefix words that
# only run another command (sudo, env, xargs, ...), and look at the word
# that is actually executed. Payloads handed to another shell or
# interpreter (`bash -c`, `python -c`, `eval`, `find -exec`) are scanned
# again, to a bounded depth.

_MAX_NESTED_SCAN_DEPTH = 4

# Prefix word -> its short flags that consume the next word.
_CMD_PREFIX_WORDS: dict[str, str] = {
    "sudo": "ughpCDRTU", "doas": "uC", "env": "uSC", "command": "",
    "exec": "a", "nohup": "", "time": "fo", "xargs": "IiLlnPsdEa",
    "then": "", "do": "", "else": "", "elif": "", "if": "", "while": "",
    "until": "", "builtin": "", "nice": "n", "ionice": "cnp", "setsid": "",
    "stdbuf": "ioe", "timeout": "sk", "busybox": "", "watch": "n",
    "start": "", "call": "", "wsl": "du", "chroot": "", "strace": "eopsu",
}
_ASSIGNMENT_WORD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_EXE_SUFFIXES = (".exe", ".com", ".cmd", ".bat")

_POSIX_SHELL_NAMES = frozenset({
    "bash", "sh", "zsh", "dash", "ksh", "fish", "ash", "csh", "tcsh",
    "su", "runuser",
})
_POWERSHELL_NAMES = frozenset({"powershell", "pwsh"})
_EVAL_NAMES = frozenset({"eval", "iex", "invoke-expression"})
# Interpreter -> flags whose next word is a program text.
_INTERPRETER_FLAGS: dict[str, tuple[str, ...]] = {
    "python": ("-c",), "py": ("-c",), "pypy": ("-c",),
    "perl": ("-e", "-E"), "ruby": ("-e",), "lua": ("-e",), "php": ("-r",),
    "node": ("-e", "--eval", "-p", "--print"),
    "nodejs": ("-e", "--eval", "-p", "--print"),
    "deno": ("eval",), "bun": ("-e", "--eval"), "osascript": ("-e",),
}
_INTERPRETER_NAME_RE = re.compile(r"^(python|pypy)[\d.]*$")
# A program text is only searched for command strings when it can run one.
_INTERP_EXEC_RE = re.compile(
    r"system|popen|subprocess|exec|spawn|check_output|check_call|getoutput"
    r"|\brun\s*\(|`|%x|\bqx\b|passthru|start-process",
    re.IGNORECASE,
)
_INTERP_DELETE_RE = re.compile(
    r"shutil\.rmtree|os\.(?:remove|unlink|rmdir|removedirs)\s*\(|\.unlink\s*\("
    r"|\b(?:rm|unlink|rmdir)Sync\s*\(|fs\.(?:rm|unlink|rmdir)\s*\("
    r"|File\.delete|FileUtils\.rm|\bunlink\s*\(|\.rmtree\s*\(",
)

# Targets no recursive delete may name.
_RM_ROOT_TARGETS = frozenset({
    "/", "/*", "~", "~/", "~/*", "$home", "$home/", "$home/*", "${home}",
    "${home}/", "${home}/*", "%userprofile%", "$env:userprofile",
    "%systemroot%", "$env:systemroot", "%systemdrive%", "$env:systemdrive",
    ".", "..", "*", "./*", "/.", "/..",
})
_RM_SYSTEM_DIRS = frozenset({
    "bin", "boot", "dev", "etc", "home", "lib", "lib32", "lib64", "opt",
    "proc", "root", "run", "sbin", "srv", "sys", "usr", "var",
    "system", "library", "applications", "users", "volumes", "private",
    "windows", "program files", "program files (x86)", "programdata",
})
_RM_NAMES = frozenset({"rm", "rmdir", "rd", "del", "erase", "remove-item", "ri"})
_RM_RECURSIVE_FLAGS = frozenset({"--recursive", "-recurse", "-rec", "-r", "/s", "--no-preserve-root"})
_DD_SAFE_DEVICES = ("null", "zero", "stdout", "stderr", "tty", "fd/", "shm/", "full", "random", "urandom")


def _cmd_name(word: str) -> str:
    """The program a command word runs: basename, lower-case, no .exe."""
    w = word.strip("`").lstrip("{")
    if w[:1] == "$" or not w:
        return ""  # dynamic: cannot be named statically
    base = w.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    for suffix in _EXE_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _strip_command_prefixes(seg: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """Drop assignments and run-another-command prefixes from one segment."""
    i, n = 0, len(seg)
    while i < n:
        w, quoted = seg[i]
        if not quoted and (_ASSIGNMENT_WORD_RE.match(w) or w in ("{", "!", "}")):
            i += 1
            continue
        name = _cmd_name(w)
        if name not in _CMD_PREFIX_WORDS:
            break
        argflags = _CMD_PREFIX_WORDS[name]
        i += 1
        while i < n:
            f = seg[i][0]
            if name == "env" and _ASSIGNMENT_WORD_RE.match(f):
                i += 1
            elif f == "--":
                i += 1
                break
            elif (f.startswith("-") and len(f) > 1) or (name in ("start", "call") and f.startswith("/")):
                takes_arg = len(f) == 2 and f[1] in argflags
                i += 2 if takes_arg else 1
            else:
                break
        if name == "timeout" and i < n:
            i += 1  # the duration
        if name == "start" and i < n and seg[i][1]:
            i += 1  # start "title" program
    return seg[i:]


def _iter_commands(command: str, backslash_escapes: bool = True):
    """Yield (argv, piped) for every simple command in `command`.

    argv is [(word, was_quoted)] with prefixes stripped; piped is True
    when the command reads the previous command's output.
    """
    # A backtick is command substitution in POSIX shells: whatever sits
    # inside runs. (PowerShell's backtick escape is undone by _desplice.)
    pairs = _shell_words(command.replace("`", " ; "), backslash_escapes)
    seg: list[tuple[str, bool]] = []
    seps: list[str] = []
    piped = False
    for w, quoted in [*pairs, (";", False)]:
        if not quoted and w in _SHELL_SEPARATORS:
            if seg:
                argv = _strip_command_prefixes(seg)
                if argv:
                    yield argv, piped
                seg, seps = [], []
            seps.append(w)
            continue
        if not seg:
            piped = seps in (["|"], ["|", "&"])
        if not quoted and seg and w[:1] == "{" and "," not in w and "}" not in w:
            # `ForEach-Object {Remove-Item $_}`: a script block starts here.
            argv = _strip_command_prefixes(seg)
            if argv:
                yield argv, piped
            seg, piped = [], False
        seg.append((w, quoted))


def _nested_payloads(argv: list[tuple[str, bool]]) -> list[tuple[str, str]]:
    """Command text this command hands to another shell or interpreter.

    Returns (payload, mode) pairs; mode is "shell", "interp" (a program
    in another language) or "b64" (PowerShell -EncodedCommand).
    """
    name = _cmd_name(argv[0][0])
    words = [w for w, _q in argv[1:]]
    out: list[tuple[str, str]] = []
    if name in _POSIX_SHELL_NAMES:
        for i, w in enumerate(words):
            if w.startswith("--command="):
                out.append((w.split("=", 1)[1], "shell"))
            elif (w == "--command" or (w[:1] == "-" and w[1:2] != "-" and "c" in w[1:])) and i + 1 < len(words):
                out.append((words[i + 1], "shell"))
                break
    elif name in _POWERSHELL_NAMES:
        for i, w in enumerate(words):
            lw = w.lower()
            if lw[:1] in "-/" and len(lw) >= 2:
                flag = "-" + lw[1:]
                if "-encodedcommand".startswith(flag) and i + 1 < len(words):
                    out.append((words[i + 1], "b64"))
                elif "-command".startswith(flag):
                    out.append((" ".join(words[i + 1:]), "shell"))
                    break
                continue
            out.append((" ".join(words[i:]), "shell"))
            break
    elif name == "cmd":
        for i, w in enumerate(words):
            if w.lower() in ("/c", "/k", "/r"):
                out.append((" ".join(words[i + 1:]), "shell"))
                break
    elif name in _EVAL_NAMES:
        out.append((" ".join(words), "shell"))
    elif name == "find":
        for i, w in enumerate(words):
            if w in ("-exec", "-execdir", "-ok", "-okdir"):
                rest = words[i + 1:]
                for stop in ("+",):
                    if stop in rest:
                        rest = rest[: rest.index(stop)]
                out.append((" ".join(rest), "shell"))
    elif name in ("awk", "gawk", "mawk"):
        for w in words:
            if not w.startswith("-"):
                out.append((w, "interp"))
                break
    else:
        key = "python" if _INTERPRETER_NAME_RE.match(name) else name
        flags = _INTERPRETER_FLAGS.get(key)
        if flags:
            for i, w in enumerate(words):
                if "=" in w and w.split("=", 1)[0] in flags:
                    out.append((w.split("=", 1)[1], "interp"))
                elif (w in flags or (key in ("perl", "ruby") and w[:1] == "-" and w[1:2] != "-" and w[-1:] in "eE")) and i + 1 < len(words):
                    out.append((words[i + 1], "interp"))
    return [(p, m) for p, m in out if p.strip()]


def _interp_command_strings(program: str) -> list[str]:
    """String literals of a program text that may be run as a command."""
    if not _INTERP_EXEC_RE.search(program):
        return []
    literals = [m[1:-1] for m in _QUOTED_RUN.findall(program) if len(m) > 2]
    if len(literals) > 1:
        literals.append(" ".join(literals))  # subprocess.run(["rm", "-rf", "/"])
    return literals


def _is_stdin_shell(name: str, words: list[str]) -> bool:
    """True when `name words...` would run whatever arrives on stdin."""
    if name in _EVAL_NAMES:
        return True
    is_interp = bool(_INTERPRETER_NAME_RE.match(name)) or name in _INTERPRETER_FLAGS
    if not (name in _POSIX_SHELL_NAMES or name in _POWERSHELL_NAMES or is_interp):
        return False
    if name in ("su", "runuser"):
        return False
    for w in words:
        if w in ("-", "-s"):
            return True
        if w[:1] == "-" and name in _POWERSHELL_NAMES and "-command".startswith(w.lower()):
            return False
        if w[:1] == "-" and w[1:2] != "-" and "c" in w[1:] and name in _POSIX_SHELL_NAMES:
            return False
        if w[:1] != "-" or (is_interp and w in _INTERPRETER_FLAGS.get(name, ("-c",))):
            return False  # a script file, or an inline program
    return True


def _rm_is_catastrophic(name: str, words: list[str]) -> str | None:
    """A recursive delete aimed at /, the home directory or a system dir."""
    recursive = False
    targets: list[str] = []
    for w in words:
        lw = w.lower()
        if lw in _RM_RECURSIVE_FLAGS or lw.startswith("-recurse"):
            recursive = True
        elif name == "rm" and w[:1] == "-" and w[1:2] != "-":
            recursive = recursive or "r" in lw[1:]
        elif w[:1] == "-" or (name in ("rd", "rmdir", "del", "erase") and re.fullmatch(r"/[a-zA-Z]", w)):
            continue
        else:
            targets.append(w)
    if not recursive:
        return None
    for t in targets:
        norm = t.lower().replace("\\", "/")
        if norm in _RM_ROOT_TARGETS or re.fullmatch(r"[a-z]:/?\*?", norm):
            return t
        m = re.fullmatch(r"(?:[a-z]:)?/([^/]+)(?:/\*?)?", norm)
        if m and m.group(1) in _RM_SYSTEM_DIRS:
            return t
    return None


def _catastrophic_command(argv: list[tuple[str, bool]]) -> str | None:
    """Return the block-list entry this simple command matches, if any."""
    name = _cmd_name(argv[0][0])
    words = [w for w, _q in argv[1:]]
    lwords = [w.lower() for w in words]
    if name in _BLOCKED_COMMAND_WORDS:
        return name
    if name.startswith("mkfs"):
        return "mkfs"
    if name in ("init", "telinit") and lwords[:1] in (["0"], ["6"]):
        return f"init {lwords[0]}"
    if name == "systemctl":
        for w in lwords:
            if w in ("poweroff", "reboot", "halt", "kexec"):
                return w
    if name == "cipher" and any(w.startswith("/w") for w in lwords):
        return "cipher /w"
    if name == "dd":
        for w in lwords:
            if w.startswith("of=/dev/") and not w[8:].startswith(_DD_SAFE_DEVICES):
                return f"dd {w}"
    if name in _RM_NAMES:
        target = _rm_is_catastrophic(name, words)
        if target is not None:
            return f"recursive delete of {target}"
    return None


def _live_block_scan(command: str, depth: int) -> str | None:
    """Error text when an executed command matches the block list."""
    readings = (True, False) if "\\" in command else (True,)
    for reading in readings:
        for argv, piped in _iter_commands(command, reading):
            hit = _catastrophic_command(argv)
            if hit:
                return f"Command blocked (safety): contains '{hit}'"
            name = _cmd_name(argv[0][0])
            if piped and _is_stdin_shell(name, [w for w, _q in argv[1:]]):
                return (
                    f"Command blocked (safety): pipes data into '{name}', which "
                    "runs it as code the command gate cannot inspect. Write the "
                    "script to a file and review it, or pass the command inline"
                )
            if depth >= _MAX_NESTED_SCAN_DEPTH:
                continue
            for payload, mode in _nested_payloads(argv):
                if mode == "b64":
                    decoded = _decode_powershell_base64(payload)
                    subs = [decoded] if decoded else []
                elif mode == "interp":
                    subs = _interp_command_strings(payload)
                else:
                    subs = [payload]
                for sub in subs:
                    ok, tier, err = validate_command_tiered(sub, depth + 1)
                    if not ok and tier == "high":
                        return f"{err} (inside the command given to '{name}')"
    return None


def _validate_command_tiered_once(command: str, depth: int = 0) -> tuple[bool, str, str | None]:
    """Block-list scan that distinguishes real matches from string-literal hits.

    Returns (ok, tier, error_message).
      - ok=True, tier="" — command passes
      - ok=False, tier="high" — a block-list command is actually executed:
        at command position of a segment, or inside the payload of a shell
        / interpreter wrapper (`bash -c`, `python -c`, `eval`, ...).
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

    live = _live_block_scan(command, depth)
    if live:
        return False, "high", live

    cmd_raw = command.strip().lower()
    cmd_stripped = _strip_quoted_strings(cmd_raw)

    scan_literals = bool(_get_config_value("interceptor.scanStringLiterals", False))
    literal_tier = "high" if scan_literals else "low"
    literal_suffix = "" if scan_literals else " inside a string literal"

    for blocked in _HARDCODED_BLOCKS:
        if blocked in cmd_stripped:
            return False, "high", f"Command blocked (safety): contains '{blocked}'"

    # Block-list vocabulary that appears only inside a quoted string.
    for needle in sorted(_WORD_MATCH_BLOCKS):
        pat = _word_boundary_pattern(needle)
        if pat.search(cmd_raw) and not pat.search(cmd_stripped):
            return False, literal_tier, f"Command contains '{needle}'{literal_suffix}"
    for needle in _LITERAL_ONLY_NEEDLES:
        if needle in cmd_raw and needle not in cmd_stripped:
            return False, literal_tier, f"Command contains '{needle}'{literal_suffix}"

    def _classify(needle: str, label: str) -> tuple[bool, str, str | None]:
        # User-configured entries: single words get standalone-token
        # matching so PowerShell verb-Noun pairs ("Format-Table", "-Format")
        # don't trip the block; multi-token entries keep substring semantics.
        if needle in _WORD_MATCH_BLOCKS or re.fullmatch(r"[\w.]+", needle):
            pat = _word_boundary_pattern(needle)
            if pat.search(cmd_stripped):
                return False, "high", f"Command blocked ({label}): contains '{needle}'"
            if pat.search(cmd_raw):
                return False, literal_tier, f"Command contains '{needle}'{literal_suffix}"
            return True, "", None

        if needle in cmd_stripped:
            return False, "high", f"Command blocked ({label}): contains '{needle}'"
        if needle in cmd_raw:
            return False, literal_tier, f"Command contains '{needle}'{literal_suffix}"
        return True, "", None

    blocked_commands = _get_config_value("blockedCommands", [])
    for blocked in blocked_commands:
        ok, tier, err = _classify(str(blocked).lower(), "config")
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


def validate_command_tiered(command: str, _depth: int = 0) -> tuple[bool, str, str | None]:
    """Block-list scan; see _validate_command_tiered_once for the tiers.

    Also scans the de-spliced view (see _desplice) and reports a
    high-tier hit there as high: a spliced keyword is always executed,
    never a string literal. `_depth` is the wrapper-payload nesting level
    (internal).
    """
    result = _validate_command_tiered_once(command, _depth)
    if not result[0] and result[1] == "high":
        return result
    spliced = _desplice(command)
    if spliced != command:
        alt = _validate_command_tiered_once(spliced, _depth)
        if not alt[0] and alt[1] == "high":
            return False, "high", f"{alt[2]} (after removing quote/escape splicing)"
    return result


def detect_delete_intent(command: str, _depth: int = 0) -> tuple[bool, str]:
    """Detect delete intent; also checks the de-spliced view (see _desplice)."""
    hit = _detect_delete_intent_once(command, _depth)
    if hit[0]:
        return hit
    spliced = _desplice(command)
    if spliced != command:
        return _detect_delete_intent_once(spliced, _depth)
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
    (re.compile(r"\[io\.directory\]::delete"),                                                            ".net directory.delete"),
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
    "find -delete":          "high",
    "git clean -f":          "medium",
    "shred":                 "high",
    "truncate -s 0":         "medium",
    "interpreter-delete":    "medium",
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


def _delete_scan_tokens(command: str, depth: int) -> tuple[bool, str]:
    """Delete intent at command position (see _iter_commands).

    Sees what first-word matching on raw text cannot: `(rm x)`, `{ rm x; }`,
    `sudo rm x`, `/bin/rm x`, `\\rm x`, `find . -delete`, `git clean -fd`,
    `shred`, `truncate -s 0`, and payloads handed to another shell or
    interpreter. Words inside quoted arguments (`echo "rm"`, `git commit -m
    "rm old file"`) and plain arguments (`grep rm file`) are not commands
    and do not match.
    """
    readings = (True, False) if "\\" in command else (True,)
    for reading in readings:
        for argv, _piped in _iter_commands(command, reading):
            name = _cmd_name(argv[0][0])
            words = [w for w, _q in argv[1:]]
            if name in _DELETE_KEYWORDS:
                return True, name
            if name == "find" and "-delete" in words:
                return True, "find -delete"
            if name == "shred":
                return True, "shred"
            if name == "truncate" and re.search(r"(?:^| )(?:-s ?|--size[= ])0\b", " ".join(words)):
                return True, "truncate -s 0"
            if name == "git":
                positional = [w for w in words if w[:1] != "-"]
                if positional[:1] == ["clean"]:
                    flags = [w for w in words if w[:1] == "-"]
                    force = any(w == "--force" or (w[1:2] != "-" and "f" in w) for w in flags)
                    dry = any(w == "--dry-run" or (w[1:2] != "-" and "n" in w) for w in flags)
                    if force and not dry:
                        return True, "git clean -f"
            if depth >= _MAX_NESTED_SCAN_DEPTH:
                continue
            for payload, mode in _nested_payloads(argv):
                if mode == "b64":
                    decoded = _decode_powershell_base64(payload)
                    if decoded:
                        is_del, kw = detect_delete_intent(decoded, depth + 1)
                        if is_del:
                            return True, f"encodedcommand:{kw}"
                    continue
                if mode == "interp":
                    if _INTERP_DELETE_RE.search(payload):
                        return True, "interpreter-delete"
                    subs = _interp_command_strings(payload)
                else:
                    subs = [payload]
                for sub in subs:
                    is_del, kw = detect_delete_intent(sub, depth + 1)
                    if is_del:
                        return True, kw
    return False, ""


def _detect_delete_intent_once(command: str, depth: int = 0) -> tuple[bool, str]:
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
    return _delete_scan_tokens(command, depth)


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
        from sassymcp._paths import (
            BROWSER_DIR,
            CONFIG_FILE,
            HOME,
            LICENSE_FILE,
            OAUTH_FILE,
            SSL_KEY,
            TOKENS_FILE,
        )
        roots += [
            TOKENS_FILE, LICENSE_FILE, BROWSER_DIR,
            # OAuth client/refresh-token store, TLS private key, the config
            # file (auth and remote-policy fields), the control-panel bearer
            # token, the license-activation secret.
            OAUTH_FILE, SSL_KEY, CONFIG_FILE,
            HOME / "control_panel.token", HOME / "lemonsqueezy.json",
            HOME / "sbrowser_client.key",  # what Sassy Browser knows this client by
        ]
        # The audit trail (commands, paths, arguments), with its rotations.
        for stem in ("audit.log", "audit.jsonl"):
            roots.append(HOME / stem)
            roots += [HOME / f"{stem}.{i}" for i in range(1, 6)]
    except Exception:
        pass
    # Sassy Browser's MCP token, in the per-OS config directory.
    appdata = os.environ.get("APPDATA")
    xdg = os.environ.get("XDG_CONFIG_HOME")
    for config_dir in (
        Path(xdg) if xdg else home / ".config",
        home / ".config",
        home / "Library" / "Application Support",
        Path(appdata) if appdata else home / "AppData" / "Roaming",
    ):
        roots.append(config_dir / "SassyBrowser" / "mcp_token.txt")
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
