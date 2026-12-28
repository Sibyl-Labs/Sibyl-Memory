"""0.3.1 is the langgraph-checkpoint security pin only (R12, 2026-12-08).

The package declares exactly the two dependencies below, carries no credential
masking of its own (the client's read gate applies to every store), and says
nothing about masking in its README or its 0.3.1 CHANGELOG section.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dependencies_exact() -> None:
    # Python 3.10 (the CI floor job) has no tomllib: read the one list by hand.
    text = (ROOT / "pyproject.toml").read_text()
    block = re.search(r"^dependencies = \[(.*?)\]", text, re.S | re.M).group(1)
    deps = re.findall(r'"([^"]+)"', block)
    assert deps == ["sibyl-memory-client>=0.9.0", "langgraph-checkpoint>=4.1.1,<5"]


def test_no_masking_claims() -> None:
    readme = (ROOT / "README.md").read_text().lower()
    log = (ROOT / "CHANGELOG.md").read_text()
    section = re.search(r"## \[0\.3\.1\].*?(?=\n## \[)", log, re.S).group(0).lower()
    for word in ("redact", "mask"):
        assert word not in readme
        assert word not in section


def test_src_imports_no_redaction() -> None:
    for py in (ROOT / "src").rglob("*.py"):
        tree = ast.parse(py.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("sibyl_memory_client.redact"), py
                assert "redact" not in {a.name for a in node.names}, py
            elif isinstance(node, ast.Import):
                assert all(not a.name.startswith("sibyl_memory_client.redact")
                           for a in node.names), py
