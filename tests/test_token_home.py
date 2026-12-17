# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC. All rights reserved.
# Proprietary source. This notice is Copyright Management Information (17 U.S.C. 1202); removal or alteration prohibited.
"""Token-home mismatch warning + tokens.json hot-reload (1.21.2).

Regression: systemd service with SASSYMCP_HOME=/var/lib/sassymcp-data
read a different tokens.json than `show-token` in a user shell, which
silently printed a token the server rejected. And rotation required
a restart because tokens loaded once at startup.
"""
import asyncio
import json
import os
from pathlib import Path

import pytest

from sassymcp._service_env import (
    compare_token_sources,
    detect_service_env,
    parse_environment,
    parse_systemctl_show,
)

SHELL_FILE = Path("/home/op/.sassymcp/tokens.json")


def test_parse_systemctl_show_and_environment():
    props = parse_systemctl_show(
        "LoadState=loaded\n"
        'Environment=SASSYMCP_HOME=/var/lib/sassymcp-data '
        'SASSYMCP_AUTH_TOKEN=secret-value OTHER="a b"\n'
    )
    assert props["LoadState"] == "loaded"
    env = parse_environment(props["Environment"])
    assert env["SASSYMCP_HOME"] == "/var/lib/sassymcp-data"
    assert env["OTHER"] == "a b"


def test_mismatch_service_home_differs():
    report = compare_token_sources(
        SHELL_FILE, shell_env={},
        service_env={"SASSYMCP_HOME": "/var/lib/sassymcp-data"},
    )
    assert report.mismatch
    assert report.server_tokens_file == Path(
        "/var/lib/sassymcp-data/tokens.json")
    assert any("/var/lib/sassymcp-data" in w for w in report.warnings)


def test_mismatch_service_env_token_not_leaked():
    report = compare_token_sources(
        SHELL_FILE, shell_env={},
        service_env={"SASSYMCP_AUTH_TOKEN": "do-not-print-me"},
    )
    assert report.mismatch
    assert report.server_env_token_set
    assert all("do-not-print-me" not in w for w in report.warnings)


def test_no_mismatch_when_aligned_or_no_service():
    assert not compare_token_sources(
        SHELL_FILE, shell_env={}, service_env=None).mismatch
    assert not compare_token_sources(
        SHELL_FILE, shell_env={},
        service_env={"SASSYMCP_HOME": "/home/op/.sassymcp"},
    ).mismatch


def test_detect_service_env_guarded():
    class R:
        returncode = 0
        stdout = ("LoadState=loaded\n"
                  "Environment=SASSYMCP_HOME=/var/lib/sassymcp-data\n")

    env = detect_service_env(runner=lambda argv: R())
    if env is not None:  # None off-Linux
        assert env["SASSYMCP_HOME"] == "/var/lib/sassymcp-data"

    def boom(argv):
        raise FileNotFoundError("systemctl")

    assert detect_service_env(runner=boom) is None


def _write_tokens(path: Path, token: str):
    path.write_text(json.dumps({"tokens": [{
        "token": token, "client_id": "default",
        "scopes": ["read", "write", "admin"],
    }]}), encoding="utf-8")
    os.chmod(path, 0o600)


@pytest.fixture()
def verifier(tmp_path, monkeypatch):
    import sassymcp.auth as auth

    tokens_file = tmp_path / "tokens.json"
    monkeypatch.setattr(auth, "_TOKENS_FILE", tokens_file)
    monkeypatch.delenv("SASSYMCP_AUTH_TOKEN", raising=False)
    _write_tokens(tokens_file, "a" * 32)
    return auth.SassyTokenVerifier(), tokens_file


def test_hot_reload_rotation(verifier):
    v, tokens_file = verifier
    run = asyncio.run
    assert run(v.verify_token("a" * 32)) is not None
    _write_tokens(tokens_file, "b" * 40)  # rotate, size changes too
    assert run(v.verify_token("b" * 40)) is not None
    assert run(v.verify_token("a" * 32)) is None


def test_hot_reload_corrupt_keeps_last_known(verifier):
    v, tokens_file = verifier
    tokens_file.write_text("{not json", encoding="utf-8")
    os.chmod(tokens_file, 0o600)
    assert asyncio.run(v.verify_token("a" * 32)) is not None


def test_env_token_precedence_and_file_still_works(
        tmp_path, monkeypatch):
    import sassymcp.auth as auth

    tokens_file = tmp_path / "tokens.json"
    _write_tokens(tokens_file, "f" * 32)
    monkeypatch.setattr(auth, "_TOKENS_FILE", tokens_file)
    monkeypatch.setenv("SASSYMCP_AUTH_TOKEN", "e" * 32)
    v = auth.SassyTokenVerifier()
    env_hit = asyncio.run(v.verify_token("e" * 32))
    assert env_hit is not None and env_hit.client_id == "static-env"
    file_hit = asyncio.run(v.verify_token("f" * 32))
    assert file_hit is not None and file_hit.client_id == "default"
