# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""The PyInstaller spec must bundle what the server loads by name.

Tool modules are imported through `__import__` and data files are read
relative to `__file__`, so PyInstaller's static analysis sees neither. The
spec is parsed as text here; PyInstaller is not run.
"""
from __future__ import annotations

import ast
import fnmatch
from pathlib import Path

from sassymcp.modules._tool_loader import TOOL_GROUPS

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "sassymcp.spec"
PKG = ROOT / "sassymcp"


def _analysis_call() -> ast.Call:
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Analysis":
            return node
    raise AssertionError("no Analysis(...) call in sassymcp.spec")


def _kw(name: str) -> ast.AST:
    return next(k.value for k in _analysis_call().keywords if k.arg == name)


def _strings(node: ast.AST) -> set[str]:
    return {n.value for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def test_every_tool_group_module_is_a_hidden_import():
    hidden = _strings(_kw("hiddenimports"))
    wanted = {f"sassymcp.modules.{m}" for g in TOOL_GROUPS.values() for m in g["modules"]}
    assert not sorted(wanted - hidden), (
        "modules loaded by name but missing from hiddenimports "
        "(their tools would silently be absent from the frozen build)")


def test_every_module_file_is_covered_by_collect_submodules():
    """Belt and braces for modules added later: the whole package is collected."""
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    collected = [
        t.id
        for node in ast.walk(tree) if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and getattr(node.value.func, "id", "") == "collect_submodules"
        and _strings(node.value) == {"sassymcp.modules"}
        for t in node.targets if isinstance(t, ast.Name)
    ]
    assert collected, "spec does not call collect_submodules('sassymcp.modules')"
    names = {n.id for n in ast.walk(_kw("hiddenimports")) if isinstance(n, ast.Name)}
    assert set(collected) & names, "collect_submodules result is not added to hiddenimports"


def test_every_runtime_data_file_is_in_datas():
    datas = ast.literal_eval(_kw("datas"))
    data_files = [
        p.relative_to(ROOT).as_posix()
        for p in PKG.rglob("*")
        if p.is_file() and p.suffix not in (".py", ".pyc") and "__pycache__" not in p.parts
    ]
    assert data_files, "expected the package to ship at least one data file"
    missing = [
        rel for rel in data_files
        if not any(fnmatch.fnmatch(rel, src) and dest == str(Path(rel).parent.as_posix())
                   for src, dest in datas)
    ]
    assert not missing, f"read at runtime but not bundled (or bundled to the wrong dir): {missing}"


def test_files_the_code_reads_next_to_itself_exist_and_are_listed():
    """The two known `Path(__file__)`-relative reads, pinned by name."""
    datas = ast.literal_eval(_kw("datas"))
    sources = [src for src, _dest in datas]
    assert "_browser_page.js" in (PKG / "modules" / "browser.py").read_text(encoding="utf-8")
    assert any(fnmatch.fnmatch("sassymcp/_browser_page.js", s) for s in sources)
    assert '"skills"' in (PKG / "install.py").read_text(encoding="utf-8")
    assert any(fnmatch.fnmatch("sassymcp/skills/sassymcp-tools.md", s) for s in sources)
