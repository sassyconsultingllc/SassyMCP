# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Installer: the user's original config survives repeated installs, JSONC
configs keep their comments, uninstall cleans up what install deployed, and
the wizard only offers clients the installer knows."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from sassymcp import _cli_wizard as wiz
from sassymcp import install as inst
from sassymcp.install import ClientInfo, deploy_skill, main, patch_client, remove_skill, unpatch_client

EXE = Path("C:/sassy/sassymcp.exe")


def _client(tmp_path: Path, schema="mcpServers", short="cursor", name="test_config.json") -> ClientInfo:
    return ClientInfo(name="Test Client", short_name=short, config_path=tmp_path / name,
                      schema=schema, detected=True)


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


# --- backups ---------------------------------------------------------------

def test_second_install_keeps_the_original_backup(tmp_path):
    client = _client(tmp_path)
    original = json.dumps({"mcpServers": {"mine": {"command": "x"}}})
    client.config_path.write_text(original)

    first = patch_client(client, Path("C:/a/sassymcp.exe"))
    second = patch_client(client, Path("C:/b/sassymcp.exe"))

    assert first.backup_path != second.backup_path
    assert first.backup_path.read_text() == original
    assert "C:/a/sassymcp.exe" in second.backup_path.read_text()


def test_backups_are_pruned_to_oldest_plus_newest_three(tmp_path):
    client = _client(tmp_path)
    original = json.dumps({"mcpServers": {}})
    client.config_path.write_text(original)
    results = [patch_client(client, Path(f"C:/v{i}/sassymcp.exe")) for i in range(7)]

    backups = inst._backups_of(client.config_path)
    assert len(backups) == 4
    assert backups[0].read_text() == original, "the pre-sassymcp original is never pruned"
    assert [b.name for b in backups[1:]] == [r.backup_path.name for r in results[-3:]]


def test_uninstall_also_backs_up_first(tmp_path):
    client = _client(tmp_path)
    client.config_path.write_text(json.dumps({"mcpServers": {"sassymcp": {"command": "x"}}}))
    result = unpatch_client(client)
    assert result.action == "uninstalled"
    assert "sassymcp" in result.backup_path.read_text()


def test_clinerules_is_backed_up_then_restored_on_uninstall(tmp_path, fake_home):
    rules = fake_home / ".clinerules"
    rules.write_text("my own project rules\n", encoding="utf-8")
    client = _client(tmp_path, short="cline")

    deployed = deploy_skill(client)
    assert deployed["action"] == "deployed"
    assert Path(deployed["backup"]).read_text(encoding="utf-8") == "my own project rules\n"
    assert "SassyMCP Tool Playbook" in rules.read_text(encoding="utf-8")

    removed = remove_skill(client)
    assert removed["action"] == "restored"
    assert rules.read_text(encoding="utf-8") == "my own project rules\n"
    assert inst._backups_of(rules) == []


def test_uninstall_leaves_a_rules_file_it_did_not_write(tmp_path, fake_home):
    rules = fake_home / ".clinerules"
    rules.write_text("never touched by sassymcp\n", encoding="utf-8")
    assert remove_skill(_client(tmp_path, short="cline"))["action"] == "skipped"
    assert rules.read_text(encoding="utf-8") == "never touched by sassymcp\n"


# --- JSONC -----------------------------------------------------------------

ZED = """// Zed settings
{
  "theme": "One Dark", // my theme
  /* servers I use */
  "context_servers": {
    "other": {"command": {"path": "o", "args": []}},
  },
  "docs": "https://zed.dev/docs", // not a comment inside the string
}
"""


def test_jsonc_config_gets_entry_and_keeps_comments(tmp_path):
    client = _client(tmp_path, schema="context_servers", short="zed", name="settings.json")
    client.config_path.write_text(ZED, encoding="utf-8")

    result = patch_client(client, EXE)

    assert result.action == "added", result.detail
    text = client.config_path.read_text(encoding="utf-8")
    for line in ZED.splitlines():
        assert line in text, f"user line lost: {line!r}"
    cfg = inst._load_existing_config(client.config_path)
    assert cfg["context_servers"]["sassymcp"]["command"]["path"] == EXE.as_posix()
    assert cfg["context_servers"]["other"] == {"command": {"path": "o", "args": []}}
    assert cfg["docs"] == "https://zed.dev/docs"
    assert result.backup_path.read_text(encoding="utf-8") == ZED
    assert patch_client(client, EXE).action == "noop"


@pytest.mark.parametrize("text", [
    '{\n  // VS Code MCP servers\n}\n',
    '// header\n{ "inputs": [], /* none yet */ }\n',
    '{\r\n  // crlf file\r\n  "servers": {},\r\n}\r\n',
])
def test_jsonc_config_without_the_server_table(tmp_path, text):
    client = _client(tmp_path, schema="servers", short="vscode", name="mcp.json")
    client.config_path.write_bytes(text.encode("utf-8"))

    assert patch_client(client, EXE).action == "added"

    raw = client.config_path.read_bytes().decode("utf-8")
    assert "//" in raw or "/*" in raw
    assert ("\r\n" in raw) == ("\r\n" in text)
    assert "\n" not in raw.replace("\r\n", "") or "\r\n" not in text, "line endings were mixed"
    assert inst._load_existing_config(client.config_path)["servers"]["sassymcp"]["command"] == EXE.as_posix()


def test_jsonc_change_we_cannot_make_safely_is_refused_with_instructions(tmp_path):
    client = _client(tmp_path, schema="servers", short="vscode", name="mcp.json")
    text = '{\n  // mine\n  "servers": {"sassymcp": {"command": "old"}}\n}\n'
    client.config_path.write_text(text, encoding="utf-8")

    result = patch_client(client, EXE)

    assert result.action == "manual"
    assert str(client.config_path) in result.detail and EXE.as_posix() in result.detail
    assert client.config_path.read_text(encoding="utf-8") == text, "file must be untouched"
    assert inst._backups_of(client.config_path) == []

    removal = unpatch_client(client)
    assert removal.action == "manual" and '"sassymcp"' in removal.detail
    assert client.config_path.read_text(encoding="utf-8") == text


def test_plain_json_with_slashes_in_strings_is_not_jsonc(tmp_path):
    client = _client(tmp_path)
    client.config_path.write_text(json.dumps({"mcpServers": {}, "url": "https://a/b//c", "p": "/* x */"}))
    assert patch_client(client, EXE).action == "added"
    cfg = json.loads(client.config_path.read_text())  # still strict JSON
    assert cfg["url"] == "https://a/b//c" and cfg["p"] == "/* x */"


@pytest.mark.parametrize("text", ["{not valid json{{", "[1, 2]", '{"a": 1,, }'])
def test_corrupt_config_is_still_refused(tmp_path, text):
    client = _client(tmp_path)
    client.config_path.write_text(text)
    result = patch_client(client, EXE)
    assert result.action == "error" and "corrupt" in result.detail
    assert client.config_path.read_text() == text


# --- uninstall -------------------------------------------------------------

@pytest.fixture
def one_client(tmp_path, fake_home, monkeypatch):
    cfg = tmp_path / "cursor" / "mcp.json"
    cfg.parent.mkdir()
    monkeypatch.setattr(inst, "_cursor_mcp", lambda: cfg)
    monkeypatch.setattr(inst, "_CLIENT_REGISTRY",
                        [("Cursor", "cursor", "_cursor_mcp", "mcpServers", "")])
    data = tmp_path / "sassy-data"
    data.mkdir()
    (data / "license.json").write_text("{}")
    from sassymcp import _paths
    monkeypatch.setattr(_paths, "HOME", data)
    return cfg, fake_home / ".cursor" / "rules" / "sassymcp.md", data


def test_uninstall_needs_no_executable_and_removes_skill_files(one_client, monkeypatch):
    cfg, skill, data = one_client
    assert main(["--client", "cursor", "--exe-path", "C:/sassy/sassymcp.exe"]) == 0
    assert skill.exists() and "sassymcp" in json.loads(cfg.read_text())["mcpServers"]

    # the state people uninstall in: sassymcp is no longer on PATH
    def _gone():
        raise RuntimeError("Could not locate sassymcp executable.")
    monkeypatch.setattr(inst, "find_self_exe", _gone)

    assert main(["--client", "cursor", "--uninstall"]) == 0
    assert "sassymcp" not in json.loads(cfg.read_text())["mcpServers"]
    assert not skill.exists()
    assert (data / "license.json").exists(), "user data is kept without --purge"
    assert inst._backups_of(cfg), "config backups are kept without --purge"


def test_uninstall_purge_removes_backups_and_data(one_client):
    cfg, skill, data = one_client
    assert main(["--client", "cursor", "--exe-path", "C:/sassy/sassymcp.exe"]) == 0
    assert main(["--client", "cursor", "--uninstall", "--purge"]) == 0
    assert not skill.exists()
    assert inst._backups_of(cfg) == []
    assert not data.exists()


def test_purge_requires_uninstall_and_refuses_a_home_directory(one_client, fake_home, monkeypatch):
    _cfg, _skill, data = one_client
    assert main(["--purge", "--exe-path", "C:/sassy/sassymcp.exe"]) == 2
    assert data.exists()

    from sassymcp import _paths
    monkeypatch.setattr(_paths, "HOME", fake_home)
    (fake_home / "keep.txt").write_text("x")
    assert inst.purge_data([])["data_dir_action"] == "refused"
    assert (fake_home / "keep.txt").exists()


# --- wizard menu -----------------------------------------------------------

def test_wizard_offers_exactly_the_installers_clients(monkeypatch):
    valid = [short for _n, short, *_ in inst._CLIENT_REGISTRY]
    chosen: list[str] = []

    def fake_main(argv):
        assert argv[0] == "--client"
        chosen.append(argv[1])
        return 0 if argv[1] in valid else 2

    monkeypatch.setattr(inst, "main", fake_main)
    monkeypatch.setattr(wiz, "_pause", lambda *a, **k: None)
    for i in range(1, len(valid) + 1):
        monkeypatch.setattr(wiz, "_prompt", lambda *a, _i=i, **k: str(_i))
        wiz._action_install_specific({})

    assert chosen == valid, "every menu entry must be a client `install --client` accepts"


def test_wizard_menu_choices_all_pass_the_real_client_check(monkeypatch, capsys):
    """End to end through install.main: no menu entry may be 'Unknown client'."""
    monkeypatch.setattr(wiz, "_pause", lambda *a, **k: None)
    monkeypatch.setattr(inst, "patch_client", lambda c, exe, dry_run=False: inst.PatchResult(
        client=c.name, config_path=c.config_path, action="noop"))
    monkeypatch.setattr(inst, "deploy_skill", lambda c, dry_run=False: {
        "client": c.name, "skill_target": None, "action": "skipped", "detail": ""})
    monkeypatch.setattr(inst, "find_self_exe", lambda: EXE)
    for i in range(1, len(inst._CLIENT_REGISTRY) + 1):
        monkeypatch.setattr(wiz, "_prompt", lambda *a, _i=i, **k: str(_i))
        wiz._action_install_specific({})
    captured = capsys.readouterr()
    assert "Unknown client" not in captured.err
    assert "Exit code" not in captured.out
