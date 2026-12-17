"""Strict allowlist validation for identifiers that cross trust boundaries.

Project names, crosslink channels, session/peer ids and memory keys end up
in places that are not SQL parameters: launch lines handed to a shell
(`JOINT_CHANNEL=<channel>`), PowerShell session names, environment variables
read by hermes_node.py, log lines and file-ish keys. A channel named
"joint\\n$(calc)" was accepted and persisted on 2026-12-09. Escaping each of
those sinks separately is how one gets missed, so the rule is enforced once,
at the store layer, with an allowlist:

    names (project, channel, session id): ^[a-z0-9][a-z0-9_-]{0,63}$
    memory keys:                          ^[a-z0-9][a-z0-9_.-]{0,127}$

Memory keys are longer because they are composites
(task_<concept>_<project>_state) and allow '.' for version-style concepts.

Validation is a refusal, never a silent rewrite: normalising "Foo Bar" to
"foo-bar" behind the caller's back would make two different inputs collide
on one key. Callers that DERIVE a name from free text (the handoff key from
the task description) use slugify(), which is explicit about doing that.
"""

from __future__ import annotations

import re

NAME_MAX = 64
KEY_MAX = 128

# \Z, not $: in Python `$` also matches before a trailing "\n", which would
# let "joint\n" through fullmatch-less code. fullmatch is used anyway.
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


class InvalidNameError(ValueError):
    """Raised when an identifier fails the allowlist."""


def _describe(value: object) -> str:
    # repr() so control characters show as \n, \x1b etc. in the error and
    # never reach a log line or a client terminal raw. Truncated so a
    # multi-MB value cannot bloat the error.
    r = repr(value)
    return r if len(r) <= 80 else r[:77] + "..."


def validate_name(value: object, kind: str = "name", *, allow_empty: bool = False) -> str:
    """Return value if it is a valid project/channel/session name, else raise.

    kind is used only in the error message ("project", "channel", ...).
    allow_empty: True where the empty string means "unset" (an optional
    project filter), never where it would be stored as an identifier.
    """
    if not isinstance(value, str):
        raise InvalidNameError(f"{kind} must be a string, got {type(value).__name__}")
    if value == "" and allow_empty:
        return value
    if not _NAME_RE.fullmatch(value):
        raise InvalidNameError(
            f"invalid {kind} {_describe(value)}: must match "
            f"^[a-z0-9][a-z0-9_-]{{0,{NAME_MAX - 1}}}$ "
            "(lowercase letters, digits, '_' and '-'; 1-64 chars; starts with a letter or digit)"
        )
    return value


def validate_key(value: object, kind: str = "memory key") -> str:
    """Return value if it is a valid memory key, else raise."""
    if not isinstance(value, str):
        raise InvalidNameError(f"{kind} must be a string, got {type(value).__name__}")
    if not _KEY_RE.fullmatch(value):
        raise InvalidNameError(
            f"invalid {kind} {_describe(value)}: must match "
            f"^[a-z0-9][a-z0-9_.-]{{0,{KEY_MAX - 1}}}$ "
            "(lowercase letters, digits, '_', '-' and '.'; 1-128 chars)"
        )
    return value


def is_valid_name(value: object) -> bool:
    return isinstance(value, str) and _NAME_RE.fullmatch(value) is not None


def slugify(text: str, max_len: int = 40, fallback: str = "task") -> str:
    """Derive a valid name fragment from free text: lowercase, runs of
    anything outside [a-z0-9] become '_', trimmed, capped. Never empty."""
    s = _SLUG_STRIP.sub("_", (text or "").lower()).strip("_")[:max_len].strip("_")
    return s or fallback
