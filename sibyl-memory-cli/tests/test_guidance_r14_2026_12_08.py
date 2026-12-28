"""R14 (2026-12-08): the skill, the migrate extraction prompt (every harness)
and the MCP memory_remember docstring tell the agent to keep keys in a secret
manager such as Doppler and never point at a purge tool or at write-time
redaction (purge itself was dropped 2026-12-13; erasure is delete, then
`sibyl memory compact`)."""
from __future__ import annotations

from pathlib import Path

import pytest

from sibyl_memory_cli import migrate as M

ROOT = Path(__file__).resolve().parents[2]


def _check(text: str) -> None:
    assert "secret manager" in text and "Doppler" in text
    assert "memory_purge" not in text and "redacted" not in text


def test_skill_text():
    _check((ROOT / "skills" / "sibyl-memory" / "SKILL.md").read_text())
    text = (ROOT / "skills" / "sibyl-memory" / "SKILL.md").read_text()
    assert "purge" not in text and "sibyl memory compact" in text


@pytest.mark.parametrize("harness", sorted(M.EXTRACTION_TOOL))
def test_migrate_prompt(harness, tmp_path):
    _check(M.extraction_prompt(harness, tmp_path, ["CLAUDE.md"]))


def test_mcp_remember_docstring():
    server = (ROOT / "sibyl-memory-mcp" / "src" / "sibyl_memory_mcp" / "server.py").read_text()
    start = server.index("def memory_remember(")
    doc = server[start:server.index('"""', server.index('"""', start) + 3)]
    _check(doc)
