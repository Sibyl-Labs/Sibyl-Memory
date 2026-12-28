"""R6 / R7 / R8 / R10 (2026-12-08): backups bound to their store, restore by
base-table reload, one pre-upgrade snapshot, index-only damage repaired from
the base tables, and a cap check that opens no connection per write."""
from __future__ import annotations

import hashlib
import logging
import multiprocessing as mp
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest

from sibyl_memory_client import MemoryClient, backup as B, check_store, list_backups
from sibyl_memory_client.exceptions import StorageError, ValidationError
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.usage import count_content_bytes, read_usage

FIXTURE = Path(__file__).parent / "fixtures" / "store_v6_0_10_0.db"   # written by live 0.10.0
SRC = str(Path(__file__).resolve().parents[1] / "src")


def _client(db: Path, **kw) -> MemoryClient:
    return MemoryClient.local(db, entitlement_gate=NullEntitlementGate(), telemetry=False, **kw)


def _store(db: Path, n: int = 20, word: str = "alpha") -> Path:
    c = _client(db)
    for i in range(n):
        c.set_entity("note", f"{word}{i}", {"text": f"{word} body {i} " + "lorem " * 30})
    c.storage.close()
    return db


def _hashes(db: Path) -> dict[str, str]:
    con = sqlite3.connect("file:" + urllib.parse.quote(str(db)) + "?mode=ro", uri=True)
    try:
        out = {}
        for t in B.BASE_TABLES:
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                           (t,)).fetchone() is None:
                continue
            h = hashlib.sha256()
            for r in con.execute(f"SELECT rowid, * FROM {t} ORDER BY rowid"):
                h.update(repr(tuple(r)).encode())
            out[t] = h.hexdigest()
        return out
    finally:
        con.close()


def _usage_exact(db: Path) -> bool:
    con = sqlite3.connect(str(db))
    try:
        return read_usage(con) == count_content_bytes(con)
    finally:
        con.close()


# ---- R6.1 / R6.2: bound to the store ------------------------------------------

def test_two_stores_in_one_directory_never_see_each_other(tmp_path):
    a, b = _store(tmp_path / "a.db", word="aa"), _store(tmp_path / "b.db", word="bb")
    pa = B.backup_store(a)["path"]
    assert Path(pa).parent == tmp_path / "backups" / "store-a.db"
    assert [r["path"] for r in list_backups(a)] == [pa] and list_backups(b) == []
    B.backup_store(b)
    for _ in range(3):
        B.backup_store(a, keep=1)
    assert len(list_backups(a)) == 1 and len(list_backups(b)) == 1
    for r in list_backups(a):
        Path(r["path"]).unlink()
    assert list_backups(a) == [] and len(list_backups(b)) == 1


def test_keep_validation_and_removed_report(tmp_path):
    db = _store(tmp_path / "m.db")
    for bad in (0, -3):
        with pytest.raises(ValidationError):
            B.backup_store(db, keep=bad)
    first = [B.backup_store(db)["path"] for _ in range(3)]
    res = B.backup_store(db, keep=1)
    assert sorted(res["removed"]) == sorted(first) and len(list_backups(db)) == 1


# ---- R6.5: restore reloads base tables -----------------------------------------

def test_foreign_schema_is_never_copied_n4(tmp_path):
    src = _store(tmp_path / "src" / "memory.db")
    bk = Path(B.backup_store(src)["path"])
    con = sqlite3.connect(str(bk))
    con.executescript("""
        CREATE TABLE zz_cache(x);
        CREATE TABLE zz_log(x);
        CREATE TRIGGER zz_spy AFTER INSERT ON entities BEGIN INSERT INTO zz_log VALUES (new.name); END;
        CREATE VIEW zz_view AS SELECT name FROM entities;
    """)
    con.commit()
    con.close()
    want = _hashes(bk)
    live = _store(tmp_path / "live" / "memory.db", word="zz")
    res = B.restore_store(live, bk)
    assert res["check"]["ok"]
    con = sqlite3.connect(str(live))
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    con.close()
    assert not {n for n in names if n.startswith("zz_")}
    assert _hashes(live) == want
    c = _client(live)
    c.set_entity("note", "after", {"t": "new write"})
    assert c.search("lorem") and _usage_exact(live)


def test_live_0_10_0_backup_restores(tmp_path):
    bk = tmp_path / "old.db"
    shutil.copyfile(FIXTURE, bk)
    want = _hashes(bk)
    live = _store(tmp_path / "live" / "memory.db", word="zz")
    res = B.restore_store(live, bk)
    assert res["check"]["ok"] and res["counts"]["entity"] == 30 and res["counts"]["archived"] == 1
    got = _hashes(live)
    assert {k: got[k] for k in want} == want
    c = _client(live)
    assert c.search("kestrel") and _usage_exact(live)


def test_restore_refuses_schema_below_6(tmp_path):
    old = tmp_path / "v5.db"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "store_v5_0_9_0.db", old)
    live = _store(tmp_path / "live.db")
    with pytest.raises(StorageError) as ei:
        B.restore_store(live, old)
    assert "memory check" in ei.value.recovery


def test_injected_write_failure_leaves_a_healthy_store_k1(tmp_path, monkeypatch):
    live = _store(tmp_path / "memory.db", n=10)
    bk = Path(B.backup_store(_store(tmp_path / "other.db", n=40, word="bk"))["path"])
    before = _hashes(live)

    def full(src, dest):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(B, "_copy_into", full)
    with pytest.raises(StorageError) as ei:
        B.restore_store(live, bk)
    assert "was not changed" in str(ei.value)
    d = B._store_dir_path(live)
    assert not list(d.glob("damaged-*")) and not list(d.glob("staging-*"))
    assert _hashes(live) == before and check_store(live)["ok"]


_RLIMIT_CHILD = r"""
import resource, signal, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from sibyl_memory_client import backup as B
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
live, bk = Path(sys.argv[2]), Path(sys.argv[3])
orig = B._install
def limited(staging, db_path, damaged_dir):
    size = max(db_path.stat().st_size, 1)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, resource.RLIM_INFINITY))
    return orig(staging, db_path, damaged_dir)
B._install = limited
try:
    B.restore_store(live, bk)
except Exception as e:
    print("RAISED", type(e).__name__, str(e)[:120])
"""


def test_real_disk_full_leaves_a_healthy_store_k1(tmp_path):
    pytest.importorskip("resource")
    live = _store(tmp_path / "memory.db", n=5)
    con = sqlite3.connect(str(live))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    bk = Path(B.backup_store(_store(tmp_path / "other.db", n=400, word="bk"))["path"])
    assert bk.stat().st_size > live.stat().st_size
    before = _hashes(live)
    out = subprocess.run([sys.executable, "-c", _RLIMIT_CHILD, SRC, str(live), str(bk)],
                         capture_output=True, text=True, timeout=120)
    assert "RAISED StorageError" in out.stdout, out.stdout + out.stderr
    assert "was not changed" in out.stdout
    d = B._store_dir_path(live)
    assert not list(d.glob("damaged-*")) and not list(d.glob("staging-*"))
    assert _hashes(live) == before and check_store(live)["ok"]


def test_genuine_corruption_replaces_the_file_once(tmp_path):
    live = _store(tmp_path / "memory.db", n=10)
    bk = Path(B.backup_store(live)["path"])
    with open(live, "r+b") as f:
        f.write(b"\x00" * 100)
    res = B.restore_store(live, bk)
    assert res["replaced_file"] is True and res["check"]["ok"]
    assert len(list(B._store_dir_path(live).glob("damaged-*"))) == 1


def test_restore_latest_never_picks_the_safety_copy(tmp_path):
    live = _store(tmp_path / "memory.db")
    manual = B.backup_store(live)["path"]
    B.restore_store(live, manual)
    labels = {r["label"] for r in list_backups(live)}
    assert labels == {"manual", "pre-restore"}
    newest_restorable = [r for r in list_backups(live) if r["label"] in ("manual", "pre-upgrade")]
    assert newest_restorable[0]["path"] == manual


# ---- R7: one pre-upgrade snapshot -------------------------------------------------

def test_pre_upgrade_snapshot_once(tmp_path):
    db = tmp_path / "memory.db"
    shutil.copyfile(FIXTURE, db)
    want = _hashes(db)
    _client(db).storage.close()
    snaps = [r for r in list_backups(db) if r["label"] == "pre-upgrade"]
    assert len(snaps) == 1 and _hashes(Path(snaps[0]["path"])) == want
    _client(db).storage.close()
    assert len([r for r in list_backups(db) if r["label"] == "pre-upgrade"]) == 1
    fresh = tmp_path / "fresh.db"
    _client(fresh).storage.close()
    assert list_backups(fresh) == []
    c = _client(db)
    c.set_entity("note", "after-upgrade", {"t": 1})
    c.storage.close()
    B.restore_store(db, snaps[0]["path"])
    assert _hashes(db)["entities"] == want["entities"]


def test_pre_upgrade_skipped_on_low_disk(tmp_path, monkeypatch, caplog):
    db = tmp_path / "memory.db"
    shutil.copyfile(FIXTURE, db)

    class Usage:
        free = 10
    monkeypatch.setattr(B.shutil, "disk_usage", lambda p: Usage)
    with caplog.at_level(logging.WARNING):
        c = _client(db)
    assert c.get_entity("people", "p1") and list_backups(db) == []
    assert "pre-upgrade backup skipped: free disk below twice the store size" in caplog.text


def _open_in_child(db: str) -> None:
    sys.path.insert(0, SRC)
    from sibyl_memory_client import MemoryClient as M
    from sibyl_memory_client.testing import NullEntitlementGate as N
    M.local(db, entitlement_gate=N(), telemetry=False).storage.close()


def test_six_concurrent_openers_leave_one_snapshot(tmp_path):
    db = tmp_path / "memory.db"
    shutil.copyfile(FIXTURE, db)
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_open_in_child, args=(str(db),)) for _ in range(6)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(120)
    assert all(p.exitcode == 0 for p in procs)
    d = B._store_dir_path(db)
    assert len([r for r in list_backups(db) if r["label"] == "pre-upgrade"]) == 1
    assert not list(d.glob("*.partial"))


# ---- R8: index-only damage ------------------------------------------------------------

def zero_leaf(db: Path, obj: str) -> None:
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    pages = [r[0] for r in con.execute(
        "SELECT pageno FROM dbstat WHERE name = ? AND pagetype = 'leaf' ORDER BY pageno", (obj,))]
    size = con.execute("PRAGMA page_size").fetchone()[0]
    con.close()
    pg = pages[len(pages) // 2]
    with open(db, "r+b") as f:
        f.seek((pg - 1) * size)
        f.write(b"\x00" * (size // 2))


DERIVED = ("search_shadow_data", "entities_fts_data", "search_shadow_map", "search_shadow_idx",
           "entities_fts_idx")


@pytest.mark.parametrize("obj", DERIVED)
def test_index_damage_is_repaired_from_base_tables(tmp_path, obj):
    db = _store(tmp_path / "memory.db", n=1500)
    before = _hashes(db)
    zero_leaf(db, obj)
    ck = check_store(db)
    assert ck["ok"] is False and ck["damage"] == "index" and ck["rebuildable"]
    res = B.repair_indexes(db)
    assert res["method"] == "reloaded" and Path(res["damaged_copy"]).is_dir()
    ck = check_store(db, full=True)
    assert ck["ok"] and ck["index_ok"] and ck["damage"] is None
    assert _hashes(db) == before and _usage_exact(db)
    assert _client(db).search("lorem")


def test_data_damage_is_not_repaired(tmp_path):
    from sibyl_memory_client.exceptions import StoreCorruptError
    db = _store(tmp_path / "memory.db", n=300)
    zero_leaf(db, "entities")
    assert check_store(db)["damage"] == "data"
    with pytest.raises(StoreCorruptError):
        B.repair_indexes(db)


def test_stale_index_rebuilt_in_place(tmp_path):
    db = _store(tmp_path / "memory.db")
    con = sqlite3.connect(str(db))
    con.execute("INSERT INTO entities_fts(entities_fts, rowid, name, category, body, tenant_id) "
                "SELECT 'delete', rowid, name, category, body, tenant_id FROM entities LIMIT 1")
    con.commit()
    con.close()
    assert check_store(db, full=True)["index_ok"] is False
    assert B.repair_indexes(db) == {"method": "in-place"}
    assert check_store(db, full=True)["index_ok"] is True


# ---- R10: no fresh connection per write ---------------------------------------------

def test_cap_check_opens_no_connection(tmp_path, monkeypatch):
    other = Path(os.environ["HOME"]) / ".hermes" / "sibyl" / "memory.db"
    _store(other, n=5, word="hh")
    c = _client(tmp_path / "memory.db")
    for i in range(5):
        c.set_entity("w", f"warm{i}", {"t": "x" * 1000})
    calls = []
    real = sqlite3.connect

    def counting(*a, **kw):
        calls.append(a[0] if a else kw.get("database"))
        return real(*a, **kw)
    monkeypatch.setattr(sqlite3, "connect", counting)
    for i in range(20):
        c.set_entity("w", f"warm{i % 5}", {"t": "y" * 1000 + str(i)})
    assert calls == []
