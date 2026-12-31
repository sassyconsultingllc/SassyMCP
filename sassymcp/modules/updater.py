# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""SassyMCP Updater — Kali-style version checking and self-update.

Mirrors `apt update` / `apt list --upgradable` / `apt upgrade` semantics
against GitHub Releases (or the license-gated sassyconsultingllc.com
endpoint when SASSYMCP_LICENSE_KEY is set).

Tools:
    sassy_update_check       — like `apt update`: refresh remote state, return summary
    sassy_update_list        — like `apt list --upgradable`: detail rows per asset
    sassy_update_changelog   — release notes for a specific tag
    sassy_update_apply       — download asset to staging, print run instruction

Apply intentionally does NOT execute the installer. The MSI needs UAC; the
user runs it explicitly. This matches `apt`'s contract: download is automatic,
state-changing install is a deliberate command.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from sassymcp import __version__
from sassymcp import _platform

logger = logging.getLogger("sassymcp.updater")

GITHUB_API = "https://api.github.com/repos/sassyconsultingllc/SassyMCP/releases"
PYPI_API = "https://pypi.org/pypi/sassymcp/json"
CACHE_TTL_SECONDS = 300
# A download may exceed the asset's declared size by this much before it is
# aborted; with no declared size the absolute cap applies.
DOWNLOAD_SIZE_SLACK = 1 << 20
MAX_DOWNLOAD_BYTES = 1 << 30
USER_AGENT = f"sassymcp/{__version__} (+https://github.com/sassyconsultingllc/SassyMCP)"

# Sigstore keyless signature of SHA256SUMS, made by the release workflow.
SUMS_BUNDLE_NAME = "SHA256SUMS.sigstore.json"
SIGNER_ISSUER = "https://token.actions.githubusercontent.com"
# The certificate names the workflow file and the tag it ran for. GitHub
# writes the repository name with its own capitalisation, so both are listed.
SIGNER_REPOSITORIES = ("sassyconsultingllc/SassyMCP", "sassyconsultingllc/sassymcp")
SIGNER_WORKFLOW = ".github/workflows/release.yml"
MAX_BUNDLE_BYTES = 1 << 20


def signer_identities(tag: str) -> list[str]:
    """The certificate identities accepted for release `tag`."""
    return [
        f"https://github.com/{repo}/{SIGNER_WORKFLOW}@refs/tags/{tag}"
        for repo in SIGNER_REPOSITORIES
    ]


def _normalize(v: str) -> tuple[int, ...]:
    """Parse '1.2.0', 'v1.2.0', '1.2.0-dev' to a comparable tuple.

    Pre-release suffixes (-dev, -rc1, etc.) sort BEFORE the same release
    without a suffix (1.2.0-dev < 1.2.0), matching apt/semver intuition.
    """
    s = v.lstrip("vV")
    # Strip and remember the prerelease suffix
    pre = ""
    if "-" in s:
        s, pre = s.split("-", 1)
    parts = re.findall(r"\d+", s)
    nums = tuple(int(p) for p in parts) if parts else (0,)
    # 0 if pre-release, 1 if final release — final sorts higher
    pre_rank = 0 if pre else 1
    return nums + (pre_rank,)


def _same_dir(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _in_pipx() -> bool:
    """Detect whether the running sassymcp was installed via pipx.

    pipx gives each app its own venv at ``<pipx home>/venvs/<pkg>/``, where
    the home is ``$PIPX_HOME`` (default ``~/.local/share/pipx``, or
    ``~/.local/pipx`` on older pipx) or, for ``pipx install --global``,
    ``$PIPX_GLOBAL_HOME`` (default ``/opt/pipx``).

    Look at the venv (``sys.prefix``), never the resolved interpreter: on
    Linux/macOS a venv's ``bin/python`` is a symlink to the system Python, so
    ``realpath(sys.executable)`` lands in ``/usr/bin`` with no trace of pipx.
    """
    if sys.prefix == sys.base_prefix:
        return False  # not in a venv, so not a pipx install
    prefix = Path(sys.prefix)
    # pipx writes this file into every venv it manages.
    if (prefix / "pipx_metadata.json").is_file():
        return True
    venvs = prefix.parent
    if venvs.name != "venvs":
        return False
    if venvs.parent.name.lower() == "pipx":
        return True
    return any(
        _same_dir(venvs.parent, os.path.expanduser(home))
        for home in (os.environ.get("PIPX_HOME"), os.environ.get("PIPX_GLOBAL_HOME"))
        if home
    )


class Updater:
    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}
        self._cache_ts: float = 0.0
        # Bytes of the checksum file _fetch_checksum last read, and its
        # name: the signature is checked over exactly these bytes.
        self._sums_bytes: bytes | None = None
        self._sums_name: str | None = None

    def _http_json(self, url: str, timeout: float = 10.0) -> Any:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _check_pypi(self) -> dict[str, Any]:
        """Query PyPI for the latest version of sassymcp."""
        try:
            data = self._http_json(PYPI_API)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError,
                json.JSONDecodeError) as e:
            return {"error": f"PyPI unreachable: {e}"}
        info = data.get("info", {})
        latest = info.get("version", "")
        return {
            "source": "pypi",
            "latest": latest,
            "current": __version__,
            "upgradable": _normalize(latest) > _normalize(__version__) if latest else False,
            "url": f"https://pypi.org/project/sassymcp/{latest}/",
            "summary": info.get("summary", ""),
        }

    def check_all_sources(self, force: bool = False) -> dict[str, Any]:
        """Check GitHub Releases and PyPI for the latest version.

        Returns a combined report showing what is available from each source
        and the recommended upgrade path.
        """
        gh = self.check(force=force)
        pypi = self._check_pypi()

        sources: list[dict[str, Any]] = []

        # GitHub Releases
        if "error" not in gh:
            sources.append({
                "source": "github",
                "latest": gh.get("latest"),
                "upgradable": gh.get("upgradable", False),
                "url": gh.get("release_url"),
                "published_at": gh.get("published_at"),
            })
        else:
            sources.append({"source": "github", "error": gh["error"]})

        # PyPI
        if "error" not in pypi:
            sources.append({
                "source": "pypi",
                "latest": pypi.get("latest"),
                "upgradable": pypi.get("upgradable", False),
                "url": pypi.get("url"),
            })
        else:
            sources.append({"source": "pypi", "error": pypi["error"]})

        # Determine the overall newest version across sources
        newest_ver = __version__
        newest_source = None
        for src in sources:
            ver = src.get("latest")
            if ver and _normalize(ver) > _normalize(newest_ver):
                newest_ver = ver
                newest_source = src["source"]

        any_upgrade = newest_source is not None

        # Suggest the right upgrade command based on install method
        upgrade_hint = ""
        if any_upgrade:
            import shutil
            if shutil.which("pipx") and _in_pipx():
                upgrade_hint = f"pipx upgrade sassymcp"
            elif shutil.which("pip"):
                upgrade_hint = f"pip install --upgrade sassymcp"
            else:
                upgrade_hint = f"pip install sassymcp=={newest_ver}"

        return {
            "current": __version__,
            "newest": newest_ver,
            "newest_source": newest_source,
            "upgrade_available": any_upgrade,
            "upgrade_hint": upgrade_hint,
            "sources": sources,
        }

    def _refresh(self, force: bool = False, include_prerelease: bool = False) -> dict[str, Any]:
        now = time.time()
        if (
            not force
            and self._cache
            and (now - self._cache_ts) < CACHE_TTL_SECONDS
            and self._cache.get("_include_prerelease", False) == include_prerelease
        ):
            return self._cache
        try:
            releases = self._http_json(GITHUB_API)
        except urllib.error.HTTPError as e:
            return {"error": f"GitHub API HTTP {e.code}: {e.reason}"}
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            return {"error": f"GitHub API unreachable: {e}"}

        # Filter out drafts (and prereleases unless asked) & sort newest-first
        # by version tuple
        published = [
            r for r in releases
            if not r.get("draft") and (include_prerelease or not r.get("prerelease"))
        ]
        published.sort(key=lambda r: _normalize(r.get("tag_name", "0.0.0")), reverse=True)

        latest = published[0] if published else None
        result = {
            "current": __version__,
            "latest": latest.get("tag_name") if latest else None,
            "latest_published_at": latest.get("published_at") if latest else None,
            "release_url": latest.get("html_url") if latest else None,
            "all_versions": [r.get("tag_name") for r in published[:20]],
            "_releases": published[:5],  # cached for downstream tools
            "_include_prerelease": include_prerelease,
        }
        if result["latest"]:
            result["upgradable"] = _normalize(result["latest"]) > _normalize(__version__)
        else:
            result["upgradable"] = False
        self._cache = result
        self._cache_ts = now
        return result

    def check(self, force: bool = False, include_pypi: bool = True,
              include_prerelease: bool = False) -> dict[str, Any]:
        """Check for a newer SassyMCP release across GitHub and PyPI.

        Returns status from both sources and an overall upgradable flag.
        Prereleases are ignored unless include_prerelease=True.
        """
        state = self._refresh(force=force, include_prerelease=include_prerelease)
        if "error" in state:
            return state

        result: dict[str, Any] = {
            "current": state["current"],
            "latest": state["latest"],
            "upgradable": state["upgradable"],
            "release_url": state["release_url"],
            "published_at": state["latest_published_at"],
        }

        # Check PyPI alongside GitHub Releases
        if include_pypi:
            pypi = self._check_pypi()
            if "error" not in pypi:
                result["pypi_latest"] = pypi.get("latest")
                result["pypi_url"] = pypi.get("url")
                pypi_upgradable = pypi.get("upgradable", False)
                if pypi_upgradable:
                    result["upgradable"] = True
                    # If PyPI is newer than GitHub's latest, surface that
                    if not state.get("latest") or _normalize(pypi["latest"]) > _normalize(state["latest"]):
                        result["latest"] = pypi["latest"]
            else:
                result["pypi_error"] = pypi["error"]

        msg = (
            f"{result['current']} → {result['latest']} available"
            if result["upgradable"]
            else f"{result['current']} is the latest"
        )
        result["summary"] = msg

        # Add upgrade hint if an upgrade is available
        if result["upgradable"]:
            import shutil
            if shutil.which("pipx") and _in_pipx():
                result["upgrade_hint"] = "pipx upgrade sassymcp"
            elif shutil.which("pip"):
                result["upgrade_hint"] = "pip install --upgrade sassymcp"
            else:
                result["upgrade_hint"] = f"pip install sassymcp=={result['latest']}"

        return result

    def list_assets(self, tag: str | None = None,
                    include_prerelease: bool = False) -> dict[str, Any]:
        state = self._refresh(include_prerelease=include_prerelease)
        if "error" in state:
            return state
        target_tag = tag or state["latest"]
        rel = next((r for r in state["_releases"] if r.get("tag_name") == target_tag), None)
        if not rel:
            return {"error": f"No release found for tag {target_tag!r}"}
        assets = [
            {
                "name": a.get("name"),
                "size_bytes": a.get("size"),
                "download_url": a.get("browser_download_url"),
                "content_type": a.get("content_type"),
                "downloads": a.get("download_count"),
            }
            for a in rel.get("assets", [])
        ]
        return {
            "tag": target_tag,
            "current": __version__,
            "assets": assets,
            "asset_count": len(assets),
        }

    def changelog(self, tag: str | None = None) -> dict[str, Any]:
        state = self._refresh()
        if "error" in state:
            return state
        target_tag = tag or state["latest"]
        rel = next((r for r in state["_releases"] if r.get("tag_name") == target_tag), None)
        if not rel:
            return {"error": f"No release found for tag {target_tag!r}"}
        return {
            "tag": target_tag,
            "name": rel.get("name"),
            "published_at": rel.get("published_at"),
            "body": rel.get("body") or "(no release notes)",
            "url": rel.get("html_url"),
        }

    def _fetch_checksum(self, tag: str, asset_name: str) -> tuple[str | None, str | None]:
        """Fetch the expected SHA-256 for a release asset.

        Looks for one of these sidecars in the release's asset list, in
        priority order:
          1. <asset_name>.sha256   — single-line "<hex>  <name>"
          2. SHA256SUMS            — multi-line, GNU coreutils format
          3. checksums.txt         — same shape as SHA256SUMS

        Returns (hex_digest, source_filename) on hit, (None, None) if no
        sidecar is published. The caller decides whether absence is fatal.
        """
        self._sums_bytes = self._sums_name = None
        info = self.list_assets(tag=tag)
        if "error" in info:
            return None, None
        assets = info.get("assets") or []
        # Per-asset .sha256 wins if present, unless the release carries a
        # signed SHA256SUMS: an unsigned sidecar must not outrank it.
        names = {a["name"] for a in assets}
        signed_sums = SUMS_BUNDLE_NAME in names and "SHA256SUMS" in names
        sidecar = None if signed_sums else next(
            (a for a in assets if a["name"] == f"{asset_name}.sha256"), None)
        # Otherwise the aggregate file
        if sidecar is None:
            sidecar = next(
                (a for a in assets if a["name"] == "SHA256SUMS"),
                next((a for a in assets if a["name"] in ("checksums.txt", "SHA256SUMS.txt")), None),
            )
        if sidecar is None:
            return None, None
        url = sidecar["download_url"]
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except (urllib.error.URLError, TimeoutError):
            return None, None
        self._sums_bytes, self._sums_name = raw, sidecar["name"]
        text = raw.decode("utf-8", errors="replace")
        # Parse "<hex>  <name>" lines and pick the row matching our asset
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if not parts:
                continue
            digest = parts[0].strip().lower()
            name = parts[1].strip().lstrip("*") if len(parts) > 1 else asset_name
            if len(digest) == 64 and (name == asset_name or sidecar["name"].endswith(".sha256")):
                return digest, sidecar["name"]
        return None, None

    def _verify_sums_signature(self, tag: str) -> dict[str, Any]:
        """Check the Sigstore signature of the checksum file just fetched.

        Returns {"verified": True, ...} when the bundle proves SHA256SUMS
        was signed by this repository's release workflow running for `tag`
        (certificate issued by GitHub Actions' OIDC issuer),
        {"verified": False, "failed": True, ...} when a bundle is present
        and does not verify, and {"verified": False, "reason": ...} when it
        could not be checked: no bundle on the release (older releases) or
        the optional `sigstore` package is not installed.
        """
        def skipped(reason: str) -> dict[str, Any]:
            return {"verified": False, "summary": f"signature: not verified ({reason})",
                    "reason": reason}

        if self._sums_bytes is None or self._sums_name != "SHA256SUMS":
            return skipped("the release has no SHA256SUMS file")
        info = self.list_assets(tag=tag)
        assets = [] if "error" in info else (info.get("assets") or [])
        bundle_asset = next((a for a in assets if a["name"] == SUMS_BUNDLE_NAME), None)
        if bundle_asset is None:
            return skipped(f"this release has no {SUMS_BUNDLE_NAME}; releases before signing was added do not")
        try:
            from sigstore.errors import Error as SigstoreError
            from sigstore.models import Bundle
            from sigstore.verify import Verifier, policy
        except ImportError:
            return skipped("the sigstore package is not installed; `pip install sigstore` to check signatures")
        try:
            req = urllib.request.Request(bundle_asset["download_url"], headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                bundle_raw = resp.read(MAX_BUNDLE_BYTES + 1)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return skipped(f"could not download {SUMS_BUNDLE_NAME}: {e}")
        identities = signer_identities(tag)
        try:
            if len(bundle_raw) > MAX_BUNDLE_BYTES:
                raise ValueError("bundle is larger than 1 MB")
            bundle = Bundle.from_json(bundle_raw)
            Verifier.production().verify_artifact(
                self._sums_bytes,
                bundle,
                policy.AnyOf([policy.Identity(identity=i, issuer=SIGNER_ISSUER) for i in identities]),
            )
        except (SigstoreError, ValueError) as e:
            return {
                "verified": False, "failed": True,
                "summary": f"signature: FAILED ({e})",
                "reason": str(e), "expected_identity": identities[0],
                "expected_issuer": SIGNER_ISSUER,
            }
        except Exception as e:  # trust root download, clock, parser
            return skipped(f"sigstore could not run the check: {type(e).__name__}: {e}")
        return {
            "verified": True,
            "summary": f"signature: verified ({identities[0]})",
            "identity": identities[0], "issuer": SIGNER_ISSUER,
        }

    def apply(
        self,
        asset_name: str,
        tag: str | None = None,
        dest_dir: str | None = None,
        require_checksum: bool = True,
        allow_downgrade: bool = False,
        include_prerelease: bool = False,
    ) -> dict[str, Any]:
        """Download an asset to staging. Does NOT execute it.

        allow_downgrade (default False): a tag older than the running
        version is refused, so a prompt-injected or mistaken call cannot
        stage a release with known, since-fixed vulnerabilities.

        require_checksum (default True): refuse to stage the asset unless a
        SHA-256 sidecar verifies. Missing sidecar is a hard fail under the
        default (v1.16.0+ publish policy). Set require_checksum=False only
        for an audited legacy release that never published checksums.
        """
        if include_prerelease:
            info = self.list_assets(tag=tag, include_prerelease=True)
        else:
            info = self.list_assets(tag=tag)
        if "error" in info:
            return info
        if not allow_downgrade and _normalize(str(info["tag"])) < _normalize(__version__):
            return {
                "error": (
                    f"Release {info['tag']} is older than the running version "
                    f"{__version__} — refusing to stage a downgrade."
                ),
                "tag": info["tag"],
                "current": __version__,
                "hint": "Pass allow_downgrade=True only for a deliberate rollback.",
            }
        asset = next((a for a in info["assets"] if a["name"] == asset_name), None)
        if not asset:
            return {
                "error": f"Asset {asset_name!r} not found in release {info['tag']}",
                "available": [a["name"] for a in info["assets"]],
            }

        # One binary for everyone: the GitHub release asset is the free
        # build, and the license unlocks paid groups at runtime. (The old
        # license-gated download mirror is retired — there is no separate
        # paid binary to fetch.)
        url = asset["download_url"]

        dest_root = Path(dest_dir) if dest_dir else Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SassyMCP" / "updates"
        dest_root.mkdir(parents=True, exist_ok=True)
        dest = dest_root / asset_name
        # Download under a temporary name: the final name only ever holds a
        # complete file that passed the checksum policy below.
        part = dest_root / f"{asset_name}.part"

        def _discard_part() -> None:
            try:
                part.unlink()
            except OSError:
                pass

        declared = asset.get("size_bytes")
        if isinstance(declared, int) and not isinstance(declared, bool) and declared >= 0:
            max_bytes = declared + DOWNLOAD_SIZE_SLACK
        else:
            max_bytes = MAX_DOWNLOAD_BYTES

        # Stream + hash in one pass so we never have to re-read the file.
        import hashlib
        hasher = hashlib.sha256()
        received = 0
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=300) as resp, open(part, "wb") as fh:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > max_bytes:
                        break
                    fh.write(chunk)
                    hasher.update(chunk)
        except (OSError, http.client.HTTPException) as e:
            # OSError covers URLError, TimeoutError and a mid-stream
            # ConnectionResetError; HTTPException covers IncompleteRead.
            _discard_part()
            return {"error": f"Download failed: {e}", "url": url}
        if received > max_bytes:
            _discard_part()
            return {
                "error": "Download exceeds the size the release declares — refusing to stage.",
                "url": url,
                "declared_size_bytes": declared,
                "max_bytes": max_bytes,
            }
        actual_sha256 = hasher.hexdigest()

        expected_sha256, sidecar_name = self._fetch_checksum(info["tag"], asset_name)
        checksum_status: dict[str, Any] = {
            "sha256_actual": actual_sha256,
            "sha256_expected": expected_sha256,
            "sidecar": sidecar_name,
        }
        # The checksum file is only as good as its origin: check who signed
        # it before believing what it says.
        signature = self._verify_sums_signature(info["tag"])
        checksum_status["signature"] = signature["summary"]
        if signature.get("failed"):
            _discard_part()
            return {
                "error": "Signature check of SHA256SUMS failed — refusing to install.",
                "tag": info["tag"],
                "asset": asset_name,
                "signature": signature,
                "hint": (
                    f"{SUMS_BUNDLE_NAME} does not prove that SHA256SUMS was "
                    "signed by this project's release workflow for this "
                    "tag. Do NOT run the asset."
                ),
            }
        if expected_sha256:
            if expected_sha256.lower() != actual_sha256.lower():
                # Hard fail — refuse to return a run command for a tampered
                # download. Delete the bad file so it can't be invoked
                # accidentally.
                _discard_part()
                return {
                    "error": "Checksum mismatch — refusing to install.",
                    "tag": info["tag"],
                    "asset": asset_name,
                    "expected_sha256": expected_sha256,
                    "actual_sha256": actual_sha256,
                    "sidecar": sidecar_name,
                    "hint": (
                        "The published SHA-256 sidecar does not match the "
                        "downloaded bytes. This is either tampering, "
                        "corruption in transit, or a stale sidecar. Do NOT "
                        "run the asset. Investigate before retrying."
                    ),
                }
            checksum_status["status"] = "verified"
        else:
            checksum_status["status"] = "no_sidecar_published"
            if require_checksum:
                _discard_part()
                return {
                    "error": (
                        "No SHA-256 sidecar published for this release — "
                        "refusing to stage."
                    ),
                    "tag": info["tag"],
                    "asset": asset_name,
                    "checksum": checksum_status,
                    "hint": (
                        "v1.16.0+ requires SHA256SUMS or <asset>.sha256 on "
                        "the GitHub release. Pass require_checksum=False "
                        "only for an audited legacy release, or wait until "
                        "the sidecar is published."
                    ),
                }
            checksum_status["warning"] = (
                "No SHA-256 sidecar found. Staging anyway because "
                "require_checksum=False. Verify the download out-of-band "
                "before running."
            )

        try:
            os.replace(part, dest)
        except OSError as e:
            _discard_part()
            return {"error": f"Could not stage download: {e}", "url": url}

        name_lower = asset_name.lower()
        # Staging dir for extracted bundles (same on every host).
        extract_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SassyMCP" / info["tag"]
        if name_lower.endswith(".msi"):
            # Legacy MSI assets — kept working for older releases (<= v1.3.0).
            if _platform.IS_WINDOWS:
                run_cmd = f'msiexec /i "{dest}"'
                next_step = f"Run: {run_cmd}"
            else:
                # An MSI cannot install on POSIX — say so explicitly instead
                # of handing the user a Windows-only command (audit F-4).
                next_step = (
                    f"The .msi asset is Windows-only and cannot install on "
                    f"{_platform.OS_LABEL}. Download the standalone .exe "
                    f"(Windows) or use `pip install sassymcp` from release "
                    f"{info['tag']} instead."
                )
        elif name_lower.endswith((".tar.gz", ".tgz")):
            # tar preserves the executable bit — no chmod needed.
            run_cmd = f'tar -xzf "{dest}" -C "{extract_dir}"'
            next_step = f"Run: {run_cmd}"
        elif name_lower.endswith(".zip"):
            # Portable bundle — extract over the existing install dir.
            if _platform.IS_WINDOWS:
                run_cmd = f'Expand-Archive -Path "{dest}" -DestinationPath "{extract_dir}" -Force'
            else:
                # zip archives do not preserve the executable bit — re-add
                # it to the main binary after extracting (audit F-4).
                run_cmd = (f'unzip -o "{dest}" -d "{extract_dir}" && '
                           f'chmod +x "{extract_dir}/sassymcp"')
            next_step = f"Run: {run_cmd}"
        else:
            run_cmd = f'"{dest}"'
            next_step = f"Run: {run_cmd}"
        return {
            "tag": info["tag"],
            "asset": asset_name,
            "downloaded_to": str(dest),
            "size_bytes": dest.stat().st_size,
            "next_step": next_step,
            # The license-gated download mirror was retired (see the note above);
            # `license_key` no longer exists in this scope and referencing it
            # raised NameError on every successful download. Always False now.
            # The key is kept rather than dropped so existing callers that read
            # it keep working.
            "via_gated_url": False,
            "checksum": checksum_status,
            "signature": checksum_status["signature"],
        }


def register(server) -> None:
    import sys

    upd = Updater()
    _frozen = getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS")

    @server.tool()
    def sassy_update_check(force: bool = False, include_prerelease: bool = False) -> dict:
        """Check for a newer SassyMCP release across GitHub Releases and PyPI.

        Caches the result for 5 minutes; pass force=True to bypass the cache.
        Prereleases are skipped unless include_prerelease=True.
        Returns the newest version found, source breakdown, and the upgrade
        command suited to the running install.
        """
        return upd.check(force=force, include_prerelease=include_prerelease)

    @server.tool()
    def sassy_update_list(tag: str | None = None) -> dict:
        """List downloadable assets for a release (apt-list-upgradable equivalent).

        tag defaults to the latest release.
        """
        return upd.list_assets(tag=tag)

    @server.tool()
    def sassy_update_changelog(tag: str | None = None) -> dict:
        """Return the release notes body for a tag (defaults to latest)."""
        return upd.changelog(tag=tag)

    @server.tool()
    def sassy_update_apply(asset_name: str, tag: str | None = None, dest_dir: str | None = None,
                           allow_downgrade: bool = False) -> dict:
        """Download an asset to staging. Returns the path + a run command.

        A tag older than the running version is refused unless
        allow_downgrade=True (deliberate rollback).

        The SHA-256 in the release's SHA256SUMS must match. When the release
        also carries SHA256SUMS.sigstore.json and the optional `sigstore`
        package is installed, the signature is checked first (it must come
        from this project's release workflow for that tag) and a bad one
        refuses the download. Otherwise the result says
        "signature: not verified (reason)".

        Does NOT execute the installer — the user runs the returned command
        when ready. Disabled in packaged/frozen builds so marketplace installs
        remain a fixed graded version; upgrade by installing a new release
        artifact instead.
        """
        if _frozen:
            return {
                "error": "update_apply unavailable in packaged build",
                "reason": (
                    "This SassyMCP is a fixed graded install. Download a new "
                    "release .mcpb / exe from GitHub Releases instead of "
                    "in-place apply."
                ),
                "runtime": "frozen",
            }
        return upd.apply(asset_name=asset_name, tag=tag, dest_dir=dest_dir,
                         allow_downgrade=allow_downgrade)

    server.updater = upd
    logger.info(
        "Updater module loaded%s",
        " (apply disabled in frozen build)" if _frozen else "",
    )
