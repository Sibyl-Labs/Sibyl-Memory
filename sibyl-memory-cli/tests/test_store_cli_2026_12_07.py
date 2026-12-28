"""W7, R6, R8, R13 (2026-12-08): `sibyl memory check | backup | backups | restore |
compact`, the non-database warning on `sibyl memory`, doctor's integrity step
and last-backup line, index-only damage repaired by `check --rebuild-index`,
and every handoff keeping the user's --db. Every stop passes the handoff
convention lint."""
from __future__ import annotations

import argparse
import json
import shlex
import sqlite3
from pathlib import Path

import pytest

from sibyl_memory_client import MemoryClient, list_backups
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_cli import cli
from sibyl_memory_cli import doctor as D

from conftest import assert_convention


def _store(tmp_path: Path, n: int = 5) -> Path:
    db = tmp_path / "store" / "memory.db"
    c = MemoryClient.local(path=db, entitlement_gate=NullEntitlementGate())
    for i in range(n):
        c.set_entity("note", f"n{i}", {"text": f"storeclitoken{i} " + "words " * 50})
    c.storage.close()
    return db


def S(db: Path, rest: str) -> str:
    return f"sibyl --db {shlex.quote(str(db))} {rest}"


def _run(capsys, db: Path, *argv: str) -> tuple[int, str, str]:
    rc = cli.main(["--db", str(db), "memory", *argv])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def _corrupt(db: Path) -> None:
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    pages = [r[0] for r in con.execute(
        "SELECT pageno FROM dbstat WHERE name='entities' AND pagetype='leaf'")]
    size = con.execute("PRAGMA page_size").fetchone()[0]
    con.close()
    with open(db, "r+b") as f:
        for pg in pages:
            f.seek((pg - 1) * size + size // 2)
            f.write(b"\x00" * (size // 2))


def test_check_ok_and_json(tmp_path, capsys):
    db = _store(tmp_path)
    rc, out, err = _run(capsys, db, "check")
    assert rc == 0 and "Check: ok." in out and "last backup" in out
    h = assert_convention(out, err)
    assert h["next"] == "done" and S(db, "memory backup") in h["later"]
    rc, out, err = _run(capsys, db, "check", "--full", "--json")
    doc = json.loads(out)
    assert rc == 0 and doc["ok"] and doc["check"]["index_ok"] and doc["content_bytes"] > 0
    assert "next" in doc and "human_action" in doc


def test_check_rebuild_index(tmp_path, capsys):
    db = _store(tmp_path)
    rc, out, err = _run(capsys, db, "check", "--rebuild-index")
    assert rc == 0 and "rebuilt" in out
    assert_convention(out, err)


def test_check_damaged_hands_off_to_restore(tmp_path, capsys):
    db = _store(tmp_path, n=40)
    rc, out, err = _run(capsys, db, "backup")
    assert rc == 0
    _corrupt(db)
    rc, out, err = _run(capsys, db, "check")
    assert rc == 1 and "damaged" in out
    h = assert_convention(out, err)
    assert h["next"] == S(db, "memory restore --latest")


def test_check_damaged_without_backup_asks_human(tmp_path, capsys):
    db = _store(tmp_path, n=40)
    _corrupt(db)
    rc, out, err = _run(capsys, db, "check")
    h = assert_convention(out, err)
    assert rc == 1 and h["next"] == S(db, "memory check --full") and h["human"]


def test_backup_and_backups(tmp_path, capsys):
    db = _store(tmp_path)
    rc, out, err = _run(capsys, db, "backups")
    assert rc == 0 and "no backups yet" in out
    assert assert_convention(out, err)["next"] == S(db, "memory backup")
    rc, out, err = _run(capsys, db, "backup")
    assert rc == 0 and "Backup written." in out
    assert_convention(out, err)
    rc, out, err = _run(capsys, db, "backup", "--json")
    doc = json.loads(out)
    assert doc["removed"] == [] and Path(doc["path"]).exists()
    assert Path(doc["path"]).parent == db.parent / "backups" / "store-memory.db"
    rc, out, err = _run(capsys, db, "backups")
    assert rc == 0 and "manual" in out and len(list_backups(db)) == 2
    assert_convention(out, err)
    with pytest.raises(SystemExit) as ei:                     # --out is gone (R6)
        _run(capsys, db, "backup", "--out", str(tmp_path / "copy.db"))
    assert ei.value.code == 2
    for bad in ("0", "-3"):
        with pytest.raises(SystemExit) as ei:
            _run(capsys, db, "backup", "--keep", bad)
        assert ei.value.code == 2
    capsys.readouterr()
    assert len(list_backups(db)) == 2
    _run(capsys, db, "backup")
    rc, out, err = _run(capsys, db, "backup", "--keep", "1")
    assert rc == 0 and "Removed 3 older backup(s):" in out and len(list_backups(db)) == 1
    assert_convention(out, err)


def test_restore_refuses_without_yes_when_not_a_terminal(tmp_path, capsys):
    db = _store(tmp_path)
    _run(capsys, db, "backup")
    rc, out, err = _run(capsys, db, "restore", "--latest")
    h = assert_convention(out, err)
    assert rc == 1 and h["next"] == S(db, "memory restore --latest --yes") and h["human"]
    assert len(list_backups(db)) == 1          # nothing happened, no safety copy


def test_restore_latest_round_trip(tmp_path, capsys):
    db = _store(tmp_path, n=3)
    _run(capsys, db, "backup")
    c = MemoryClient.local(path=db, entitlement_gate=NullEntitlementGate())
    c.set_entity("note", "later", {"text": "written after the backup"})
    c.delete_entity("note", "n0")
    c.storage.close()
    rc, out, err = _run(capsys, db, "restore", "--latest", "--yes")
    assert rc == 0 and "Restored." in out
    assert_convention(out, err)
    c = MemoryClient.local(path=db, entitlement_gate=NullEntitlementGate())
    assert {e["name"] for e in c.list_entities()} == {"n0", "n1", "n2"}
    assert any(b["label"] == "pre-restore" for b in list_backups(db))
    manual = [b["path"] for b in list_backups(db) if b["label"] == "manual"]
    rc, out, err = _run(capsys, db, "restore", "--latest", "--yes", "--json")
    assert rc == 0 and json.loads(out)["restored_from"] == manual[0]   # never the safety copy


def test_restore_of_damaged_store_by_file(tmp_path, capsys):
    db = _store(tmp_path, n=40)
    rc, out, _ = _run(capsys, db, "backup", "--json")
    path = json.loads(out)["path"]
    _corrupt(db)
    rc, out, err = _run(capsys, db, "list")
    assert rc == 1 and "damaged" in out and "Traceback" not in out + err
    assert_convention(out, err)
    rc, out, err = _run(capsys, db, "restore", path, "--yes", "--json")
    doc = json.loads(out)
    assert rc == 0 and doc["check"]["ok"] and doc["counts"]["entity"] == 40
    rc, out, err = _run(capsys, db, "check")
    assert rc == 0


def test_restore_without_backup(tmp_path, capsys):
    db = _store(tmp_path)
    rc, out, err = _run(capsys, db, "restore", "--latest", "--yes")
    h = assert_convention(out, err)
    assert rc == 1 and h["human"]


def test_compact(tmp_path, capsys):
    db = _store(tmp_path, n=60)
    c = MemoryClient.local(path=db, entitlement_gate=NullEntitlementGate())
    for i in range(55):
        c.delete_entity("note", f"n{i}")
    c.storage.close()
    rc, out, err = _run(capsys, db, "compact")
    h = assert_convention(out, err)
    assert rc == 1 and h["next"] == S(db, "memory compact --yes") and h["human"]
    rc, out, err = _run(capsys, db, "compact", "--yes", "--json")
    doc = json.loads(out)
    assert rc == 0 and doc["after_bytes"] < doc["before_bytes"]
    rc, out, err = _run(capsys, db, "compact", "--yes")
    assert rc == 0 and "Compacted." in out
    assert_convention(out, err)
    rc, out, err = _run(capsys, db, "search", "storeclitoken57")
    assert rc == 0 and "n57" in out


def _store_bytes(db: Path) -> bytes:
    return b"".join(p.read_bytes() for p in (db, db.with_name(db.name + "-wal")) if p.exists())


def test_delete_then_compact_erases(tmp_path, capsys):
    """Finish-up 2026-12-13: erasure is delete, then `sibyl memory compact`.
    The deleted text is in no byte of the store or its WAL afterwards; the
    JSON document keeps every old key and adds the scrub and WAL results."""
    db = _store(tmp_path, n=3)
    c = MemoryClient.local(path=db, entitlement_gate=NullEntitlementGate())
    c.delete_entity("note", "n1")
    c.storage.close()
    rc, out, err = _run(capsys, db, "compact", "--yes", "--json")
    doc = json.loads(out)
    assert rc == 0 and doc["ok"] is True and doc["wal_truncated"] is True
    assert {"before_bytes", "after_bytes", "content_bytes"} <= set(doc)
    assert all(doc["indexes_scrubbed"].values())
    assert b"storeclitoken1" not in _store_bytes(db)
    assert b"storeclitoken2" in _store_bytes(db)


def test_compact_not_clean_hands_off_to_compact_again(tmp_path, capsys, monkeypatch):
    from sibyl_memory_client.storage import Storage
    db = _store(tmp_path, n=2)
    real = Storage.compact

    def held(self):
        res = real(self)
        return {**res, "wal_truncated": False}
    monkeypatch.setattr(Storage, "compact", held)
    rc, out, err = _run(capsys, db, "compact", "--yes")
    h = assert_convention(out, err)
    assert rc == 1 and "NOT truncated" in out and h["next"] == S(db, "memory compact --yes")
    rc, out, err = _run(capsys, db, "compact", "--yes", "--json")
    doc = json.loads(out)
    assert rc == 1 and doc["ok"] is False and doc["next"] == S(db, "memory compact --yes")


def test_compact_help_says_how_to_erase(capsys):
    with pytest.raises(SystemExit):
        cli.main(["memory", "--help"])
    out = capsys.readouterr().out
    assert "delete it, then compact" in " ".join(out.split())


def test_store_commands_on_missing_store(tmp_path, capsys):
    for cmd in ("check", "backup", "compact"):
        rc, out, err = _run(capsys, tmp_path / "absent.db", cmd)
        assert rc == 1
        assert_convention(out, err)


def test_non_database_file_warns_without_traceback(tmp_path, capsys):
    bogus = tmp_path / "notdb.txt"
    bogus.write_text("this is not a database\n" * 50)
    rc, out, err = _run(capsys, bogus, "list")
    assert rc == 1 and "not a readable memory database" in out
    assert "Traceback" not in out + err
    assert assert_convention(out, err)["next"] == S(bogus, "memory check")
    rc, out, err = _run(capsys, bogus, "check")
    assert rc == 1 and "damaged" in out
    assert_convention(out, err)


# ---- doctor --------------------------------------------------------------------

def _doctor_ns(db: Path, tmp_path: Path, **kw) -> argparse.Namespace:
    return argparse.Namespace(db=str(db), credentials=str(tmp_path / "c.json"),
                              json=kw.get("json", False), fix=kw.get("fix", False),
                              harness=None, no_harness=True)


def test_doctor_integrity_step_and_backup_line(tmp_path, capsys, monkeypatch):
    db = _store(tmp_path)
    monkeypatch.setattr(D, "_server_cmd", lambda: None)
    D.run_doctor(_doctor_ns(db, tmp_path))
    out = capsys.readouterr().out
    assert "PASS  memory store integrity" in out
    assert "last backup: never" in out
    h = assert_convention(out)
    assert "sibyl memory backup" in h["later"]
    _run(capsys, db, "backup")
    D.run_doctor(_doctor_ns(db, tmp_path))
    out = capsys.readouterr().out
    assert "last backup: 20" in out and "UTC" in out


def test_doctor_damaged_store_hands_off_to_restore(tmp_path, capsys, monkeypatch):
    db = _store(tmp_path, n=40)
    _run(capsys, db, "backup")
    _corrupt(db)
    called = []
    monkeypatch.setattr(D, "_server_cmd", lambda: ["/should/not/run"])
    monkeypatch.setattr(D, "McpStdioClient", lambda *a, **k: called.append(1))
    rc = D.run_doctor(_doctor_ns(db, tmp_path))
    out = capsys.readouterr().out
    assert rc == 1 and "FAIL  memory store integrity" in out and not called
    h = assert_convention(out)
    assert h["next"] == S(db, "memory restore --latest")
    rc = D.run_doctor(_doctor_ns(db, tmp_path, json=True))
    doc = json.loads(capsys.readouterr().out)
    assert rc == 1 and doc["next"] == S(db, "memory restore --latest")


def test_doctor_fix_rebuilds_a_broken_index(tmp_path, capsys, monkeypatch):
    db = _store(tmp_path)
    con = sqlite3.connect(str(db))
    # Make the entity index disagree with its content: delete its postings only.
    con.execute("INSERT INTO entities_fts(entities_fts, rowid, name, category, body, tenant_id) "
                "SELECT 'delete', rowid, name, category, body, tenant_id FROM entities LIMIT 1")
    con.commit()
    con.close()
    from sibyl_memory_client import check_store
    assert check_store(db, full=True)["index_ok"] is False
    monkeypatch.setattr(D, "_server_cmd", lambda: None)
    D.run_doctor(_doctor_ns(db, tmp_path, fix=True))
    out = capsys.readouterr().out
    assert "PASS  rebuild search indexes" in out
    assert check_store(db, full=True)["index_ok"] is True


# ---- R6: backups bound to their store ------------------------------------------------

def test_restore_latest_never_takes_another_stores_backup(tmp_path, capsys):
    a = _store(tmp_path)
    b = a.parent / "b.db"
    MemoryClient.local(path=b, entitlement_gate=NullEntitlementGate()).storage.close()
    assert _run(capsys, a, "backup")[0] == 0
    rc, out, err = _run(capsys, b, "restore", "--latest", "--yes")
    assert rc == 1 and "no backup" in out
    assert_convention(out, err)
    rc, out, err = _run(capsys, b, "backups")
    assert "no backups yet" in out


# ---- R8: index-only damage --------------------------------------------------------------

def _zero_leaf(db: Path, obj: str) -> None:
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    pages = [r[0] for r in con.execute(
        "SELECT pageno FROM dbstat WHERE name = ? AND pagetype = 'leaf' ORDER BY pageno", (obj,))]
    size = con.execute("PRAGMA page_size").fetchone()[0]
    con.close()
    with open(db, "r+b") as f:
        f.seek((pages[len(pages) // 2] - 1) * size)
        f.write(b"\x00" * (size // 2))


def _base_dump(db: Path) -> list:
    con = sqlite3.connect(str(db))
    try:
        return [list(r) for r in con.execute("SELECT rowid, * FROM entities ORDER BY rowid")]
    finally:
        con.close()


@pytest.mark.parametrize("obj", ["search_shadow_data", "entities_fts_data", "search_shadow_map",
                                 "search_shadow_idx", "entities_fts_idx"])
def test_index_damage_check_then_rebuild(tmp_path, capsys, obj):
    db = _store(tmp_path, n=1500)
    before = _base_dump(db)
    _zero_leaf(db, obj)
    rc, out, err = _run(capsys, db, "check")
    h = assert_convention(out, err)
    assert rc == 1 and "a search index is damaged. Your stored memories are intact." in out
    assert h["next"] == S(db, "memory check --rebuild-index") and "restore" not in out
    rc, out, err = _run(capsys, db, "list", "--limit", "5")
    assert rc == 1 and "note/n" in out
    assert assert_convention(out, err)["next"] == S(db, "memory check")
    rc, out, err = _run(capsys, db, "check", "--rebuild-index")
    assert rc == 0 and "rebuilt" in out
    assert_convention(out, err)
    rc, out, err = _run(capsys, db, "check", "--full", "--json")
    doc = json.loads(out)
    assert rc == 0 and doc["ok"] and doc["check"]["index_ok"]
    assert _base_dump(db) == before
    assert list((db.parent / "backups" / "store-memory.db").glob("damaged-*"))
    rc, out, err = _run(capsys, db, "search", "storeclitoken7")
    assert rc == 0 and "n7" in out


def test_data_damage_routes_to_restore(tmp_path, capsys):
    db = _store(tmp_path, n=300)
    _zero_leaf(db, "entities")
    rc, out, err = _run(capsys, db, "check")
    assert rc == 1 and "database file is damaged" in out
    assert assert_convention(out, err)["next"] == S(db, "memory check --full")


def test_doctor_fix_repairs_index_damage(tmp_path, capsys, monkeypatch):
    db = _store(tmp_path, n=1500)
    _zero_leaf(db, "search_shadow_data")
    monkeypatch.setattr(D, "_server_cmd", lambda: None)
    D.run_doctor(_doctor_ns(db, tmp_path))
    out = capsys.readouterr().out
    assert "search index damaged, memories intact" in out
    assert assert_convention(out)["next"] == S(db, "memory check --rebuild-index")
    D.run_doctor(_doctor_ns(db, tmp_path, fix=True))
    out = capsys.readouterr().out
    assert "PASS  rebuild search indexes" in out
    from sibyl_memory_client import check_store
    assert check_store(db, full=True)["ok"]


# ---- R13: handoffs keep --db ------------------------------------------------------------

def test_db_with_a_space_is_quoted(tmp_path, capsys):
    bogus = tmp_path / "my stores" / "x.db"
    bogus.parent.mkdir()
    bogus.write_text("not a database\n" * 50)
    rc, out, err = _run(capsys, bogus, "list")
    h = assert_convention(out, err)
    assert rc == 1 and h["next"] == f"sibyl --db '{bogus}' memory check"


def test_default_store_has_no_db_flag(capsys):
    db = cli.DEFAULT_DB_PATH
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_text("not a database\n" * 50)
    try:
        rc = cli.main(["memory", "list"])
        out = capsys.readouterr().out
        assert rc == 1 and assert_convention(out)["next"] == "sibyl memory check"
    finally:
        db.unlink()
