"""F1 (cap cutover review, 2026-12-13): a sibling store 0.11.0 has not opened
yet is charged its stored content, recounted read-only, never its file size.

Before the fix a second Hermes profile or the SDK default store holding a
file-scale 0.10.0 store added its live pages to the content-scale total, and
the first write after the upgrade was refused although the content was far
under the 1.5 MB cap. The sibling is not migrated or written by the count.
"""
from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

from sibyl_memory_client import MemoryClient
from sibyl_memory_client import _capcheck
from sibyl_memory_client.storage import db_size_bytes
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.tiers import FREE, SOFT_CAPS
from sibyl_memory_client.usage import count_content_bytes

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "store_v6_0_10_0.db"
CAP = SOFT_CAPS[FREE]


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _sibling_010(path: Path) -> int:
    """A 0.10.0-shaped store (no usage counter) whose FILE is larger than the
    free cap while its content is small: a big index-only table stands in for
    0.10.0's trigram shadow copy and free pages. Returns its content bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURE, path)
    raw = sqlite3.connect(str(path))
    try:
        assert raw.execute("SELECT count(*) FROM sqlite_master WHERE name = "
                           "'sibyl_memory_usage'").fetchone()[0] == 0
        raw.execute("CREATE TABLE IF NOT EXISTS zz_bulk (v BLOB)")
        raw.executemany("INSERT INTO zz_bulk VALUES (?)", [(b"\x01" * 4000,) for _ in range(800)])
        raw.commit()
        content = count_content_bytes(raw)
    finally:
        raw.close()
    assert path.stat().st_size > 2 * CAP and content < CAP // 4
    return content


def test_unopened_sibling_counts_content_not_file(tmp_path, monkeypatch):
    home = Path.home()                                     # the conftest's isolated home
    sibling = home / ".hermes" / "sibyl" / "profiles" / "work" / "memory.db"
    content = _sibling_010(sibling)
    before = _sha(sibling)
    _capcheck._SIZE_CACHE.clear()

    assert db_size_bytes(sibling) == content
    primary = tmp_path / "primary" / "memory.db"
    c = MemoryClient.local(primary, entitlement_gate=NullEntitlementGate())
    c.set_entity("notes", "first-after-upgrade", {"text": "x" * 20_000})   # allowed
    total = _capcheck.aggregate_db_size(primary)
    assert content < total < content + 40_000
    assert _sha(sibling) == before                        # read only: no migration, no write
    assert not sibling.with_name("memory.db-wal").exists()
