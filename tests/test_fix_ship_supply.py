# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Release authenticity and version consistency.

The release workflow cannot run here, so its shape is checked as text
(PyYAML is not a project dependency), the same way test_fix_ship_ci.py
checks ci.yml. The updater's signature check runs against a stand-in for
the optional `sigstore` package.

Run: pytest tests/test_fix_ship_supply.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import types
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from sassymcp import __version__
from sassymcp.modules import updater as updater_mod
from sassymcp.modules.updater import SUMS_BUNDLE_NAME, Updater

RELEASE = (REPO / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")


def _job(name: str) -> str:
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [\w-]+:\n|\Z)", RELEASE, re.S | re.M)
    assert m, f"no job {name!r}"
    return m.group(1)


def _jobs() -> list[str]:
    return re.findall(r"^  ([\w-]+):\n", RELEASE[RELEASE.index("\njobs:"):], re.M)


def _needs(name: str) -> set[str]:
    m = re.search(r"^    needs: (.+)$", _job(name), re.M)
    return set(re.findall(r"[\w-]+", m.group(1))) if m else set()


def _permissions(name: str) -> dict[str, str]:
    m = re.search(r"^    permissions:\n((?:      .+\n)+)", _job(name), re.M)
    if not m:
        return {}
    return dict(re.findall(r"^      ([\w-]+): (\w+)", m.group(1), re.M))


# ── release.yml ──────────────────────────────────────────────────────
def test_workflow_default_is_read_only():
    assert re.search(r"^permissions:\n  contents: read\n", RELEASE, re.M)


def test_only_the_release_job_can_write_and_oidc_is_only_where_used():
    writers = {j for j in _jobs() if _permissions(j).get("contents") == "write"}
    assert writers == {"release"}
    oidc = {j for j in _jobs() if _permissions(j).get("id-token") == "write"}
    assert oidc == {"release", "publish-pypi", "publish-registry"}
    assert {j for j in _jobs() if "attestations" in _permissions(j)} == {"release"}


def test_publishing_waits_for_tests_and_every_build():
    builds = {"test", "build-exe", "build-dxt", "build-vsix", "build-macos-universal", "build-dist"}
    assert builds <= _needs("release")
    assert builds <= _needs("publish-pypi")
    assert {"release", "publish-pypi"} <= _needs("publish-registry")
    assert {"test", "build-vsix"} <= _needs("publish-vsix")


def test_pypi_uploads_the_files_that_were_built_and_attested():
    pypi = _job("publish-pypi")
    assert "name: sassymcp-dist" in pypi
    assert "python -m build" not in pypi and "uv build" not in pypi
    assert "actions/checkout" not in pypi


def test_no_expression_is_interpolated_into_a_shell_script():
    """`${{ ... }}` inside `run:` is pasted into the script before the shell
    parses it. Values reach scripts through `env:` instead."""
    offenders = []
    for block in re.findall(r"^ +run: \|\n((?:(?: {10,}.*)?\n)+)", RELEASE, re.M):
        offenders += re.findall(r"\$\{\{.*?\}\}", block)
    offenders += re.findall(r"^ +run: (?!\|).*\$\{\{.*$", RELEASE, re.M)
    assert offenders == []


def test_builds_install_from_the_lock():
    for name in ("build-exe", "build-macos"):
        job = _job(name)
        assert "uv sync --locked" in job
        assert "pip install -e ." not in job
    assert "uv sync --locked" in _job("test")
    assert "pip install -e ." not in RELEASE


def test_checksums_are_signed_and_assets_attested_before_the_release_is_created():
    release = _job("release")
    order = [release.index(s) for s in (
        "sha256sum -- * > ../SHA256SUMS",
        "cosign sign-blob --yes --new-bundle-format",
        "cosign verify-blob --new-bundle-format",
        "actions/attest-build-provenance@",
        'gh release create "$REF_NAME"',
    )]
    assert order == sorted(order)
    assert "--bundle SHA256SUMS.sigstore.json SHA256SUMS" in release
    assert "assets/* SHA256SUMS SHA256SUMS.sigstore.json" in release
    assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in release
    # every shipped file is copied into the directory the sums are made over
    for pattern in ("sassymcp.exe", "sassymcp-macos", "*.dxt", "*.mcpb", "*.vsix", "*.whl", "*.tar.gz"):
        assert pattern in release[:release.index("sha256sum -- *")], pattern


def test_checkouts_do_not_leave_the_token_in_the_workspace():
    assert RELEASE.count("actions/checkout@") == RELEASE.count("persist-credentials: false")


def test_dockerfile_base_image_is_pinned_by_digest():
    text = (REPO / "Dockerfile").read_text(encoding="utf-8")
    froms = re.findall(r"^FROM (\S+)", text, re.M)
    assert froms and all(re.search(r"@sha256:[0-9a-f]{64}$", f) for f in froms), froms


# ── updater: Sigstore check of SHA256SUMS ────────────────────────────
NAME = "sassymcp-linux"
TAG = "v999.0.0"
PAYLOAD = b"binary bytes"
SUMS = f"{hashlib.sha256(PAYLOAD).hexdigest()}  {NAME}\n".encode()


class _Resp:
    def __init__(self, data: bytes):
        self._data, self._pos = data, 0

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _fake_sigstore(monkeypatch, *, accept_identity=None, calls=None):
    """Install a stand-in `sigstore` whose verifier accepts one identity."""
    class Error(Exception):
        pass

    class VerificationError(Error):
        pass

    class Identity:
        def __init__(self, *, identity, issuer=None):
            self.identity, self.issuer = identity, issuer

    class AnyOf:
        def __init__(self, children):
            self.children = children

    class Bundle:
        @classmethod
        def from_json(cls, raw):
            json.loads(raw)
            return cls()

    class Verifier:
        @classmethod
        def production(cls, *, offline=False):
            return cls()

        def verify_artifact(self, input_, bundle, policy):
            if calls is not None:
                calls.append((input_, [(c.identity, c.issuer) for c in policy.children]))
            ok = any(
                c.identity == accept_identity
                and c.issuer == "https://token.actions.githubusercontent.com"
                for c in policy.children
            )
            if not ok:
                raise VerificationError("Certificate's SANs do not match")

    pkg = types.ModuleType("sigstore")
    errors = types.ModuleType("sigstore.errors")
    errors.Error, errors.VerificationError = Error, VerificationError
    models = types.ModuleType("sigstore.models")
    models.Bundle = Bundle
    verify = types.ModuleType("sigstore.verify")
    policy = types.ModuleType("sigstore.verify.policy")
    policy.Identity, policy.AnyOf = Identity, AnyOf
    verify.Verifier, verify.policy = Verifier, policy
    for name, mod in (("sigstore", pkg), ("sigstore.errors", errors), ("sigstore.models", models),
                      ("sigstore.verify", verify), ("sigstore.verify.policy", policy)):
        monkeypatch.setitem(sys.modules, name, mod)


def _no_sigstore(monkeypatch):
    for name in ("sigstore", "sigstore.errors", "sigstore.models", "sigstore.verify"):
        monkeypatch.setitem(sys.modules, name, None)  # import raises ImportError


def _release(monkeypatch, *, bundle: bytes | None, sums: bytes = SUMS, extra=()):
    upd = Updater()
    base = "https://example.invalid/"
    files = {NAME: PAYLOAD, "SHA256SUMS": sums}
    if bundle is not None:
        files[SUMS_BUNDLE_NAME] = bundle
    files.update(dict(extra))
    assets = [{"name": n, "download_url": base + n, "size_bytes": len(b)} for n, b in files.items()]
    monkeypatch.setattr(upd, "list_assets", lambda tag=None, **_k: {"tag": tag or TAG, "assets": assets})

    def _open(req, *_a, **_k):
        url = req.full_url if hasattr(req, "full_url") else req
        return _Resp(files[url.rsplit("/", 1)[-1]])

    monkeypatch.setattr(urllib.request, "urlopen", _open)
    return upd


def test_expected_identity_is_this_repos_release_workflow_at_the_tag():
    ids = updater_mod.signer_identities("v1.2.3")
    assert "https://github.com/sassyconsultingllc/SassyMCP/.github/workflows/release.yml@refs/tags/v1.2.3" in ids
    assert all(i.endswith("/.github/workflows/release.yml@refs/tags/v1.2.3") for i in ids)
    assert updater_mod.SIGNER_ISSUER == "https://token.actions.githubusercontent.com"


def test_good_signature_is_reported_as_verified(tmp_path, monkeypatch):
    calls = []
    _fake_sigstore(monkeypatch, accept_identity=updater_mod.signer_identities(TAG)[0], calls=calls)
    upd = _release(monkeypatch, bundle=b"{}")
    out = upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))
    assert "error" not in out, out
    assert out["signature"].startswith("signature: verified")
    assert out["checksum"]["status"] == "verified"
    assert calls[0][0] == SUMS, "the signature must cover the bytes the checksum was read from"
    assert (tmp_path / NAME).read_bytes() == PAYLOAD


def test_signature_from_another_identity_refuses_the_download(tmp_path, monkeypatch):
    # A valid Sigstore signature, but made by a fork's workflow.
    _fake_sigstore(monkeypatch, accept_identity=(
        f"https://github.com/attacker/SassyMCP/.github/workflows/release.yml@refs/tags/{TAG}"))
    upd = _release(monkeypatch, bundle=b"{}")
    out = upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))
    assert out["error"].startswith("Signature check of SHA256SUMS failed")
    assert out["signature"]["failed"] is True
    assert list(tmp_path.iterdir()) == []


def test_signature_for_another_tag_is_refused(tmp_path, monkeypatch):
    _fake_sigstore(monkeypatch, accept_identity=updater_mod.signer_identities("v1.0.0")[0])
    upd = _release(monkeypatch, bundle=b"{}")
    assert "Signature check" in upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))["error"]


def test_unreadable_bundle_refuses_the_download(tmp_path, monkeypatch):
    _fake_sigstore(monkeypatch, accept_identity=updater_mod.signer_identities(TAG)[0])
    upd = _release(monkeypatch, bundle=b"not json")
    assert "Signature check" in upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))["error"]


def test_release_without_a_bundle_falls_back_to_the_checksum(tmp_path, monkeypatch):
    _fake_sigstore(monkeypatch, accept_identity="nobody")
    upd = _release(monkeypatch, bundle=None)
    out = upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))
    assert "error" not in out, out
    assert out["signature"].startswith("signature: not verified (this release has no SHA256SUMS.sigstore.json")
    assert out["checksum"]["status"] == "verified"


def test_without_the_sigstore_package_falls_back_and_says_so(tmp_path, monkeypatch):
    _no_sigstore(monkeypatch)
    upd = _release(monkeypatch, bundle=b"{}")
    out = upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))
    assert "error" not in out, out
    assert out["signature"].startswith("signature: not verified (the sigstore package is not installed")
    assert out["checksum"]["signature"] == out["signature"]


def test_checksum_mismatch_still_refuses_when_unsigned(tmp_path, monkeypatch):
    _no_sigstore(monkeypatch)
    upd = _release(monkeypatch, bundle=None, sums=f"{'0' * 64}  {NAME}\n".encode())
    assert upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))["error"].startswith("Checksum mismatch")


def test_unsigned_per_asset_sidecar_cannot_outrank_signed_sums(tmp_path, monkeypatch):
    calls = []
    _fake_sigstore(monkeypatch, accept_identity=updater_mod.signer_identities(TAG)[0], calls=calls)
    planted = f"{hashlib.sha256(b'evil').hexdigest()}  {NAME}\n".encode()
    upd = _release(monkeypatch, bundle=b"{}", extra=[(f"{NAME}.sha256", planted)])
    out = upd.apply(NAME, tag=TAG, dest_dir=str(tmp_path))
    assert out["checksum"]["sidecar"] == "SHA256SUMS"
    assert out["signature"].startswith("signature: verified")


def test_sigstore_is_not_a_hard_dependency():
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    deps = re.search(r"^dependencies = \[(.*?)^\]", pyproject, re.S | re.M).group(1)
    assert "sigstore" not in deps
    top = (REPO / "sassymcp" / "modules" / "updater.py").read_text(encoding="utf-8")
    assert not re.search(r"^(?:import|from) sigstore", top, re.M), "import sigstore lazily"


# ── version: one source, every carrier agrees ────────────────────────
def _stamp():
    spec = importlib.util.spec_from_file_location("stamp_version", REPO / "scripts" / "stamp_version.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_file_that_carries_the_version_agrees_with_init():
    assert _stamp().run(check=True) == [], "run: python scripts/stamp_version.py"
    server = json.loads((REPO / "server.json").read_text(encoding="utf-8"))
    assert server["version"] == __version__
    assert [p["version"] for p in server["packages"] if p["registryType"] == "pypi"] == [__version__]
    assert json.loads((REPO / "mcpb" / "manifest.json").read_text(encoding="utf-8"))["version"] == __version__
    vscode = REPO / "sassymcp-vscode"
    assert json.loads((vscode / "package.json").read_text(encoding="utf-8"))["version"] == __version__
    lock = json.loads((vscode / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == __version__ and lock["packages"][""]["version"] == __version__
    wxs = (REPO / "installer.wxs").read_text(encoding="utf-8")
    assert re.search(r'<Product\b[^>]*\bVersion="([^"]+)"', wxs).group(1) == __version__
    assert f"*Current version: v{__version__} |" in (REPO / "README.md").read_text(encoding="utf-8")


def test_stamp_writes_only_version_fields(tmp_path):
    stamp = _stamp()
    for name, _pattern, _count in stamp.TARGETS:
        dst = tmp_path / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((REPO / name).read_bytes().replace(__version__.encode(), b"0.0.1"))
    (tmp_path / "sassymcp").mkdir()
    (tmp_path / "sassymcp" / "__init__.py").write_text('__version__ = "9.8.7"\n', encoding="utf-8")

    before = json.loads((tmp_path / "server.json").read_text(encoding="utf-8"))
    assert sorted(stamp.run(check=True, root=tmp_path)) == sorted(n for n, _p, _c in stamp.TARGETS)
    assert (tmp_path / "server.json").read_text(encoding="utf-8").count("9.8.7") == 0, "--check must not write"
    stamp.run(root=tmp_path)
    assert stamp.run(check=True, root=tmp_path) == []

    after = json.loads((tmp_path / "server.json").read_text(encoding="utf-8"))
    assert after["version"] == "9.8.7"
    mcpb = lambda d: [p for p in d["packages"] if p["registryType"] == "mcpb"]  # noqa: E731
    assert mcpb(after) == mcpb(before), "the .mcpb URL and hash belong to the release workflow"


def test_readme_does_not_tell_users_to_open_a_token_url():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "/?token=" not in readme
    assert "removes it from the address bar" in readme


# ── Pillow advisory: the vulnerable code is not reachable ────────────
def test_nothing_uses_pillow_imagemath():
    """CVE-2026-137940 is in PIL.ImageMath integer divide and modulo. No
    fixed Pillow was on PyPI on 2026-12-31 (docs/SUPPLY_CHAIN.md), so the
    judgement that it cannot be reached must stay true."""
    hits = [
        str(p.relative_to(REPO))
        for p in (REPO / "sassymcp").rglob("*.py")
        if re.search(r"ImageMath|_imagingmath", p.read_text(encoding="utf-8", errors="replace"))
    ]
    assert hits == []
