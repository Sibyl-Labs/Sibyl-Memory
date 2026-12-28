"""Fix round 3 (2026-12-14): restore staging attaches the source through a
URI-enabled connection, so ``mode=ro`` holds on SQLite builds compiled
without SQLITE_USE_URI (uv's standalone CPython 3.10/3.11/3.13)."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from sibyl_memory_client import MemoryClient, backup as B
from sibyl_memory_client.testing import NullEntitlementGate


def _store(db: Path, n: int = 5) -> Path:
    c = MemoryClient.local(db, entitlement_gate=NullEntitlementGate(), telemetry=False)
    for i in range(n):
        c.set_entity("note", f"n{i}", {"text": f"body {i}"})
    c.storage.close()
    return db


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_stage_attaches_read_only_and_leaves_no_literal_uri_file(tmp_path, monkeypatch):
    d = tmp_path / "dir with space #1"
    d.mkdir()
    src = _store(d / "src store.db")
    before = _sha(src)
    monkeypatch.chdir(tmp_path)
    want = B._stage(src, d / "staging.db")
    assert want.get("entities") == 5
    assert _sha(src) == before
    # A connection without URI support would have created a file literally
    # named "file:...": nothing like that may appear.
    assert not [p for p in tmp_path.rglob("*") if p.name.startswith("file:")]
    con = sqlite3.connect(str(d / "staging.db"))
    try:
        assert con.execute("SELECT count(*) FROM entities").fetchone()[0] == 5
    finally:
        con.close()


def test_attached_readonly_probe(tmp_path):
    src = _store(tmp_path / "a.db", 1)
    con = sqlite3.connect("file:" + str(tmp_path / "main.db"), uri=True, isolation_level=None)
    try:
        con.execute("ATTACH ? AS ro", (B._ro_uri(src),))
        con.execute("ATTACH ? AS rw", (str(tmp_path / "rw.db"),))
        assert B._attached_readonly(con, "ro") is True
        assert B._attached_readonly(con, "rw") is False
        assert con.execute("SELECT count(*) FROM rw.sqlite_master").fetchone()[0] == 0
        assert not con.in_transaction
    finally:
        con.close()
