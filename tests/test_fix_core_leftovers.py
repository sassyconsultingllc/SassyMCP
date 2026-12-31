# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Leftovers from the hardening pass: allowedDirectories can only be
narrowed, sassy_permission confirms every loosening change, sftp batch
files are refused, and sudo/env options do not hide an assignment.

Run: pytest tests/test_fix_core_leftovers.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from sassymcp.modules._security import detect_ssh_exec_option, validate_command_tiered


@pytest.fixture
def tools(monkeypatch):
    from sassymcp.modules import runtime_config as rc

    store = dict(rc._DEFAULTS)
    monkeypatch.setattr(rc, "_config", store)
    monkeypatch.setattr(rc, "_save", lambda: None)

    registered = {}

    class _Server:
        def tool(self):
            def deco(fn):
                registered[fn.__name__] = fn
                return fn
            return deco

    rc.register(_Server())
    return registered, store


# ── allowedDirectories ───────────────────────────────────────────────
def test_allowed_directories_cannot_be_emptied_or_widened(tools, tmp_path):
    t, store = tools
    inside = tmp_path / "project" / "src"
    inside.mkdir(parents=True)
    root = str(tmp_path / "project")
    assert json.loads(t["sassy_set_config"]("allowedDirectories", json.dumps([root])))["new"] == [root]

    for wider in ("[]", json.dumps([root, "/"]), json.dumps([str(tmp_path)]),
                  json.dumps([root + "/../other"])):
        out = t["sassy_set_config"]("allowedDirectories", wider)
        assert out.startswith("Refused:"), out
        assert "Control Panel" in out and "config.json" in out
        assert store["allowedDirectories"] == [root]

    out = t["sassy_set_config"]("allowedDirectories", json.dumps([str(inside)]))
    assert json.loads(out)["new"] == [str(inside)]


# ── sassy_permission ─────────────────────────────────────────────────
def test_loosening_the_mode_needs_confirmation(tools):
    t, store = tools
    perm = t["sassy_permission"]
    for mode in ("confirm", "sandbox", "bypass"):
        out = perm(action="set_mode", mode=mode)
        assert out.startswith("Refused:") and "confirm='YES'" in out, out
        assert store["permission.mode"] == ""
    assert json.loads(perm(action="set_mode", mode="sandbox", confirm="YES"))["value"] == "sandbox"
    # toward strict: no confirmation
    assert json.loads(perm(action="set_mode", mode="confirm"))["value"] == "confirm"
    assert json.loads(perm(action="set_mode", mode="strict"))["value"] == "strict"


def test_clearing_the_mode_is_judged_by_what_it_falls_back_to(tools):
    t, store = tools
    perm = t["sassy_permission"]
    store["permission.mode"] = "strict"
    store["interceptor.destructiveAction"] = "confirm"
    assert perm(action="set_mode", mode="").startswith("Refused:")
    assert store["permission.mode"] == "strict"
    store["interceptor.destructiveAction"] = "block"
    assert json.loads(perm(action="set_mode", mode=""))["value"] == "(cleared)"


def test_only_deny_rules_skip_confirmation(tools):
    t, store = tools
    perm = t["sassy_permission"]
    for action in ("allow", "ask"):
        out = perm(action="add_rule", rule=json.dumps({"action": action, "tool": "sassy_shell"}))
        assert out.startswith("Refused:"), out
    assert store["permission.rules"] == []
    deny = {"action": "deny", "tool": "sassy_shell", "command": "rm"}
    assert json.loads(perm(action="add_rule", rule=json.dumps(deny)))["added"] == deny
    assert perm(action="clear_rules").startswith("Refused:")


def test_removing_the_last_sandbox_root_needs_confirmation(tools):
    t, store = tools
    perm = t["sassy_permission"]
    store["permission.sandboxRoots"] = ["/a", "/b"]
    assert json.loads(perm(action="remove_root", path="/a"))["sandboxRoots"] == ["/b"]
    assert perm(action="remove_root", path="/b").startswith("Refused:")
    assert store["permission.sandboxRoots"] == ["/b"]
    assert json.loads(perm(action="remove_root", path="/b", confirm="YES"))["sandboxRoots"] == []


# ── ssh guard ────────────────────────────────────────────────────────
@pytest.mark.parametrize("command", [
    "sftp -b /tmp/cmds u@h",
    "sftp -vb /tmp/cmds u@h",
    "sftp -b- u@h",
    "psftp u@h -b cmds.txt",
    "sudo -u x GIT_SSH=/tmp/evil git fetch",
    "sudo --user x GIT_SSH=/tmp/evil git fetch",
    "doas -u x LD_PRELOAD=/tmp/e.so ls",
    "sudo -u x env -u FOO GIT_SSH_COMMAND=/tmp/evil git pull",
    "/usr/bin/env GIT_SSH=/tmp/evil git pull",
])
def test_refused(command):
    hit, label, _detail = detect_ssh_exec_option(command)
    assert hit, command
    assert label.startswith("ssh-exec-option:")
    assert validate_command_tiered(command)[0] is False


@pytest.mark.parametrize("command", [
    "sftp u@h",
    "sftp -P 2222 u@h",
    "scp -B a u@h:b",
    "sudo -u postgres psql",
    "sudo -u x git fetch",
    "sudo -u x GIT_SSH=ssh git fetch",
    "sudo -E apt install x",
    "env FOO=bar ls",
])
def test_ordinary_use_still_passes(command):
    assert detect_ssh_exec_option(command)[0] is False, command
