<!--
   Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
   SPDX-License-Identifier: Apache-2.0
-->
# Supply chain

## Dependencies: pyproject ranges vs uv.lock

`pyproject.toml` declares dependency *ranges* (e.g. `mcp>=1.28.1,<2.0.0`,
`psutil>=5.9.0`, `cryptography>=50.0.0`; `pywinauto` is win32-only and the
`pyobjc-framework-*` pair is darwin-only). `uv.lock` pins exact resolved
versions within those ranges for reproducible developer builds (`uv sync`).
The two have been verified consistent; `uv.lock` is only consumed by `uv`
— **pip installs do not read `uv.lock`** and resolve from the pyproject
ranges at install time.

## SHA-256 sidecar verification and its trust limit

The self-updater (`sassymcp/modules/updater.py`) verifies downloaded release
assets against a SHA-256 sidecar: `_fetch_checksum()` looks for
`<asset_name>.sha256`, `SHA256SUMS`, or `checksums.txt` in the release's
asset list, and `apply(..., require_checksum=True)` refuses to hand back a
run command when a sidecar is published but verification fails. When no
sidecar is published (many older releases predate sidecar publication), the
check downgrades to a warning rather than refusing.

Trust limit: the sidecar is fetched from the same channel (the GitHub release
page) as the asset it verifies, so a compromised channel could replace both.
That is what the signature is for.

## Signed checksums

From the first release after v1.21.2, the release workflow signs
`SHA256SUMS` with Sigstore keyless signing and attaches the bundle as
`SHA256SUMS.sigstore.json`. Before it trusts a checksum, the updater
verifies that bundle when the optional `sigstore` package can be imported:
the signing certificate must name this repository's
`.github/workflows/release.yml` at `refs/tags/<the tag being installed>`
and be issued by `https://token.actions.githubusercontent.com`. A bundle
that is present and does not verify refuses the download. With a signed
`SHA256SUMS` on the release, a per-asset `.sha256` file is ignored.

When the package is not installed, or the release has no bundle (every
release up to v1.21.2), the updater keeps the checksum behavior above and
its result says `signature: not verified (reason)`. A missing bundle is not
refused, so the manual `cosign verify-blob` in `docs/RELEASE-PROVENANCE.md`
remains the stronger check. The release workflow with signing has not run
yet (it runs on a tag).

## Pillow CVE-2026-137940 (note of 2026-12-31)

`pip-audit` flags the locked `pillow 13.0.0`. The advisory
(GHSA-rr9w-vmjp-9cg9) is an integer overflow in `PIL.ImageMath` integer
divide and modulo: dividing `INT32_MIN` by `-1` raises a hardware exception
and crashes the process. It needs an attacker-supplied mode `I` image (a
crafted TIFF, for example) *and* an application that runs an `ImageMath`
divide or modulo with a `-1` operand on it. The advisory text says it is
fixed in Pillow 13.1.0; on 2026-12-31 the newest Pillow on PyPI was 13.0.0,
so there was nothing to upgrade to.

Judgement: **not reachable in SassyMCP.** Nothing in `sassymcp/` imports
`ImageMath` (the code uses `Image`, `ImageGrab`, `ImageOps`, `ImageStat`,
`ImageChops`, `ImageFilter` and `ImageDraw`), and no other Pillow module
calls it. The images SassyMCP opens are screenshots it takes itself, PNGs
from `adb screencap`, and page screenshots written by the browser it
drives; even those are never passed to `ImageMath`. The worst outcome of the
bug is a crash, not code execution. `tests/test_fix_ship_supply.py` fails if
`ImageMath` is ever used. Action: bump the lock (`uv lock --upgrade-package
pillow`) when 13.1.0 is published.

## Publishing path

PyPI publishes use OIDC Trusted Publishing (`pypa/gh-action-pypi-publish`
with `id-token: write`); no long-lived PyPI API token exists in CI. The
Windows exe, macOS universal binary, DXT/MCPB bundle, and VSIX are built on
GitHub-hosted runners per `.github/workflows/release.yml`, with runtime
dependencies installed from `uv.lock` (`uv sync --locked`). The Docker
image's base is pinned by digest; its Python dependencies are still resolved
from the `pyproject.toml` ranges.
