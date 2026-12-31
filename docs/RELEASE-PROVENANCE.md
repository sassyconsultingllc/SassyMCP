<!--
   Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
   SPDX-License-Identifier: Apache-2.0
-->
# Release provenance

> **Status, 2026-12-31.** Signing and attestation (the sections "Verify a
> download" and "What is attested" below) were added to
> `.github/workflows/release.yml` after v1.21.2. That workflow only runs on
> a tag, so it is **untested until the next release**. Releases up to and
> including v1.21.2 have a `SHA256SUMS` file at most, no signature and no
> attestation.

How a SassyMCP release is built, published, and verified end-to-end: from
the git tag, through the GitHub Actions release workflow, through OIDC
Trusted Publishing to PyPI and the MCP Registry, to what a user can
actually verify on their machine.

## Provenance chain (verified from `.github/workflows/release.yml`)

Single workflow file: `.github/workflows/release.yml` (`name: Release`).

1. **Trigger — the tag push.** `on: push: tags: - "v*.*.*"` (plus
   `workflow_dispatch` for manual artifact builds, which never publish).
   The owner pushes a tag like `v1.16.0` after commit. Every build job
   first asserts the tag matches `__version__` in `sassymcp/__init__.py`
   and fails the run otherwise — you cannot tag `v1.16.0` while the
   source still says `1.15.2`.
2. **Build jobs (per-platform, GitHub-hosted runners).**
   - `build-exe` — PyInstaller builds `dist/sassymcp.exe` on
     `windows-latest`; smoke-tested via `--help`.
   - `build-dxt` — packs the exe into a byte-identical
     `sassymcp-v<ver>.mcpb` + `sassymcp-v<ver>.dxt` bundle with the
     official `@anthropic-ai/mcpb` CLI. Manifest version auto-synced to
     `__version__`.
   - `build-vsix` — `vsce` packages the VS Code extension; `package.json`
     version synced to `__version__` first.
   - `build-macos` (x86_64 + arm64 native runners) →
     `build-macos-universal` — `lipo` merges a universal2
     `sassymcp-macos` binary. **Note: unsigned** — Gatekeeper quarantines
     it as an unidentified developer binary (see `publish` step in the
     workflow for the exact user workaround).
3. **GitHub Release** (`release` job, after `test` and every build).
   Downloads all artifacts, writes and signs `SHA256SUMS`, attests every
   file, and creates the GitHub Release with `gh release create`, attaching
   `sassymcp.exe`, `sassymcp-macos`, the `.dxt`/`.mcpb`, the `.vsix`, the
   wheel and sdist, `SHA256SUMS` and `SHA256SUMS.sigstore.json`. Release
   notes come from `docs/releases/v<ver>.md` when present, else
   auto-generated.
4. **PyPI** (`build-dist`, then `publish-pypi`). `build-dist` builds the
   sdist + wheel (`uv build`) and verifies the `mcp-name` ownership marker
   survives into wheel METADATA (the MCP Registry later checks it).
   `publish-pypi` uploads those same files
   with `pypa/gh-action-pypi-publish@release/v1` using
   `permissions: id-token: write` — **OIDC Trusted Publishing. No PyPI
   API token exists in CI; nothing to leak or rotate.** `skip-existing:
   true` so a re-run after a successful PyPI upload doesn't hard-fail
   (the v1.15.0 lesson) and doesn't block the registry publish.
5. **MCP Registry** (`publish-registry` job, `needs: [release, publish-pypi]`).
   Stamps `server.json` with this release's version, the `.mcpb` release-asset
   URL, and its SHA-256 (`fileSha256`); confirms the asset URL returns 200;
   authenticates with `./mcp-publisher login github-oidc` (again OIDC, no
   secret); then `validate` + `publish`.
6. **VS Code Marketplace** (`publish-vsix` job). Only fires on real tags
   **and** when the repo variable `PUBLISH_VSIX == 'true'`, using the
   `VSCE_PAT` secret — currently a token-based path, not OIDC.

## Verify a download

Every release from the first one after v1.21.2 attaches, next to the
files themselves:

- `SHA256SUMS`: one line per release file (`sassymcp.exe`,
  `sassymcp-macos`, the `.dxt`, `.mcpb`, `.vsix`, the wheel and the sdist).
- `SHA256SUMS.sigstore.json`: the Sigstore signature of `SHA256SUMS`, made
  by the release workflow with no long-lived key ("keyless").

Download the file you want plus those two into one folder. Replace
`v1.22.0` with the release tag.

**1. Check who signed the checksum file** ([cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 2.4 or newer):

```sh
cosign verify-blob SHA256SUMS \
  --bundle SHA256SUMS.sigstore.json --new-bundle-format \
  --certificate-identity-regexp '(?i)^https://github\.com/sassyconsultingllc/sassymcp/\.github/workflows/release\.yml@refs/tags/v1\.22\.0$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

`Verified OK` means `SHA256SUMS` was signed by this repository's
`release.yml` running for that tag, with a certificate issued for GitHub
Actions. (`(?i)` only makes the repository name case-insensitive.)

**2. Check the file against it:**

```sh
sha256sum --check --ignore-missing SHA256SUMS      # Linux
shasum -a 256 --check --ignore-missing SHA256SUMS  # macOS
```

```powershell
# Windows: compare with the line for the file in SHA256SUMS
(Get-FileHash .\sassymcp.exe -Algorithm SHA256).Hash.ToLower()
```

**Or, instead of 1 and 2, check the build attestation** (GitHub CLI 2.49 or
newer; works on any single release file):

```sh
gh attestation verify sassymcp.exe \
  --repo sassyconsultingllc/SassyMCP \
  --signer-workflow sassyconsultingllc/SassyMCP/.github/workflows/release.yml
```

**From inside SassyMCP.** `sassy_update_apply` checks the signature by
itself before it trusts a checksum, when the `sigstore` Python package is
installed (`pip install sigstore`; it is optional and not bundled in the
prebuilt binaries). Its result has a `signature` field:

- `signature: verified (...)`: signed by the release workflow for that tag.
- `signature: not verified (reason)`: the package is not installed, or the
  release has no `SHA256SUMS.sigstore.json` (older releases). The SHA-256
  check still ran.
- A signature that is present and wrong refuses the download.

**PyPI.** `pip install sassymcp` gets the same wheel and sdist that are
listed in `SHA256SUMS`. PyPI shows the Trusted Publisher (this repository's
`release.yml`) on the release page.

## What is attested

- **Signed checksums.** The `release` job writes `SHA256SUMS` over every
  attached file, signs it with `cosign sign-blob` using the workflow run's
  OIDC identity, verifies its own signature, and only then creates the
  release.
- **Build provenance.** `actions/attest-build-provenance` records, for
  every attached file and for `SHA256SUMS`, which workflow, commit and run
  produced it.
- **One build for PyPI and GitHub.** `build-dist` builds the wheel and
  sdist once. `release` signs and attests those files and `publish-pypi`
  uploads the same files.
- **Nothing publishes on a broken build.** `release` and `publish-pypi`
  need the test suite and every build job to pass.
- **Dependencies from the lock.** The Windows and macOS binaries are built
  from `uv sync --locked` (exact versions and hashes from `uv.lock`).
- **Least privilege.** The workflow default is `contents: read`. Only
  `release` can write to the repository; only `release`, `publish-pypi` and
  `publish-registry` get an OIDC token.
- **OIDC Trusted Publishing for PyPI and the MCP Registry**: no long-lived
  publish tokens for those two.
- **Tag and source version must match**, checked in the build jobs.

## What is not covered

- **A missing signature is reported, not refused.** Releases up to v1.21.2
  have none, so `sassy_update_apply` falls back to the SHA-256 check when
  `SHA256SUMS.sigstore.json` is absent. Someone who could replace release
  files could also delete the signature; the result then says `signature:
  not verified`. Use the `cosign` command above when it matters.
- **Actions are pinned by tag, not by commit.** `actions/checkout@v4` and
  the others in `release.yml` and `ci.yml` should be pinned to full commit
  SHAs. The SHAs could not be looked up when this was written.
- **PyInstaller, hatchling and the `@anthropic-ai/mcpb` and `vsce` tools**
  are installed at build time at whatever version is current; they are not
  in `uv.lock`.
- **The Docker image** has its base image pinned by digest, but installs
  Python dependencies from the `pyproject.toml` ranges, not from the lock.
- **macOS universal binary is unsigned** by Apple: no Developer ID signing
  or notarization; Gatekeeper flags it until the user clears quarantine.
- **VSIX publish still uses a long-lived `VSCE_PAT` token** rather than
  OIDC.

## Historical: the v1.16.0 dist artifacts and their SHA256SUMS

Generated in CI by `python -m build` (`publish-pypi` job); rebuilt locally
2026-09-21 for release staging. Filename pattern:

- `sassymcp-1.16.0-py3-none-any.whl`
- `sassymcp-1.16.0.tar.gz`

Checksums (file `SHA256SUMS`, GNU coreutils format):

```
be1d9bae1680e61d3cf792714313e6213d4a0cc2c65db9ebcb132ca5a5adfe97  sassymcp-1.16.0-py3-none-any.whl
26e18a4955802de8da5e7252c2cbeba729e297854d18afe67b2d019a077aba0f  sassymcp-1.16.0.tar.gz
```

Both artifacts' internal metadata (`METADATA` in the wheel, `PKG-INFO` in
the sdist) were sanity-checked to carry `Name: sassymcp`, `Version:
1.16.0`.

### How those were checked (v1.16.0, before signing)

**Manual check (any artifact):**

```sh
sha256sum -c SHA256SUMS        # in the same directory as the artifacts
# or, without the file:
sha256sum sassymcp-1.16.0-py3-none-any.whl
# compare the output with the SHA256SUMS entry above
```

**At install time (pip hash-checking mode):**

```sh
pip download sassymcp==1.16.0 --no-deps -d ./pkgs
pip install --require-hashes -r <(printf 'sassymcp==1.16.0 \\\n    --hash=sha256:be1d9bae1680e61d3cf792714313e6213d4a0cc2c65db9ebcb132ca5a5adfe97\n') ./pkgs/sassymcp-1.16.0-py3-none-any.whl
```

Note the integrity caveat: hashes here prove *file integrity*, not origin.
For releases made before signing was added, origin rests on trust in the
GitHub release channel and the OIDC-published PyPI listing. For later
releases use "Verify a download" at the top of this page.
