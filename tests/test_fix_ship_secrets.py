# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Secrets saved through the setup wizard stay out of the process environment
(every spawned process would inherit them), the GitHub client follows a
rotated token, and the SSH test speaks the right client's flags."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest

from sassymcp.modules import _github_client as ghc
from sassymcp.modules import setup_wizard as sw

SECRET_VARS = ("GITHUB_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN", "SSH_PASS",
               "SSH_HOST", "SSH_USER", "SSH_KEY", "SSH_SESSION")


class _Server:
    def __init__(self):
        self.tools = {}

    def tool(self, *a, **k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def tools(monkeypatch, tmp_path):
    for var in SECRET_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ghc, "_session_token", None)
    monkeypatch.setattr(ghc, "_client", None)
    monkeypatch.setattr(sw, "_SESSION_SECRETS", {})
    monkeypatch.setattr(sw, "_CONFIG_FILE", tmp_path / "config.json")
    from sassymcp.modules import linux
    monkeypatch.setattr(linux, "_env_ssh_pass", linux._env_ssh_pass)  # restored after the test
    server = _Server()
    sw.register(server)
    return server.tools


def _child_env_has(name: str) -> bool:
    out = subprocess.run([sys.executable, "-c", f"import os; print({name!r} in os.environ)"],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip() == "True"


def _fake_github(monkeypatch):
    import httpx

    class _R:
        status_code = 200
        headers = {"x-oauth-scopes": "repo"}

        def json(self):
            return {"login": "octo"}

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _R())


def test_saved_github_token_is_not_put_in_the_environment(tools, monkeypatch):
    _fake_github(monkeypatch)
    result = tools["sassy_setup_github"](action="save_token", token="ghp_" + "a" * 36)
    assert result["status"] == "saved"
    assert "GITHUB_TOKEN" not in os.environ
    assert not _child_env_has("GITHUB_TOKEN"), "a spawned process inherited the token"
    assert ghc.get_client()._headers["Authorization"] == "token ghp_" + "a" * 36
    assert tools["sassy_setup_github"](action="check")["status"] == "configured"


def test_github_client_is_rebuilt_when_the_token_is_rotated(tools, monkeypatch):
    _fake_github(monkeypatch)
    tools["sassy_setup_github"](action="save_token", token="ghp_" + "a" * 36)
    old = ghc.get_client()
    assert ghc.get_client() is old  # stable while the token is unchanged

    tools["sassy_setup_github"](action="save_token", token="ghp_" + "b" * 36)
    new = ghc.get_client()
    assert new is not old
    assert new._headers["Authorization"] == "token ghp_" + "b" * 36


def test_github_client_follows_an_exported_token_too(tools, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_env_one")
    first = ghc.get_client()
    assert first._headers["Authorization"] == "token ghp_env_one"
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_env_two")
    assert ghc.get_client()._headers["Authorization"] == "token ghp_env_two"
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(RuntimeError):
        ghc.get_client()


def test_saved_ssh_password_is_not_put_in_the_environment(tools):
    result = asyncio.run(tools["sassy_setup_ssh"](
        action="save", host="box.example", user="me", password="hunter2"))
    assert result["status"] == "saved" and result["password_set"] is True
    assert "SSH_PASS" not in os.environ
    assert not _child_env_has("SSH_PASS"), "a spawned process inherited the password"
    assert sw.get_secret("SSH_PASS") == "hunter2"
    # the consumer of the password still gets it
    from sassymcp.modules import linux
    assert linux._env_ssh_pass() == "hunter2"
    check = asyncio.run(tools["sassy_setup_ssh"](action="check"))
    assert "hunter2" not in str(check)


def test_an_exported_ssh_password_is_still_read(tools, monkeypatch):
    monkeypatch.setenv("SSH_PASS", "from-env")
    assert sw.get_secret("SSH_PASS") == "from-env"


def test_openssh_test_command_has_no_plink_flags():
    built = sw._ssh_test_command("/usr/bin/ssh", windows=False, host="box", user="me", key="/k")
    argv = built["argv"]
    assert "-ssh" not in argv and "-batch" not in argv and "-load" not in argv
    assert argv[0] == "/usr/bin/ssh" and argv[1:3] == ["-i", "/k"]
    joined = " ".join(argv)
    assert "-o BatchMode=yes" in joined and "-o ConnectTimeout=5" in joined
    assert argv[-4:] == ["--", "me@box", "echo", "SassyMCP_SSH_OK"]
    assert built["stdin"] is None and built["env"] is None


def test_openssh_session_is_a_host_alias_not_a_plink_load():
    argv = sw._ssh_test_command("ssh", windows=False, session="prod")["argv"]
    assert "-load" not in argv and argv[-4:] == ["--", "prod", "echo", "SassyMCP_SSH_OK"]


def test_openssh_password_goes_through_sshpass_env_of_that_child_only(monkeypatch):
    monkeypatch.delenv("SSHPASS", raising=False)
    built = sw._ssh_test_command("ssh", windows=False, host="box", user="me",
                                 password="hunter2", sshpass="/usr/bin/sshpass")
    assert built["argv"][:3] == ["/usr/bin/sshpass", "-e", "ssh"]
    assert "hunter2" not in built["argv"] and "BatchMode=yes" not in " ".join(built["argv"])
    assert built["env"]["SSHPASS"] == "hunter2" and "SSHPASS" not in os.environ
    missing = sw._ssh_test_command("ssh", windows=False, host="box", user="me", password="x")
    assert "sshpass" in missing["error"]


def test_plink_test_command_is_unchanged():
    built = sw._ssh_test_command("plink.exe", windows=True, host="box", user="me", password="pw")
    assert built["argv"] == ["plink.exe", "-ssh", "-batch", "me@box", "echo", "SassyMCP_SSH_OK"]
    assert built["stdin"] == b"pw\n"
    loaded = sw._ssh_test_command("plink.exe", windows=True, session="prod")["argv"]
    assert loaded[:5] == ["plink.exe", "-ssh", "-batch", "-load", "prod"]


@pytest.mark.skipif(os.name == "nt", reason="exercises the POSIX OpenSSH branch")
def test_ssh_test_action_runs_openssh_with_openssh_flags(tools, monkeypatch, tmp_path):
    """End to end: the argv that reaches the ssh binary on POSIX."""
    log = tmp_path / "argv.txt"
    fake = tmp_path / "ssh"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{log}"\necho SassyMCP_SSH_OK\n')
    fake.chmod(0o755)
    monkeypatch.setenv("SSH_CLIENT_PATH", str(fake))
    asyncio.run(tools["sassy_setup_ssh"](action="save", host="box.example", user="me", key="/k"))
    result = asyncio.run(tools["sassy_setup_ssh"](action="test"))
    assert result["status"] == "connected", result
    argv = log.read_text().split("\n")
    assert "-ssh" not in argv and "-batch" not in argv
    assert "BatchMode=yes" in argv and "ConnectTimeout=5" in argv
