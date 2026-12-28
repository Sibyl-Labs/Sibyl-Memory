"""Stored-content byte counter for the free-tier cap (W5, panel review 2026-12-07).

The free cap used to measure the database FILE (``page_count * page_size``).
SQLite never lowers ``page_count`` on delete, and the derived search indexes
(porter FTS, the trigram shadow, its map, free pages) were about 80 percent of
the file, so deleting freed nothing and the cap held far less content than it
named.

The cap now reads ``sibyl_memory_usage.content_bytes``: the bytes of user
content in the metered tables, kept exact by AFTER INSERT / UPDATE / DELETE
triggers that live in the database (so an older client writing to the store
keeps the counter exact too). Indexes and free pages are never counted.

``archived_entities`` IS metered (R9, 2026-12-08): an archived body stays on
disk, so archiving is not free storage. Deleting frees room; forgotten
(archived) memories count until ``sibyl memory purge`` permanently deletes them.

Row size for prefix ``p``: ``64 + sum(length(CAST(p.col AS BLOB)))`` over the
metered columns, i.e. UTF-8 bytes plus a fixed per-row overhead.

``skill_proposals`` counts only while a proposal is ``pending`` (fix round
2026-12-14): a rejected or superseded proposal can never be deleted by the
user, and an accepted one already counts as the reference document it became,
so charging them would hold room nothing can give back. The review that moves
a proposal out of ``pending`` lowers the counter (the AFTER UPDATE trigger).
USAGE_VERSION 2 makes a store counted under the version-1 rule drop and
recreate its triggers and recount once on open.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

USAGE_TABLE = "sibyl_memory_usage"
USAGE_VERSION = 2
ROW_OVERHEAD = 64

METERED: dict[str, tuple[str, ...]] = {
    "entities":            ("category", "name", "status", "body"),
    "state_documents":     ("document_key", "body"),
    "reference_documents": ("doc_key", "body", "metadata"),
    "journal_events":      ("evaluated", "acted", "forward", "extra"),
    "memory_links":        ("from_category", "from_key", "to_category", "to_key",
                            "relation_type", "metadata"),
    "skill_proposals":     ("proposed_slug", "proposed_title", "proposed_body", "evidence"),
    "archived_entities":   ("category", "name", "body", "archive_reason"),
}

# A table whose rows count only while this condition holds (``{p}`` = row prefix).
METERED_WHEN: dict[str, str] = {
    "skill_proposals": "{p}status = 'pending'",
}

USAGE_TRIGGER_NAMES: tuple[str, ...] = tuple(
    f"{table}_{kind}_usage" for table in METERED for kind in ("ai", "ad", "au"))


def size_expr(table: str, p: str = "") -> str:
    """SQL byte size of one row of ``table`` with row prefix ``p``."""
    parts = [str(ROW_OVERHEAD)] + [
        f"COALESCE(length(CAST({p}{col} AS BLOB)), 0)" for col in METERED[table]]
    expr = " + ".join(parts)
    when = METERED_WHEN.get(table)
    if when is not None:
        return f"(CASE WHEN {when.format(p=p)} THEN {expr} ELSE 0 END)"
    return expr


def create_table_sql() -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS {USAGE_TABLE} ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "content_bytes INTEGER NOT NULL DEFAULT 0, "
        "version INTEGER NOT NULL DEFAULT 0, "
        "counted_at TEXT)"
    )


def trigger_sqls() -> list[str]:
    out: list[str] = []
    upd = f"UPDATE {USAGE_TABLE} SET content_bytes = content_bytes"
    for table in METERED:
        out.append(
            f"CREATE TRIGGER IF NOT EXISTS {table}_ai_usage AFTER INSERT ON {table} BEGIN "
            f"{upd} + ({size_expr(table, 'new.')}) WHERE id = 1; END")
        out.append(
            f"CREATE TRIGGER IF NOT EXISTS {table}_ad_usage AFTER DELETE ON {table} BEGIN "
            f"{upd} - ({size_expr(table, 'old.')}) WHERE id = 1; END")
        out.append(
            f"CREATE TRIGGER IF NOT EXISTS {table}_au_usage AFTER UPDATE ON {table} BEGIN "
            f"{upd} + ({size_expr(table, 'new.')}) - ({size_expr(table, 'old.')}) "
            f"WHERE id = 1; END")
    return out


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def _trigger_count(conn: sqlite3.Connection) -> int:
    ph = ", ".join("?" for _ in USAGE_TRIGGER_NAMES)
    row = conn.execute(f"SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' "
                       f"AND name IN ({ph})", USAGE_TRIGGER_NAMES).fetchone()
    return int(row[0]) if row else 0


def usage_current(conn: sqlite3.Connection) -> bool:
    """Cheap, no lock: row 1 exists at ``USAGE_VERSION`` and all triggers exist."""
    try:
        if not _table_exists(conn, USAGE_TABLE):
            return False
        row = conn.execute(f"SELECT version FROM {USAGE_TABLE} WHERE id = 1").fetchone()
        if row is None or int(row[0]) != USAGE_VERSION:
            return False
        return _trigger_count(conn) == len(USAGE_TRIGGER_NAMES)
    except sqlite3.Error:
        return False


def count_content_bytes(conn: sqlite3.Connection) -> int:
    """A fresh recount: one aggregate per metered table."""
    total = 0
    for table in METERED:
        if not _table_exists(conn, table):
            continue
        row = conn.execute(f"SELECT COALESCE(SUM({size_expr(table)}), 0) FROM {table}").fetchone()
        total += int(row[0] or 0)
    return total


def recount(conn: sqlite3.Connection) -> int:
    """Set the counter to a fresh recount (caller holds the write lock).
    Returns the new value. Used by ``ensure_usage``, ``Storage.compact`` and
    ``Storage.rebuild_indexes``."""
    conn.execute(create_table_sql())
    conn.execute(f"INSERT OR IGNORE INTO {USAGE_TABLE} (id) VALUES (1)")
    n = count_content_bytes(conn)
    conn.execute(
        f"UPDATE {USAGE_TABLE} SET content_bytes = ?, version = ?, counted_at = ? WHERE id = 1",
        (n, USAGE_VERSION, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"))
    return n


def ensure_usage(conn: sqlite3.Connection) -> None:
    """Create the counter and its triggers and make the counter exact.

    Called with the write lock held. When the row is at ``USAGE_VERSION`` and
    every trigger exists this only creates nothing and returns; otherwise every
    usage trigger is dropped and recreated and the counter is recounted, all in
    the caller's transaction (crash-atomic)."""
    conn.execute(create_table_sql())
    conn.execute(f"INSERT OR IGNORE INTO {USAGE_TABLE} (id) VALUES (1)")
    row = conn.execute(f"SELECT version FROM {USAGE_TABLE} WHERE id = 1").fetchone()
    if row is not None and int(row[0]) == USAGE_VERSION \
            and _trigger_count(conn) == len(USAGE_TRIGGER_NAMES):
        return
    for name in USAGE_TRIGGER_NAMES:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    for stmt in trigger_sqls():
        conn.execute(stmt)
    recount(conn)


def read_usage(conn: sqlite3.Connection) -> int | None:
    """``content_bytes`` when the counter has been initialized, else None.
    Never negative."""
    try:
        if not _table_exists(conn, USAGE_TABLE):
            return None
        row = conn.execute(
            f"SELECT content_bytes, version FROM {USAGE_TABLE} WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[1] is None or int(row[1]) <= 0:
        return None
    return max(0, int(row[0] or 0))
