"""Erasure is delete, then compact (finish-up 2026-12-13; purge was dropped).

``Storage.compact`` rewrites every search index from the rows that exist
(``scrub_fts``) before its VACUUM and truncates the WAL after it, so a deleted
memory leaves no byte of its text in the database or WAL files. Forgetting
archives: the archived body stays on disk by design (it can be recovered).
"""
from __future__ import annotations

import random
from pathlib import Path

from sibyl_memory_client import MemoryClient, check_store
from sibyl_memory_client.testing import NullEntitlementGate

TAIL = "Qz7Lm9Xw2Kp4Vn8Rt6Yb3Hd5"
SECRET = "sk-proj-" + TAIL + "-zz"          # tokenizes into several index terms
ONEWORD = "zq9xk7erasetoken5521"            # one index term, equal to the literal


def _files(db: Path) -> bytes:
    out = b""
    for p in (db, db.with_name(db.name + "-wal")):
        if p.exists():
            out += p.read_bytes()
    return out


def _count(db: Path, text: str) -> int:
    raw = _files(db)
    return raw.count(text.encode()) + raw.lower().count(text.lower().encode())


def _client(db: Path) -> MemoryClient:
    return MemoryClient.local(db, entitlement_gate=NullEntitlementGate())


def _aged(c: MemoryClient) -> None:
    """History that keeps FTS5 tombstones: merged, mass-deleted, merged again
    (an 'optimize'-only pass leaves a deleted row's terms readable here)."""
    rnd = random.Random(5)
    words = [f"word{i:04d}" for i in range(3000)]
    for _ in range(30):
        c.write_event(evaluated={"u": " ".join(rnd.choice(words) for _ in range(400))})
    with c.storage.transaction() as conn:
        c.storage.optimize_fts(conn)
    with c.storage.transaction() as conn:
        conn.execute("DELETE FROM journal_events")
    with c.storage.transaction() as conn:
        c.storage.optimize_fts(conn)
    for i in range(6):
        c.set_entity("notes", f"n{i}", {"text": f"ordinary note {i}"})


def test_delete_then_compact_leaves_no_trace(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = _client(db)
    _aged(c)
    c.set_entity("ops", "deploy", {"text": f"prod key {SECRET} and {ONEWORD}"})
    c.set_reference("doc/runbook", f"export OPENAI={SECRET}\n{ONEWORD}\n")
    c.storage.close()
    assert _count(db, TAIL) > 0 and _count(db, ONEWORD) > 0
    c = _client(db)
    assert c.delete_entity("ops", "deploy") and c.delete_reference("doc/runbook")
    res = c.storage.compact()
    assert {"before_bytes", "after_bytes", "content_bytes"} <= set(res)   # shape kept
    assert res["wal_truncated"] is True
    assert res["indexes_scrubbed"] and all(res["indexes_scrubbed"].values())
    c.storage.close()
    for text in (SECRET, TAIL, ONEWORD):
        assert _count(db, text) == 0, text
    c = _client(db)
    ck = check_store(db, full=True)
    assert ck["ok"] and ck["index_ok"], ck
    assert c.search("ordinary note", limit=5)
    c.set_entity("notes", "later", {"text": "after the compact zebrafinch"})
    assert c.search("zebrafinch", limit=5)
    assert not c.search(ONEWORD, limit=5)


def test_a_forgotten_entry_is_archived_not_erased(tmp_path: Path) -> None:
    """Forgetting moves the body to the archive (recoverable): compact keeps
    it. Full erasure is delete, then compact, not forget."""
    db = tmp_path / "memory.db"
    c = _client(db)
    c.set_entity("ops", "old", {"text": f"old note {ONEWORD}"})
    c.archive_entity("ops", "old", reason="forget")
    c.storage.compact()
    c.storage.close()
    assert _count(db, ONEWORD) > 0
    c = _client(db)
    c.set_entity("ops", "kept", {"text": f"deleted instead {SECRET}"})
    c.delete_entity("ops", "kept")
    c.storage.compact()
    c.storage.close()
    assert _count(db, TAIL) == 0



def test_deleted_journal_rows_leave_no_index_term(tmp_path: Path) -> None:
    """The journal index is a standalone FTS5 table: a delete only adds a
    tombstone, and on a store with merge history the deleted row's terms stay
    in ``journal_events_fts_data`` through an 'optimize' and a VACUUM. Compact
    drops, recreates and backfills it (``scrub_fts``) before its VACUUM."""
    rnd = random.Random(5)
    words = [f"word{i:04d}" for i in range(3000)]
    db = tmp_path / "memory.db"
    c = _client(db)
    for _ in range(30):
        c.write_event(evaluated={"u": " ".join(rnd.choice(words) for _ in range(400))
                                 + " bigmarker77881"})
    with c.storage.transaction() as conn:
        c.storage.optimize_fts(conn)
    for i in range(8):
        c.write_event(evaluated={"user": f"turn {i}: my key is {SECRET} {ONEWORD}"})
    for i in range(6):
        c.write_event(evaluated={"u": f"ordinary turn {i} about deploys"})
    with c.storage.transaction() as conn:
        c.storage.optimize_fts(conn)
    with c.storage.transaction() as conn:      # history: a mass delete, then more writes
        conn.execute("DELETE FROM journal_events WHERE instr(evaluated, 'bigmarker77881') > 0")
    with c.storage.transaction() as conn:
        c.storage.optimize_fts(conn)
    for i in range(3):
        c.write_event(evaluated={"u": f"later ordinary turn {i}"})
    with c.storage.transaction() as conn:      # the rows holding the text go
        conn.execute("DELETE FROM journal_events WHERE instr(evaluated, ?) > 0", (ONEWORD,))
    res = c.storage.compact()
    assert res["wal_truncated"] and res["indexes_scrubbed"]["journal_events_fts"]
    c.storage.close()
    for text in (TAIL, ONEWORD):
        assert _count(db, text) == 0, text
    c = _client(db)
    assert c.search("deploys", limit=5)
    with c.storage.connection() as conn:
        je = conn.execute("SELECT count(*) FROM journal_events").fetchone()[0]
        jf = conn.execute("SELECT count(*) FROM journal_events_fts").fetchone()[0]
    assert je == jf
