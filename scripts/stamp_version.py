#!/usr/bin/env python3
# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Write the version from sassymcp/__init__.py into every file that carries it.

sassymcp/__init__.py is the only place the version is bumped by hand. This
script copies it into:

  server.json                         .version and the pypi package's .version
  mcpb/manifest.json                  .version
  sassymcp-vscode/package.json        .version
  sassymcp-vscode/package-lock.json   .version and .packages[""].version
  installer.wxs                       <Product Version="...">
  README.md                           the "Current version: v..." line

It does not touch the fields that only exist once a release is built: the
.mcpb download URL and fileSha256 in server.json are written by the
publish-registry job in .github/workflows/release.yml.

    python scripts/stamp_version.py           # write
    python scripts/stamp_version.py --check   # exit 1 if any file disagrees

Standard library only, so the release workflow can run it before anything
is installed. Files are edited in place as text; their formatting is kept.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_JSON_VERSION = r'("version"\s*:\s*")[^"]*(")'

# (file, pattern with the version between group 1 and group 2, occurrences)
TARGETS: list[tuple[str, str, int]] = [
    ("server.json", _JSON_VERSION, 2),
    ("mcpb/manifest.json", _JSON_VERSION, 1),
    ("sassymcp-vscode/package.json", _JSON_VERSION, 1),
    ("sassymcp-vscode/package-lock.json", _JSON_VERSION, 2),
    ("installer.wxs", r'(<Product\b[^>]*?\bVersion=")[^"]*(")', 1),
    ("README.md", r"(\*Current version: v)[0-9][0-9A-Za-z.+-]*( \|)", 1),
]


def source_version(root: Path = ROOT) -> str:
    text = (root / "sassymcp" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    if not m:
        raise SystemExit("could not parse __version__ from sassymcp/__init__.py")
    return m.group(1)


def stamped(text: str, pattern: str, count: int, version: str, name: str) -> str:
    """`text` with its first `count` matches of `pattern` set to `version`."""
    found = len(re.findall(pattern, text))
    if found < count:
        raise SystemExit(f"{name}: expected {count} version field(s), found {found}")
    return re.sub(pattern, lambda m: m.group(1) + version + m.group(2), text, count=count)


def run(check: bool = False, root: Path = ROOT) -> list[str]:
    """Stamp (or with check=True only compare). Returns the files that differ."""
    version = source_version(root)
    differing = []
    for name, pattern, count in TARGETS:
        path = root / name
        # newline="" keeps each file's own line endings.
        with open(path, encoding="utf-8", newline="") as f:
            old = f.read()
        new = stamped(old, pattern, count, version, name)
        if new != old:
            differing.append(name)
            if not check:
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(new)
    return differing


def main(argv: list[str]) -> int:
    check = "--check" in argv
    version = source_version()
    differing = run(check=check)
    if check:
        for name in differing:
            print(f"{name}: version is not {version}")
        if differing:
            print("Run: python scripts/stamp_version.py")
            return 1
        print(f"All version fields are {version}")
        return 0
    for name in differing:
        print(f"{name} -> {version}")
    if not differing:
        print(f"Nothing to do: all version fields are {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
