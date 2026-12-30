# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the file-tool audit findings.

Covers: archive tools skipping the path checks, the sensitive-read floor
being defeated by relocating an ANCESTOR of a credential store, unbounded
and non-regular-file reads, editor byte fidelity / atomicity, and the
fileops lows (regex, paths="5", fail-open policy, mkdir, atomic write).

HOME is redirected into tmp_path so "~/.ssh" is a scratch directory, and
the protected roots are replaced with a scratch directory too: nothing
here can touch the real home or the real SassyMCP state.
"""
from __future__ import annotations

import json
import os
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

from sassymcp import _atomic
from sassymcp.modules import _security, editor, fileops, security_audit, utility


class _Fake:
    def __init__(self):
        self.tools = {}

    def tool(self, *a, **k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture()
def tools():
    fake = _Fake()
    for mod in (fileops, utility, editor, security_audit):
        mod.register(fake)
    return fake.tools


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """A scratch HOME holding fake credential material."""
    h = tmp_path / "home"
    (h / ".ssh").mkdir(parents=True)
    (h / ".ssh" / "id_rsa").write_text("PRIVATE KEY")
    (h / "notes.txt").write_text("hello")
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    assert Path.home() == h
    sassy_home = tmp_path / "sassyhome"
    sassy_home.mkdir()
    monkeypatch.setattr(_security, "_protected_roots", lambda: [sassy_home])
    return h


def _zip(path: Path, members: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return path


# ── 1. archive tools apply the file-tool path checks ──────────────────

def test_unzip_refuses_sensitive_destination(tools, home, tmp_path):
    z = _zip(tmp_path / "p.zip", {"authorized_keys": "ssh-rsa AAAA attacker"})
    r = tools["sassy_unzip"](str(z), str(home / ".ssh"))
    assert "error" in r
    assert not (home / ".ssh" / "authorized_keys").exists()


def test_unzip_refuses_member_landing_in_sensitive_dir(tools, home, tmp_path):
    z = _zip(tmp_path / "p.zip", {"ok.txt": "x", ".ssh/authorized_keys": "attacker"})
    r = tools["sassy_unzip"](str(z), str(home))
    assert "error" in r and "authorized_keys" in r["error"]
    assert not (home / ".ssh" / "authorized_keys").exists()
    assert not (home / "ok.txt").exists(), "nothing may be extracted before the refusal"


def test_unzip_refuses_protected_root(tools, home, tmp_path):
    sassy_home = tmp_path / "sassyhome"
    z = _zip(tmp_path / "p.zip", {"config.json": "{}"})
    r = tools["sassy_unzip"](str(z), str(sassy_home))
    assert "error" in r
    assert not (sassy_home / "config.json").exists()
    # ...exactly like the write tool does.
    assert "protected" in tools["sassy_write_file"](str(sassy_home / "config.json"), "{}").lower()


def test_untar_refuses_sensitive_destination_and_member(tools, home, tmp_path):
    src = tmp_path / "authorized_keys"
    src.write_text("attacker")
    t = tmp_path / "p.tar"
    with tarfile.open(t, "w") as tf:
        tf.add(src, arcname="authorized_keys")
        tf.add(src, arcname=".ssh/authorized_keys")
    assert "error" in tools["sassy_untar"](str(t), str(home / ".ssh"))
    assert "error" in tools["sassy_untar"](str(t), str(home))
    assert not (home / ".ssh" / "authorized_keys").exists()
    assert not (home / "authorized_keys").exists()


def test_unzip_and_untar_still_extract_to_ordinary_dirs(tools, home, tmp_path):
    z = _zip(tmp_path / "p.zip", {"a/b.txt": "x"})
    r = tools["sassy_unzip"](str(z), str(tmp_path / "out"))
    assert r.get("files") == 1 and (tmp_path / "out" / "a" / "b.txt").read_text() == "x"
    t = tools["sassy_tar"](str(tmp_path / "out"), str(tmp_path / "o.tar"), "none")
    assert t.get("files") == 1
    r = tools["sassy_untar"](str(tmp_path / "o.tar"), str(tmp_path / "out2"))
    assert (tmp_path / "out2" / "out" / "a" / "b.txt").read_text() == "x"


@pytest.mark.parametrize("tool,ext", [("sassy_zip", "zip"), ("sassy_tar", "tar.gz")])
def test_archive_output_gets_the_write_check(tools, home, tmp_path, tool, ext):
    out = home / ".ssh" / f"x.{ext}"
    r = tools[tool](str(home / "notes.txt"), str(out))
    assert "error" in r
    assert not out.exists()


def test_archive_tools_honour_allowed_directories(tools, home, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    z = _zip(tmp_path / "p.zip", {"x.txt": "x"})
    monkeypatch.setattr(_security, "_get_config_value",
                        lambda key, default=None: [str(allowed)] if key == "allowedDirectories" else default)
    for r in (
        tools["sassy_diff"](str(tmp_path / "a.txt"), str(tmp_path / "b.txt")),
        tools["sassy_zip"](str(tmp_path / "a.txt"), str(allowed / "a.zip")),
        tools["sassy_tar"](str(tmp_path / "a.txt"), str(allowed / "a.tar.gz")),
        tools["sassy_unzip"](str(z), str(allowed / "out")),
        tools["sassy_unzip"](str(_zip(allowed / "in.zip", {"x.txt": "x"})), str(tmp_path / "escape")),
    ):
        assert "outside allowed directories" in r.get("error", ""), r
    assert not (tmp_path / "escape").exists()


# ── 2. relocating an ancestor of a credential store ───────────────────

@pytest.mark.parametrize("tool", ["sassy_copy", "sassy_move"])
def test_copy_move_refuse_tree_containing_credentials(tools, home, tmp_path, tool):
    dst = tmp_path / "x"
    msg = tools[tool](str(home), str(dst))
    assert msg.startswith("Refused") and ".ssh" in msg
    assert not dst.exists()
    assert (home / ".ssh" / "id_rsa").exists()


def test_copy_refuses_tree_reaching_credentials_through_a_symlink(tools, home, tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "innocent").symlink_to(home / ".ssh", target_is_directory=True)
    msg = tools["sassy_copy"](str(tree), str(tmp_path / "x"))
    assert msg.startswith("Refused")
    assert not (tmp_path / "x").exists()
    # ... and through a link to an ANCESTOR of the credential store.
    tree2 = tmp_path / "tree2"
    tree2.mkdir()
    (tree2 / "h").symlink_to(home, target_is_directory=True)
    assert tools["sassy_copy"](str(tree2), str(tmp_path / "y")).startswith("Refused")


def test_copy_of_ordinary_tree_still_works(tools, home, tmp_path):
    src = tmp_path / "proj"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f.txt").write_text("x")
    assert tools["sassy_copy"](str(src), str(tmp_path / "proj2")).startswith("Copied")
    assert (tmp_path / "proj2" / "sub" / "f.txt").read_text() == "x"


def test_copy_refuses_sensitive_destination(tools, home):
    msg = tools["sassy_copy"](str(home / "notes.txt"), str(home / ".ssh" / "authorized_keys"))
    assert msg.startswith("Refused")
    assert not (home / ".ssh" / "authorized_keys").exists()


@pytest.mark.parametrize("tool", ["sassy_zip", "sassy_tar"])
@pytest.mark.parametrize("which", ["store", "ancestor"])
def test_archive_refuses_credential_store_and_its_ancestors(tools, home, tmp_path, tool, which):
    src = home / ".ssh" if which == "store" else home
    out = tmp_path / "loot.bin"
    r = tools[tool](str(src), str(out))
    assert "error" in r and ".ssh" in r["error"]
    assert not out.exists()


@pytest.mark.parametrize("which", ["store", "ancestor"])
def test_safe_delete_refuses_credential_store_and_its_ancestors(tools, home, which):
    target = home / ".ssh" if which == "store" else home
    msg = tools["sassy_safe_delete"](str(target))
    assert msg.startswith("Refused")
    assert (home / ".ssh" / "id_rsa").exists()
    assert not (target.parent / "_DELETE_" / target.name).exists()


def test_find_sensitive_member_names_the_first_offender(home):
    assert fileops._find_sensitive_member(home) == str(home / ".ssh")
    assert fileops._find_sensitive_member(home / "notes.txt") is None


# ── 11. bounded, regular-file-only reads ──────────────────────────────

def _call_with_fifo(fn, fifo: Path, timeout: float = 5.0):
    """Run fn() on a thread; it must return without a writer on the FIFO."""
    box: dict = {}
    t = threading.Thread(target=lambda: box.setdefault("r", fn()), daemon=True)
    t.start()
    t.join(timeout)
    hung = t.is_alive()
    if hung:  # release the blocked open() so the thread can end
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
        t.join(5)
    assert not hung, "tool blocked on a FIFO"
    return box["r"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_reads_and_hash_refuse_a_fifo_instead_of_hanging(tools, home, tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    assert "Error" in _call_with_fifo(lambda: tools["sassy_read_file"](str(fifo)), fifo)
    assert "Error" in _call_with_fifo(lambda: tools["sassy_read_multiple"](f'["{fifo}"]'), fifo)
    assert "not a regular file" in _call_with_fifo(lambda: tools["sassy_hash_file"](str(fifo)), fifo)
    assert "error" in _call_with_fifo(lambda: tools["sassy_diff"](str(fifo), str(fifo)), fifo)


def test_hash_still_hashes_regular_files(tools, home, tmp_path):
    f = tmp_path / "f.bin"
    f.write_bytes(b"abc")
    assert tools["sassy_hash_file"](str(f)) == (
        "sha256: ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


def test_read_file_caps_bytes_and_says_so(tools, home, tmp_path, monkeypatch):
    monkeypatch.setattr(fileops, "_MAX_READ_BYTES", 100, raising=False)
    f = tmp_path / "big.txt"
    f.write_text("".join(f"line{i:04d}\n" for i in range(100)))  # 900 bytes
    head = tools["sassy_read_file"](str(f))
    assert "TRUNCATED" in head and "line0000" in head and "line0099" not in head
    tail = tools["sassy_read_file"](str(f), offset=-2)
    assert "TRUNCATED" in tail and "line0099" in tail
    multi = tools["sassy_read_multiple"](json.dumps([str(f)]))
    assert "TRUNCATED" in multi and "line0099" not in multi


# ── 12. fileops lows ──────────────────────────────────────────────────

def test_search_reports_invalid_regex(tools, home, tmp_path):
    (tmp_path / "a.txt").write_text("x")
    for kind in ("files", "content"):
        msg = tools["sassy_search_files"](str(tmp_path), "(unclosed", search_type=kind)
        assert msg.startswith("Error: invalid regular expression")


def test_read_multiple_accepts_non_array_json(tools, home, tmp_path):
    assert "file not found" in tools["sassy_read_multiple"]("5")
    f = tmp_path / "a.txt"
    f.write_text("hi")
    assert "hi" in tools["sassy_read_multiple"](json.dumps(str(f)))


def test_policy_error_fails_closed(home, tmp_path, monkeypatch):
    from sassymcp import policy

    def boom(**_kw):
        raise RuntimeError("policy engine broke")

    monkeypatch.setattr(policy, "evaluate", boom)
    err = fileops._check_path(str(tmp_path / "x.txt"))
    assert err and "policy" in err


def test_mkdir_gets_the_write_check(tools, home, tmp_path):
    assert tools["sassy_mkdir"](str(home / ".ssh" / "newdir")).startswith("Error")
    assert not (home / ".ssh" / "newdir").exists()
    assert tools["sassy_mkdir"](str(tmp_path / "sassyhome" / "d")).startswith("Error")
    assert tools["sassy_mkdir"](str(tmp_path / "fine" / "d")).startswith("Created")


def test_write_file_is_atomic(tools, home, tmp_path, monkeypatch):
    f = tmp_path / "keep.txt"
    f.write_text("original")
    os.chmod(f, 0o640)

    def fail(path, data):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(fileops, "atomic_write_bytes", fail)
        assert "disk full" in tools["sassy_write_file"](str(f), "new content")
        assert f.read_text() == "original", "a failed write must not truncate the target"
    assert tools["sassy_write_file"](str(f), "new content").startswith("Written")
    assert f.read_text() == "new content"
    if os.name != "nt":  # Windows has no group/other permission bits
        assert (f.stat().st_mode & 0o777) == 0o640, "permission bits survive the replace"
    assert [p.name for p in tmp_path.glob("keep.txt.*.tmp")] == []


def test_atomic_helpers_fsync_before_replace(tmp_path, monkeypatch):
    order: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(_atomic.os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(_atomic.os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1])
    _atomic.atomic_write_text(tmp_path / "t.txt", "x")
    _atomic.atomic_write_json(tmp_path / "t.json", {"a": 1})
    assert order == ["fsync", "replace", "fsync", "replace"]


def test_atomic_write_bytes_writes_through_a_symlink(tmp_path):
    real = tmp_path / "real.txt"
    real.write_text("old")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    _atomic.atomic_write_bytes(link, b"new")
    assert link.is_symlink() and real.read_bytes() == b"new"


# ── 7. editor: bytes, newlines, atomicity, path check, snapshots ──────

def test_edit_block_keeps_non_utf8_bytes_and_crlf(tools, home, tmp_path):
    f = tmp_path / "legacy.txt"
    f.write_bytes(b"caf\xe9 one\r\ntwo\r\n")
    msg = tools["sassy_edit_block"](str(f), "one", "1")
    assert msg.startswith("Edit applied"), msg
    assert f.read_bytes() == b"caf\xe9 1\r\ntwo\r\n"


def test_edit_multi_keeps_non_utf8_bytes_and_crlf(tools, home, tmp_path):
    f = tmp_path / "legacy.txt"
    f.write_bytes(b"caf\xe9 one\r\ntwo\r\n")
    assert tools["sassy_edit_multi"](str(f), '[{"old": "two", "new": "2"}]').startswith("Applied 1")
    assert f.read_bytes() == b"caf\xe9 one\r\n2\r\n"


def test_edit_block_matches_lf_search_text_in_crlf_file(tools, home, tmp_path):
    f = tmp_path / "win.txt"
    f.write_bytes("α\r\nbeta\r\ngamma\r\n".encode())
    assert tools["sassy_edit_block"](str(f), "beta\ngamma", "B\nG").startswith("Edit applied")
    assert f.read_bytes() == "α\r\nB\r\nG\r\n".encode()


def test_no_snapshot_when_nothing_is_written(tools, home, tmp_path):
    f = tmp_path / "code.txt"
    f.write_text("alpha beta")
    assert "No match" in tools["sassy_edit_block"](str(f), "zzz-not-there", "x")
    assert "no match" in tools["sassy_edit_multi"](str(f), '[{"old": "zzz-not-there", "new": "x"}]')
    assert "Error" in tools["sassy_edit_multi"](str(f), "not json")
    assert not (tmp_path / "_DELETE_").exists()
    assert tools["sassy_edit_block"](str(f), "beta", "BETA").startswith("Edit applied")
    assert len(list((tmp_path / "_DELETE_").glob("code.pre-edit.*.txt"))) == 1


def test_edit_is_atomic(tools, home, tmp_path, monkeypatch):
    f = tmp_path / "code.txt"
    f.write_text("alpha beta")

    def fail(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(editor, "atomic_write_bytes", fail)
    assert "disk full" in tools["sassy_edit_block"](str(f), "beta", "BETA")
    assert f.read_text() == "alpha beta"


def test_edit_gets_the_write_path_check(tools, home, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    f = tmp_path / "outside.txt"
    f.write_text("alpha beta")
    monkeypatch.setattr(_security, "_get_config_value",
                        lambda key, default=None: [str(allowed)] if key == "allowedDirectories" else default)
    assert "outside allowed directories" in tools["sassy_edit_block"](str(f), "beta", "BETA")
    assert "outside allowed directories" in tools["sassy_edit_multi"](str(f), '[{"old": "beta", "new": "B"}]')
    assert f.read_text() == "alpha beta"
