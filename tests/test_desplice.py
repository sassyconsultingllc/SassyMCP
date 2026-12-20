# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Quote/escape splicing must not hide a blocked or delete command.

`r""m -rf /` and friends run `rm -rf /` in the shell, while the block list
and the delete detector matched words and saw nothing.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from sassymcp.modules._security import (
    _desplice,
    detect_delete_intent,
    validate_command_tiered,
)

SPLICED_RM = [
    'r""m -rf /',
    "r''m -rf /",
    "'r'm -rf /",
    'r"m" -rf /',
    "r\\m -rf /",
    "r^m -rf /",
    "r`m -rf /",
]


@pytest.mark.parametrize("command", SPLICED_RM)
def test_spliced_rm_is_blocked_high(command):
    ok, tier, _err = validate_command_tiered(command)
    assert (ok, tier) == (False, "high"), command


@pytest.mark.parametrize("command", SPLICED_RM)
def test_spliced_rm_is_seen_as_delete(command):
    assert detect_delete_intent(command)[0] is True, command


@pytest.mark.parametrize("command", [
    'echo "format the disk"',
    "C:\\Windows\\System32\\cmd.exe /c ver",
    'dir "C:\\Program Files"',
    'git commit -m "fix: rm stale file"',
    "grep -P '\\bword' file.txt",
    "ls -la",
])
def test_honest_commands_are_not_respliced(command):
    # Unchanged view means no second scan, so no new verdicts.
    assert _desplice(command) == command


def test_string_literal_downgrade_still_applies():
    ok, tier, _err = validate_command_tiered('echo "rm -rf / is dangerous"')
    assert tier != "high" or ok
