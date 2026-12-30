# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""SSH local-execution guard: spellings and sibling programs that passed.

Run: pytest tests/test_fix_core_ssh_guard.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from sassymcp.modules._security import detect_ssh_exec_option, validate_command_tiered

REFUSED = [
    # option keyword spellings ssh itself accepts
    "ssh -o =ProxyCommand=calc u@h",
    "ssh -o '\"ProxyCommand\" calc' u@h",
    "ssh -o '\"Include\" /tmp/evil' u@h",
    "ssh -o '\"LocalCommand\" calc' u@h",
    "ssh -o '\"KnownHostsCommand\" calc' u@h",
    "ssh -o '\"PKCS11Provider\" /tmp/e.so' u@h",
    "ssh -o 'Match exec \"calc\"' u@h",
    # arguments the shell rewrites before ssh sees them
    "A=-o; ssh $A Proxy''Command=calc u@h",
    "ssh $SSH_OPTS u@h",
    "ssh $(cat /tmp/opts) u@h",
    "ssh @a u@h",
    "ssh -o {Proxy,}Command=calc u@h",
    "/usr/bin/ss? -o Proxy''Command=calc u@h",
    'ssh -Zo Proxy""Command=calc u@h',
    "ssh -o Proxy\\\nCommand=calc u@h",
    # sibling programs that run a local command
    "scp -S /tmp/evil a u@h:b",
    "sftp -S /tmp/evil u@h",
    'sftp -D "/bin/sh -c id"',
    "scp -D /tmp/evil a u@h:b",
    "rsync -e /tmp/evil a u@h:b",
    "rsync --rsh=/tmp/evil a u@h:b",
    "rsync -avze /tmp/evil a u@h:b",
    "git -c core.sshCommand=/tmp/evil fetch",
    "GIT_SSH=/tmp/evil git fetch",
    "GIT_SSH_COMMAND=... git fetch",
    'GIT_SSH_COMMAND="/tmp/evil" git fetch',
    'git fetch "ext::sh -c id"',
    "plink -load evilsession",
    "LD_PRELOAD=/tmp/e.so ssh u@h",
    "export SSH_ASKPASS=/tmp/e",
]

ALLOWED = [
    "ssh -o BatchMode=yes -o ConnectTimeout=5 user@host uptime",
    "ssh -p 2222 -i ~/.ssh/id_ed25519 u@h 'ls -la'",
    "scp -P 22 a u@h:b",
    "rsync -avz -e ssh a u@h:b",
    'rsync -avz -e "ssh -p 2222" a u@h:b',
    "git fetch origin",
    "git push",
    "git -c user.name=x commit -m y",
    'GIT_SSH_COMMAND="ssh -i ~/.ssh/k" git fetch',
    "rsync -av --exclude node_modules a b",
    "ssh -i $HOME/.ssh/id u@h uptime",
    'ssh "user@$HOST" uptime',
    "ssh u@h 'echo $HOME'",
    "env | grep LD_PRELOAD",
    "export PATH=$PATH:/x",
    # a dynamic command word is only a guess at ssh: not held to the
    # substitution and unknown-flag rules
    "$EDITOR --version",
    "$PY -m pytest -x $ARGS",
]


@pytest.mark.parametrize("command", REFUSED)
def test_refused_at_high_tier(command):
    ok, tier, err = validate_command_tiered(command)
    assert (ok, tier) == (False, "high"), f"gate allowed: {command!r}"
    assert err and "ProxyJump" in err


@pytest.mark.parametrize("command", ALLOWED)
def test_ordinary_use_still_passes(command):
    hit, label, _detail = detect_ssh_exec_option(command)
    assert hit is False, f"false positive ({label}): {command}"
    assert validate_command_tiered(command)[0] is True


def test_labels():
    assert detect_ssh_exec_option("ssh -o =ProxyCommand=c u@h")[1] == "ssh-exec-option:proxycommand"
    assert detect_ssh_exec_option("ssh $OPTS u@h")[1] == "ssh-exec-option:substitution"
    assert detect_ssh_exec_option("ssh -Z u@h")[1] == "ssh-exec-option:unknown-flag"
    assert detect_ssh_exec_option("scp -S /x a b")[1] == "ssh-exec-option:program"
    assert detect_ssh_exec_option("rsync -e /x a b")[1] == "ssh-exec-option:rsync-rsh"
    assert detect_ssh_exec_option("LD_PRELOAD=/x ls")[1] == "ssh-exec-option:env"
