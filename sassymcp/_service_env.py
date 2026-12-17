# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC. All rights reserved.
# Proprietary source. This notice is Copyright Management Information (17 U.S.C. 1202); removal or alteration prohibited.
"""Detect a systemd-run SassyMCP service whose token source differs
from the invoking shell's.

Problem: the hardened systemd unit sets ``SASSYMCP_HOME`` (e.g.
``/var/lib/sassymcp-data``) and may set ``SASSYMCP_AUTH_TOKEN`` via a
drop-in. The running server therefore reads
``$SASSYMCP_HOME/tokens.json`` — or the env token, which wins — while
``sassymcp show-token`` / ``generate-token`` in a user shell resolve
``~/.sassymcp/tokens.json`` and silently print/write a file the server
never reads. The operator pastes a real-looking token and gets 401s.

This module asks systemd (``systemctl show sassymcp``) what
environment the service actually runs with and compares it against the
shell's resolution, so the CLI can warn loudly and point at the
effective source. Linux-only and fully guarded: any failure (no
systemd, no unit, timeout) returns ``None`` and the CLI behaves as
before. Token *values* from the service environment are never
returned to callers or printed — only whether one is set.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

UNIT = "sassymcp"


def parse_systemctl_show(text: str) -> dict[str, str]:
    """Parse ``systemctl show`` output into a property dict.

    Only single-line ``Key=Value`` properties are kept; the
    ``Environment=`` value (space-separated, possibly quoted
    assignments) is returned raw for :func:`parse_environment`.
    """
    props: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            props[key.strip()] = value.strip()
    return props


def parse_environment(value: str) -> dict[str, str]:
    """Parse systemd's ``Environment=`` value into a dict.

    systemd prints assignments space-separated, quoting values that
    contain spaces (``KEY="a b"``). ``shlex`` handles both forms.
    Malformed fragments are skipped, never raised.
    """
    env: dict[str, str] = {}
    try:
        parts = shlex.split(value)
    except ValueError:
        parts = value.split()
    for part in parts:
        if "=" in part:
            key, _, val = part.partition("=")
            env[key] = val
    return env


def detect_service_env(runner=None) -> dict[str, str] | None:
    """Return the sassymcp systemd unit's environment, or ``None``.

    ``None`` on non-Linux, when systemd/the unit is absent, or on any
    error. ``runner`` is injectable for tests; it receives the argv
    list and returns an object with ``returncode``/``stdout``.
    """
    if not sys.platform.startswith("linux"):
        return None
    argv = [
        "systemctl", "show", UNIT,
        "--property=LoadState,Environment",
    ]
    try:
        if runner is not None:
            result = runner(argv)
        else:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=5,
                check=False,
            )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    props = parse_systemctl_show(result.stdout or "")
    if props.get("LoadState") not in (None, "loaded"):
        return None
    return parse_environment(props.get("Environment", ""))


@dataclass
class TokenSourceReport:
    """Shell-vs-service token source comparison (no token values)."""

    shell_tokens_file: Path
    shell_env_token_set: bool
    service_env: dict[str, str] | None = None
    server_tokens_file: Path | None = None
    server_env_token_set: bool = False
    mismatch: bool = False
    warnings: list[str] = field(default_factory=list)


def compare_token_sources(
    shell_tokens_file: Path,
    shell_env: dict[str, str] | None = None,
    service_env: dict[str, str] | None = None,
) -> TokenSourceReport:
    """Compare where this shell looks vs where the service looks.

    ``service_env=None`` means "no service detected" (not "detect
    now") so callers/tests stay explicit. A mismatch is: the service
    sets ``SASSYMCP_AUTH_TOKEN`` the shell doesn't have, or the
    service's ``SASSYMCP_HOME`` resolves to a different tokens.json
    than the shell's.
    """
    shell_env = os.environ if shell_env is None else shell_env
    report = TokenSourceReport(
        shell_tokens_file=Path(shell_tokens_file),
        shell_env_token_set=bool(shell_env.get("SASSYMCP_AUTH_TOKEN")),
        service_env=service_env,
    )
    if service_env is None:
        return report

    report.server_env_token_set = bool(
        service_env.get("SASSYMCP_AUTH_TOKEN"))
    service_home = service_env.get("SASSYMCP_HOME")
    if service_home:
        report.server_tokens_file = (
            Path(os.path.expandvars(service_home)).expanduser()
            / "tokens.json"
        )
    else:
        # No SASSYMCP_HOME in the unit: the service resolves
        # ~/.sassymcp under its own user's home, which we cannot
        # know from here; only the env-token check below applies.
        report.server_tokens_file = None

    if report.server_env_token_set and not report.shell_env_token_set:
        report.mismatch = True
        report.warnings.append(
            "WARNING: the running sassymcp service sets "
            "SASSYMCP_AUTH_TOKEN in its systemd environment. That env "
            "token overrides tokens.json, so tokens shown/written "
            "here will NOT authenticate against the service. Read "
            "the value from the unit drop-in (e.g. "
            "`systemctl cat sassymcp`) or unset it there and use "
            "tokens.json."
        )
    if (
        report.server_tokens_file is not None
        and report.server_tokens_file != report.shell_tokens_file
    ):
        report.mismatch = True
        report.warnings.append(
            "WARNING: the running sassymcp service uses "
            f"SASSYMCP_HOME={service_home}, so it reads tokens from "
            f"{report.server_tokens_file} — not "
            f"{report.shell_tokens_file}, which this shell resolves. "
            "Tokens shown/written here will NOT authenticate against "
            "the service. Re-run with "
            f"SASSYMCP_HOME={service_home} (sudo if the directory "
            "is service-owned)."
        )
    return report


def warn_on_token_source_mismatch(shell_tokens_file: Path) -> TokenSourceReport:
    """Detect + compare + print warnings to stderr. Returns report."""
    report = compare_token_sources(
        shell_tokens_file, service_env=detect_service_env())
    for warning in report.warnings:
        print(warning, file=sys.stderr)
    return report
