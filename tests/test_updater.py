# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Updater module unit tests — version comparator and offline state shape.

Live GitHub calls are not made here; the smoke test in development verifies
the network path manually.
"""

import shutil
import sys

import pytest

from sassymcp.modules.updater import Updater, _in_pipx, _normalize


def test_version_compare_basic_ordering():
    assert _normalize("1.0.0") < _normalize("1.0.1")
    assert _normalize("1.0.0") < _normalize("1.1.0")
    assert _normalize("1.0.0") < _normalize("2.0.0")


def test_prerelease_sorts_below_release():
    assert _normalize("1.3.0-dev") < _normalize("1.3.0")
    assert _normalize("1.3.0-rc1") < _normalize("1.3.0")
    assert _normalize("1.2.0") < _normalize("1.3.0-dev")


def test_v_prefix_normalized():
    assert _normalize("v1.2.0") == _normalize("1.2.0")
    assert _normalize("V1.2.0") == _normalize("1.2.0")


def test_check_handles_api_error_offline(monkeypatch):
    upd = Updater()

    def boom(self, url, timeout=10.0):
        import urllib.error
        raise urllib.error.URLError("simulated offline")

    monkeypatch.setattr(Updater, "_http_json", boom)
    result = upd.check(force=True)
    assert "error" in result
    assert "offline" in result["error"].lower() or "unreachable" in result["error"].lower()


def test_list_assets_propagates_error_when_unreachable(monkeypatch):
    upd = Updater()

    def boom(self, url, timeout=10.0):
        import urllib.error
        raise urllib.error.URLError("nope")

    monkeypatch.setattr(Updater, "_http_json", boom)
    result = upd.list_assets()
    assert "error" in result


class _FakeResp:
    def __init__(self, payload=b"payload"):
        self._payload = payload
        self._done = False

    def read(self, _n=-1):
        if self._done:
            return b""
        self._done = True
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_apply_refuses_without_sidecar(tmp_path, monkeypatch):
    """Default require_checksum=True is fail-closed when no sidecar exists."""
    import urllib.request

    upd = Updater()
    monkeypatch.setattr(
        upd,
        "list_assets",
        lambda tag=None: {
            "tag": "v1.16.0",
            "assets": [{
                "name": "sassymcp.exe",
                "download_url": "https://example.invalid/sassymcp.exe",
            }],
        },
    )
    monkeypatch.setattr(upd, "_fetch_checksum", lambda tag, name: (None, None))
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _FakeResp()
    )
    dest = tmp_path / "updates"
    # v1.16.0 is older than the running version: the downgrade guard would
    # refuse first, and this test is about the sidecar policy.
    result = upd.apply("sassymcp.exe", tag="v1.16.0", dest_dir=str(dest),
                       allow_downgrade=True)
    assert "error" in result
    assert "sidecar" in result["error"].lower()
    staged = dest / "sassymcp.exe"
    assert not staged.exists()


def test_apply_allows_legacy_without_sidecar_when_opted_out(tmp_path, monkeypatch):
    import urllib.request

    upd = Updater()
    monkeypatch.setattr(
        upd,
        "list_assets",
        lambda tag=None: {
            "tag": "v1.14.0",
            "assets": [{
                "name": "sassymcp.exe",
                "download_url": "https://example.invalid/sassymcp.exe",
            }],
        },
    )
    monkeypatch.setattr(upd, "_fetch_checksum", lambda tag, name: (None, None))
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _FakeResp()
    )
    dest = tmp_path / "updates"
    result = upd.apply(
        "sassymcp.exe", tag="v1.14.0", dest_dir=str(dest), require_checksum=False,
        allow_downgrade=True,  # legacy release, older than the running version
    )
    assert "error" not in result
    assert result.get("checksum", {}).get("status") == "no_sidecar_published"
    assert (dest / "sassymcp.exe").exists()


# ── pipx detection ───────────────────────────────────────────────────────────
# Each test lays out a fake interpreter on disk and points sys.executable,
# sys.prefix and sys.base_prefix at it, the way Python sets them at startup.


@pytest.fixture
def system_python(tmp_path_factory):
    """A stand-in for /usr/bin/python3.14: a real file outside any venv.

    Made with tmp_path_factory so its path has no test name in it: the old
    check matched "pipx" anywhere in the resolved interpreter path.
    """
    root = tmp_path_factory.mktemp("sysroot")
    exe = root / "bin" / "python3.14"
    exe.parent.mkdir()
    exe.write_text("")
    return exe


@pytest.fixture
def run_as(monkeypatch, system_python):
    """Pretend the test process is the interpreter at a given venv prefix."""
    monkeypatch.delenv("PIPX_HOME", raising=False)
    monkeypatch.delenv("PIPX_GLOBAL_HOME", raising=False)
    system_root = system_python.parent.parent

    def _run_as(prefix=None, *, windows=False):
        if prefix is None:  # the system interpreter itself, no venv
            exe, prefix = system_python, system_root
        else:
            prefix.mkdir(parents=True)
            (prefix / "pyvenv.cfg").write_text(f"home = {system_python.parent}\n")
            if windows:
                # venv on Windows copies python.exe into Scripts\ as a real file.
                exe = prefix / "Scripts" / "python.exe"
                exe.parent.mkdir()
                exe.write_text("")
            else:
                # venv on Linux/macOS makes bin/python a symlink to the system one.
                exe = prefix / "bin" / "python"
                exe.parent.mkdir()
                try:
                    exe.symlink_to(system_python)
                except OSError:
                    pytest.skip("this platform cannot create symlinks")
        monkeypatch.setattr(sys, "executable", str(exe))
        monkeypatch.setattr(sys, "prefix", str(prefix))
        monkeypatch.setattr(sys, "base_prefix", str(system_root))
        return prefix

    return _run_as


def test_in_pipx_symlinked_venv_python(tmp_path, run_as):
    """The reported bug: bin/python -> /usr/bin/python3.14 under a pipx venv."""
    venv = run_as(tmp_path / "home" / ".local" / "share" / "pipx" / "venvs" / "sassymcp")
    (venv / "pipx_metadata.json").write_text("{}")
    assert _in_pipx() is True


@pytest.mark.parametrize("pipx_home", [
    (".local", "share", "pipx"),  # pipx >= 1.2 default on Linux
    (".local", "pipx"),           # older pipx default
    ("opt", "pipx"),              # pipx install --global (PIPX_GLOBAL_HOME default)
])
def test_in_pipx_by_layout_without_metadata(tmp_path, run_as, pipx_home):
    run_as(tmp_path.joinpath(*pipx_home) / "venvs" / "sassymcp")
    assert _in_pipx() is True


@pytest.mark.parametrize("var", ["PIPX_HOME", "PIPX_GLOBAL_HOME"])
def test_in_pipx_honours_pipx_home_env(tmp_path, run_as, monkeypatch, var):
    """A custom home need not be called "pipx"; the env var says where it is."""
    home = tmp_path / "apps-home"
    monkeypatch.setenv(var, str(home))
    run_as(home / "venvs" / "sassymcp")
    assert _in_pipx() is True


def test_in_pipx_windows_real_python_exe(tmp_path, run_as):
    venv = run_as(tmp_path / "AppData" / "Local" / "pipx" / "pipx" / "venvs" / "sassymcp",
                  windows=True)
    (venv / "pipx_metadata.json").write_text("{}")
    assert _in_pipx() is True


def test_plain_venv_is_not_pipx(tmp_path, run_as):
    run_as(tmp_path / "project" / ".venv")
    assert _in_pipx() is False


def test_plain_venv_named_venvs_is_not_pipx(tmp_path, run_as):
    """A venvs/ folder alone (virtualenvwrapper, pyenv-virtualenv) is not pipx."""
    run_as(tmp_path / ".virtualenvs" / "venvs" / "sassymcp")
    assert _in_pipx() is False


def test_system_python_is_not_pipx(run_as):
    run_as()
    assert _in_pipx() is False


def test_check_suggests_pipx_upgrade_in_pipx_venv(tmp_path, run_as, monkeypatch):
    """End to end: the hint the CLI prints for a pipx install."""
    venv = run_as(tmp_path / "home" / ".local" / "share" / "pipx" / "venvs" / "sassymcp")
    (venv / "pipx_metadata.json").write_text("{}")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        Updater,
        "_http_json",
        lambda self, url, timeout=10.0: [{
            "tag_name": "v999.0.0",
            "html_url": "https://example.invalid/v999.0.0",
            "published_at": "2026-12-13T00:00:00Z",
        }],
    )
    result = Updater().check(force=True, include_pypi=False)
    assert result["upgradable"] is True
    assert result["upgrade_hint"] == "pipx upgrade sassymcp"
