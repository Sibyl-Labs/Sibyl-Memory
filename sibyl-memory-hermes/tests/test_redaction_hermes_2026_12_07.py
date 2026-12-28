"""Hermes write side (R3, 2026-12-08): the per-turn journal is the ONE write
path that changes stored text. sync_turn, on_pre_compress and on_delegation
all go through provider.save_context, which masks credentials (exact pass)
before storing, always. provider.remember stores values as given (reads are
masked by the client's read gate). The hermes-catalog copy is byte-identical
to the bundled adapter.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from sibyl_memory_hermes import SibylMemoryProvider
from sibyl_memory_hermes._hermes_plugin.adapter import SibylAdapter

AWS = "AKIA" + "ABCDEFGHIJKL7890"
ANTHROPIC = "sk-ant-api03-" + "Q" * 30 + "abcdW1x9"
PKG = Path(__file__).resolve().parents[1]


def _adapter(tmp_path: Path) -> SibylAdapter:
    a = SibylAdapter()
    a._sibyl = SibylMemoryProvider(db_path=str(tmp_path / "adapter.db"),
                                   autoload_credentials=False)
    a._session_id = "test-session"
    a._hermes_home = tmp_path
    return a


def _journal(db: Path) -> str:
    con = sqlite3.connect(str(db))
    try:
        return repr(con.execute("SELECT evaluated, acted, forward, extra FROM journal_events"
                                ).fetchall())
    finally:
        con.close()


def test_journal_redacted_on_write(tmp_path):
    p = SibylMemoryProvider(db_path=str(tmp_path / "p.db"), autoload_credentials=False)
    p.save_context({"user": f"my key {AWS}"}, {"assistant": f"and {ANTHROPIC}"})
    raw = _journal(tmp_path / "p.db")
    assert "[redacted:aws:7890]" in raw and "[redacted:anthropic:W1x9]" in raw
    assert AWS not in raw and ANTHROPIC not in raw
    p.remember("notes", "verbatim", {"text": AWS})
    con = sqlite3.connect(str(tmp_path / "p.db"))
    try:
        body = con.execute("SELECT body FROM entities WHERE name = 'verbatim'").fetchone()[0]
    finally:
        con.close()
    assert AWS in body                                   # stored as given
    assert AWS not in repr(p.recall("notes", "verbatim"))  # read back masked


def test_sync_turn_pre_compress_and_delegation_go_through_save_context(tmp_path):
    a = _adapter(tmp_path)
    a.sync_turn(f"here is my key {ANTHROPIC}", f"noted, and the aws one {AWS}")
    a._sync_thread.join(timeout=10)
    a.on_delegation(f"task with {AWS}", f"result {ANTHROPIC}")
    raw = _journal(tmp_path / "adapter.db")
    assert AWS not in raw and ANTHROPIC not in raw and raw.count("[redacted:") >= 4
    src = (PKG / "src" / "sibyl_memory_hermes" / "_hermes_plugin" / "adapter.py").read_text()
    assert "write_event" not in src and src.count("save_context(") >= 3


def test_catalog_mirror_is_identical():
    bundled = PKG / "src" / "sibyl_memory_hermes" / "_hermes_plugin" / "adapter.py"
    catalog = PKG / "hermes-catalog" / "__init__.py"
    assert bundled.read_bytes() == catalog.read_bytes()


def test_clear_context_names_no_removed_command():
    """Purge was dropped (finish-up 2026-12-13): clear_context no longer
    points at it."""
    doc = SibylMemoryProvider.clear_context.__doc__ or ""
    assert "purge" not in doc and "--secrets" not in doc and "masked" in doc
