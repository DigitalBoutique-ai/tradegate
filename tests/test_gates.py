"""Acceptance gates 2, 3 and 6, enforced as tests so they cannot silently regress."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parents[1] / "tradegate" / "core"
ROOT = CORE.parents[1]


def test_gate2_no_float_calls_in_core():
    hits = [f"{p.name}:{i}" for p in CORE.glob("*.py")
            for i, line in enumerate(p.read_text().splitlines(), 1) if "float(" in line]
    assert hits == []


def test_gate3_core_imports_only_stdlib_or_core():
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    bad = []
    for p in CORE.glob("*.py"):
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:  # relative import inside tradegate.core
                    continue
                names = [node.module or ""]
            else:
                continue
            bad += [f"{p.name}: {n}" for n in names if n.split(".")[0] not in stdlib]
    assert bad == []


def test_gate6_readme_first_paragraph():
    text = (ROOT / "README.md").read_text()
    first_para = text.split("\n\n")[1]
    assert "never places orders" in first_para and "never handles credentials" in first_para
