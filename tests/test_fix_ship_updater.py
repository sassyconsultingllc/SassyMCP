# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Updater: no truncated or unverified file under the final name, no silent
downgrade, no prerelease by default, and a bounded download."""
from __future__ import annotations

import hashlib
import http.client
import urllib.request

import pytest

from sassymcp.modules import updater as upd_mod
from sassymcp.modules.updater import Updater

NEW_TAG = "v999.0.0"
NAME = "sassymcp.exe"


class _Resp:
    """Yields the given chunks; an exception instance in the list is raised."""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read(self, _n=-1):
        if not self._chunks:
            return b""
        item = self._chunks.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _updater(monkeypatch, chunks, *, tag=NEW_TAG, size=None, sha=None):
    upd = Updater()
    asset = {"name": NAME, "download_url": "https://example.invalid/" + NAME}
    if size is not None:
        asset["size_bytes"] = size
    monkeypatch.setattr(upd, "list_assets", lambda tag=None, **_k: {"tag": tag or NEW_TAG, "assets": [asset]})
    monkeypatch.setattr(upd, "_fetch_checksum", lambda t, n: (sha, "SHA256SUMS" if sha else None))

    def _open(*_a, **_k):
        if isinstance(chunks, BaseException):
            raise chunks
        return _Resp(chunks)

    monkeypatch.setattr(urllib.request, "urlopen", _open)
    return upd


def _leftovers(dest):
    return sorted(p.name for p in dest.iterdir()) if dest.exists() else []


@pytest.mark.parametrize("failure", [
    ConnectionResetError(104, "Connection reset by peer"),
    http.client.IncompleteRead(b"partial", 1000),
    TimeoutError("timed out"),
])
def test_midstream_failure_leaves_no_file(tmp_path, monkeypatch, failure):
    upd = _updater(monkeypatch, [b"first chunk", failure])
    dest = tmp_path / "updates"
    result = upd.apply(NAME, tag=NEW_TAG, dest_dir=str(dest))
    assert "Download failed" in result["error"]
    assert _leftovers(dest) == []


def test_connect_timeout_leaves_no_file(tmp_path, monkeypatch):
    upd = _updater(monkeypatch, TimeoutError("timed out"))
    dest = tmp_path / "updates"
    assert "error" in upd.apply(NAME, tag=NEW_TAG, dest_dir=str(dest))
    assert _leftovers(dest) == []


def test_failed_download_does_not_clobber_a_previously_staged_file(tmp_path, monkeypatch):
    dest = tmp_path / "updates"
    dest.mkdir()
    (dest / NAME).write_bytes(b"previous good download")
    upd = _updater(monkeypatch, [b"half", ConnectionResetError()])
    upd.apply(NAME, tag=NEW_TAG, dest_dir=str(dest))
    assert (dest / NAME).read_bytes() == b"previous good download"
    assert _leftovers(dest) == [NAME]


def test_checksum_mismatch_never_reaches_final_name(tmp_path, monkeypatch):
    upd = _updater(monkeypatch, [b"tampered"], sha="0" * 64)
    dest = tmp_path / "updates"
    result = upd.apply(NAME, tag=NEW_TAG, dest_dir=str(dest))
    assert "Checksum mismatch" in result["error"]
    assert _leftovers(dest) == []


def test_verified_download_is_renamed_into_place(tmp_path, monkeypatch):
    payload = b"good bytes"
    upd = _updater(monkeypatch, [payload], sha=hashlib.sha256(payload).hexdigest(),
                   size=len(payload))
    dest = tmp_path / "updates"
    result = upd.apply(NAME, tag=NEW_TAG, dest_dir=str(dest))
    assert result["checksum"]["status"] == "verified"
    assert (dest / NAME).read_bytes() == payload
    assert _leftovers(dest) == [NAME]


def test_download_larger_than_declared_size_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(upd_mod, "DOWNLOAD_SIZE_SLACK", 16)
    upd = _updater(monkeypatch, [b"x" * 64, b"x" * 64], size=10)
    dest = tmp_path / "updates"
    result = upd.apply(NAME, tag=NEW_TAG, dest_dir=str(dest))
    assert "size" in result["error"].lower()
    assert _leftovers(dest) == []


def test_download_without_declared_size_has_an_absolute_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(upd_mod, "MAX_DOWNLOAD_BYTES", 100)
    upd = _updater(monkeypatch, [b"x" * 64, b"x" * 64])
    dest = tmp_path / "updates"
    assert "error" in upd.apply(NAME, tag=NEW_TAG, dest_dir=str(dest), require_checksum=False)
    assert _leftovers(dest) == []


def test_downgrade_is_refused_unless_asked(tmp_path, monkeypatch):
    payload = b"old release"
    dest = tmp_path / "updates"
    upd = _updater(monkeypatch, [payload], tag="v0.0.1")
    result = upd.apply(NAME, tag="v0.0.1", dest_dir=str(dest), require_checksum=False)
    assert "downgrade" in result["error"].lower()
    assert _leftovers(dest) == []

    upd = _updater(monkeypatch, [payload], tag="v0.0.1")
    result = upd.apply(NAME, tag="v0.0.1", dest_dir=str(dest), require_checksum=False,
                       allow_downgrade=True)
    assert "error" not in result
    assert (dest / NAME).read_bytes() == payload


def _releases():
    def rel(tag, **flags):
        return {"tag_name": tag, "html_url": f"https://example.invalid/{tag}",
                "published_at": "2026-12-01T00:00:00Z", "assets": [], **flags}
    return [rel("v1000.0.0", draft=True), rel("v999.0.0", prerelease=True), rel("v998.0.0")]


def test_prereleases_and_drafts_are_skipped_by_default(monkeypatch):
    monkeypatch.setattr(Updater, "_http_json", lambda self, url, timeout=10.0: _releases())
    result = Updater().check(force=True, include_pypi=False)
    assert result["latest"] == "v998.0.0"
    assert "error" in Updater().list_assets(tag="v999.0.0")


def test_prereleases_are_offered_when_asked_but_drafts_never(monkeypatch):
    monkeypatch.setattr(Updater, "_http_json", lambda self, url, timeout=10.0: _releases())
    upd = Updater()
    assert upd.check(force=True, include_pypi=False)["latest"] == "v998.0.0"
    # same instance, cache is warm for the default: asking must not reuse it
    assert upd.check(include_pypi=False, include_prerelease=True)["latest"] == "v999.0.0"
    assert upd.check(include_pypi=False)["latest"] == "v998.0.0"
