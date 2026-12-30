# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""CI workflow shape. Parsed as text: PyYAML is not a project dependency."""
from __future__ import annotations

import re
from pathlib import Path

CI = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml").read_text(
    encoding="utf-8")


def _job(name: str) -> str:
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [\w-]+:\n|\Z)", CI, re.S | re.M)
    assert m, f"no job {name!r}"
    return m.group(1)


def test_macos_runs_on_one_python_only_the_newest():
    test = _job("test")
    assert not re.search(r"^\s+os: \[.*macos", test, re.M), \
        "macOS must not be multiplied by the Python list"
    assert re.findall(r'- os: macos-latest\n\s+python: "([\d.]+)"', test) == ["3.13"]


def test_linux_matrix_covers_312():
    test = _job("test")
    assert re.search(r'python: \["3\.11", "3\.13"\]', test)
    assert re.search(r'- os: ubuntu-latest\n\s+python: "3\.12"', test)


def test_every_job_has_a_timeout():
    jobs = re.findall(r"^  ([\w-]+):\n", CI[CI.index("\njobs:"):], re.M)
    assert {"test", "lint", "policy-worker"} <= set(jobs)
    for name in jobs:
        assert re.search(r"^    timeout-minutes: \d+$", _job(name), re.M), f"{name} has no timeout"


def test_lint_job_is_non_blocking_and_audits_the_lock():
    lint = _job("lint")
    assert re.search(r"^    continue-on-error: true$", lint, re.M)
    assert "ruff check . --select E9,F63,F7,F82" in lint
    assert "uv export --locked" in lint and "pip-audit" in lint


def test_pushes_to_main_are_not_cancelled_mid_queue():
    assert "cancel-in-progress: true" not in CI
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in CI


def test_permissions_stay_read_only_and_no_unverified_action_was_added():
    assert re.search(r"^permissions:\n  contents: read\n", CI, re.M)
    assert "write" not in re.sub(r"#.*", "", CI)
    used = set(re.findall(r"uses: (\S+)", CI))
    assert used == {"actions/checkout@v4", "astral-sh/setup-uv@v6", "actions/setup-node@v4"}
