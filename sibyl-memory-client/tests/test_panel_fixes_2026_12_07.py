"""Panel review 2026-12-07, Group A (storage core): W11, W6, W8+W9, W5, W7, W2.

Each section is the regression set the spec lists for that item. Every test runs
under the conftest's isolated, entitled HOME and never reaches the network.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client.exceptions import ShadowHealedError, StorageError
from sibyl_memory_client.storage import Storage


def _mode(p: Path) -> str:
    return oct(stat.S_IMODE(os.stat(p).st_mode))[-3:]


# ======================================================================
# W11: opening a store must not chmod a directory the plugin does not own
# ======================================================================

def test_w11_existing_custom_parent_left_alone(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    os.chmod(app, 0o755)
    Storage(app / "store.db").close()
    assert _mode(app) == "755"
    c = MemoryClient.local(app / "store2.db")
    c.storage.close()
    assert _mode(app) == "755"
    assert _mode(app / "store.db") == "600"
    assert _mode(app / "store2.db") == "600"


def test_w11_readonly_parent_with_existing_db_left_alone(tmp_path: Path) -> None:
    app = tmp_path / "ro"
    app.mkdir()
    # Keep a first opener alive so the WAL and SHM sidecars exist: a read-only
    # directory cannot have them created, which is the user's choice to make.
    first = Storage(app / "store.db")
    with first.transaction() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _w11(x)")
    os.chmod(app, 0o555)
    try:
        s = Storage(app / "store.db")
        s.close()
        assert _mode(app) == "555"
        assert _mode(app / "store.db") == "600"
    finally:
        first.close()
        os.chmod(app, 0o755)


def test_w11_missing_custom_parent_created_700(tmp_path: Path) -> None:
    d = tmp_path / "new" / "leaf"
    Storage(d / "store.db").close()
    assert _mode(d) == "700"
    assert _mode(d / "store.db") == "600"


def test_w11_plugin_home_is_tightened(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "h"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    d = home / ".sibyl-memory"
    d.mkdir()
    os.chmod(d, 0o755)
    Storage(d / "memory.db").close()
    assert _mode(d) == "700"
    assert _mode(d / "memory.db") == "600"


def test_w11_hermes_home_store_dir_is_tightened(tmp_path: Path, monkeypatch) -> None:
    hh = tmp_path / "hermes"
    monkeypatch.setenv("HERMES_HOME", str(hh))
    d = hh / "sibyl"
    d.mkdir(parents=True)
    os.chmod(d, 0o755)
    Storage(d / "memory.db").close()
    assert _mode(d) == "700"
    prof = d / "profiles" / "p1"
    prof.mkdir(parents=True)
    os.chmod(prof, 0o755)
    Storage(prof / "memory.db").close()
    assert _mode(prof) == "700"


def test_w11_explicit_override(tmp_path: Path, monkeypatch) -> None:
    custom = tmp_path / "custom"
    custom.mkdir()
    os.chmod(custom, 0o755)
    Storage(custom / "a.db", tighten_parent=True).close()
    assert _mode(custom) == "700"

    home = tmp_path / "h2"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    d = home / ".sibyl-memory"
    d.mkdir()
    os.chmod(d, 0o755)
    Storage(d / "memory.db", tighten_parent=False).close()
    assert _mode(d) == "755"
    assert _mode(d / "memory.db") == "600"


def test_w11_tier_cache_leaves_custom_dir_alone(tmp_path: Path) -> None:
    from sibyl_memory_client._capcheck import TierCache
    d = tmp_path / "cachedir"
    d.mkdir()
    os.chmod(d, 0o755)
    TierCache(d / "tier_cache.json")
    assert _mode(d) == "755"


# ======================================================================
# W6: a shadow this SQLite cannot construct heals, on open and on write
# ======================================================================

from sibyl_memory_client import shadow as _shadow  # noqa: E402


def _break_shadow_tokenizer(db_path: Path) -> None:
    """Make the stored tokenizer clause unconstructable (the Ledger simulation),
    then bump the schema cookie so already-open connections reload the schema."""
    raw = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        raw.execute("PRAGMA writable_schema=1")
        raw.execute("UPDATE sqlite_master SET sql = replace(sql, '''trigram', "
                    "'''trigram bogus_opt 9') WHERE name = 'search_shadow'")
        raw.execute("PRAGMA writable_schema=0")
        raw.execute("CREATE TABLE _bump(x)")
        raw.execute("DROP TABLE _bump")
    finally:
        raw.close()


def _counts(conn) -> tuple[int, int]:
    base = sum(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
               for t in ("entities", "state_documents", "reference_documents",
                         "journal_events"))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='search_shadow_map'").fetchone():
        sh = conn.execute("SELECT count(*) FROM search_shadow_map").fetchone()[0]
    else:
        sh = conn.execute("SELECT count(*) FROM search_shadow").fetchone()[0]
    return base, sh


def test_w6_is_healable_tokenizer_constructor() -> None:
    assert _shadow._is_healable(sqlite3.OperationalError("error in tokenizer constructor"))


def test_w6_break_helper_blocks_writes(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    s = Storage(db)
    s.close()
    _break_shadow_tokenizer(db)
    raw = sqlite3.connect(str(db))
    with pytest.raises(sqlite3.OperationalError, match="tokenizer constructor"):
        raw.execute("INSERT INTO state_documents(tenant_id, document_key, body) "
                    "VALUES ('t', 'k', '{}')")
    raw.close()


def test_w6_open_time_heal(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    c = MemoryClient.local(db)
    c.set_entity("note", "alpha", {"text": "Bełżyce warehouse"})
    c.storage.close()
    _break_shadow_tokenizer(db)
    s = Storage(db)
    with s.connection() as conn:
        assert _shadow.shadow_usable(conn)
    c2 = MemoryClient(s)
    c2.set_entity("note", "beta", {"text": "kompaktowanieprzestrzeni"})
    with s.connection() as conn:
        hits = _shadow.shadow_search(conn, c2.get_tenant(), "przestrzeni")
        base, sh = _counts(conn)
    assert any(h["key"] == "beta" for h in hits)
    assert base == sh


def test_w6_write_path_heal_same_client(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    c = MemoryClient.local(db)
    c.set_entity("note", "first", {"text": "one"})  # caches the connection
    _break_shadow_tokenizer(db)
    c.set_entity("note", "second", {"text": "zzqsubstringneedle"})
    with c.storage.connection() as conn:
        hits = _shadow.shadow_search(conn, c.get_tenant(), "substringneedle")
        base, sh = _counts(conn)
    assert [h["key"] for h in hits] == ["second"]
    assert base == sh


@pytest.mark.parametrize("op", ["write_event", "set_state", "set_reference"])
def test_w6_other_writes_heal(tmp_path: Path, op: str) -> None:
    db = tmp_path / "m.db"
    c = MemoryClient.local(db)
    c.set_entity("note", "first", {"text": "one"})
    _break_shadow_tokenizer(db)
    if op == "write_event":
        c.write_event(evaluated={"text": "healedjournalrow"})
    elif op == "set_state":
        c.set_state("healed", {"text": "healedstaterow"})
    else:
        c.set_reference("healed", "healedreferencerow")
    with c.storage.connection() as conn:
        assert _shadow.shadow_usable(conn)
        base, sh = _counts(conn)
    assert base == sh


def test_w6_usable_shadow_never_rebuilt_on_malformed(tmp_path: Path, monkeypatch) -> None:
    s = Storage(tmp_path / "m.db")

    def _boom(conn):  # pragma: no cover - the assertion is that it is never called
        raise AssertionError("heal must not run while the shadow is usable")

    monkeypatch.setattr(_shadow, "heal", _boom)
    with pytest.raises(StorageError) as ei:
        with s.transaction():
            raise sqlite3.DatabaseError("database disk image is malformed")
    assert not isinstance(ei.value, ShadowHealedError)


def test_w6_heal_rate_limited(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "m.db"
    s = Storage(db)
    calls = []

    def _fake_heal(conn):
        calls.append(1)
        return False

    monkeypatch.setattr(_shadow, "heal", _fake_heal)
    monkeypatch.setattr(_shadow, "shadow_usable", lambda conn: False)
    for _ in range(2):
        with pytest.raises(StorageError):
            with s.transaction():
                raise sqlite3.OperationalError("error in tokenizer constructor")
    assert calls == [1]


def test_w6_force_drop_then_recreate_same_connection(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    c = MemoryClient.local(db)
    c.set_entity("note", "x", {"text": "abcdefgh"})
    _break_shadow_tokenizer(db)
    with c.storage.connection() as conn:
        assert not _shadow.shadow_usable(conn)
        assert _shadow.heal(conn) is True
        assert _shadow.shadow_usable(conn)
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == _shadow.SHADOW_MARKER


# ======================================================================
# W8 + W9: indexed shadow maintenance, no stored text copy
# ======================================================================

import json  # noqa: E402
import random  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from sibyl_memory_client.client import DEFAULT_TENANT  # noqa: E402
from sibyl_memory_client.testing import NullEntitlementGate  # noqa: E402


class _NoCap:
    def check(self, *a, **k):
        pass

    def check_total_local(self, *a, **k):
        pass

    def decides_locally(self, *a, **k):
        return True


def _bulk_client(path: Path, n: int, tenant: str = "t1") -> MemoryClient:
    c = MemoryClient(Storage(path), tenant_id=tenant,
                     entitlement_gate=NullEntitlementGate(), cap_gate=_NoCap())
    with c.storage.transaction() as conn:
        conn.executemany(
            "INSERT INTO entities(id, tenant_id, category, name, body) VALUES (?,?,?,?,?)",
            [(f"id{i}", tenant, f"cat{i % 5}", f"ent-{i}",
              f'{{"text": "row {i} quick brown fox number {i * 7}"}}') for i in range(n)])
        conn.executemany(
            "INSERT INTO state_documents(tenant_id, document_key, body) VALUES (?,?,?)",
            [(tenant, f"state-{i}", f'{{"v": {i}}}') for i in range(max(1, n // 10))])
    return c


def _progress_steps(conn, fn) -> int:
    steps = [0]

    def cb():
        steps[0] += 1
        return 0
    conn.set_progress_handler(cb, 100)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 100)
    return steps[0]


def test_w8_map_lookup_uses_unique_index(tmp_path: Path) -> None:
    s = Storage(tmp_path / "m.db")
    with s.connection() as conn:
        plan = " ".join(str(r[-1]) for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM search_shadow_map "
            "WHERE tenant_id=? AND tier=? AND k1=? AND k2=?", ("t", "entity", "a", "b")))
    assert "sqlite_autoindex_search_shadow_map_1" in plan


@pytest.mark.parametrize("op", ["update", "delete", "state"])
def test_w8_trigger_cost_does_not_grow_with_store(tmp_path: Path, op: str) -> None:
    costs = []
    for n in (300, 3000):
        c = _bulk_client(tmp_path / f"m{n}.db", n)
        with c.storage.connection() as conn:
            if op == "update":
                stmt = ("UPDATE entities SET body = ? WHERE tenant_id='t1' AND category='cat3' "
                        "AND name='ent-123'", ('{"text": "changed body"}',))
            elif op == "delete":
                stmt = ("DELETE FROM entities WHERE tenant_id='t1' AND category='cat3' "
                        "AND name='ent-123'", ())
            else:
                stmt = ("UPDATE state_documents SET body = ? WHERE tenant_id='t1' "
                        "AND document_key='state-7'", ('{"v": "changed"}',))
            costs.append(_progress_steps(conn, lambda: conn.execute(*stmt)))
        c.storage.close()
    small, large = costs
    assert large <= small * 2 + 50, costs


def test_w8_client_writes_cost_does_not_grow(tmp_path: Path) -> None:
    costs = {}
    for n in (300, 3000):
        c = _bulk_client(tmp_path / f"c{n}.db", n)
        with c.storage.connection() as conn:
            costs[n] = (
                _progress_steps(conn, lambda: c.set_entity("cat3", "ent-123", {"text": "new"})),
                _progress_steps(conn, lambda: c.set_state("state-7", {"v": "new"})),
                _progress_steps(conn, lambda: c.delete_entity("cat3", "ent-123")),
            )
        c.storage.close()
    for small, large in zip(costs[300], costs[3000]):
        assert large <= small * 2 + 50, costs


def test_w9_no_stored_text_copy(tmp_path: Path) -> None:
    c = MemoryClient.local(tmp_path / "m.db")
    c.set_entity("n", "a", {"text": "hello"})
    with c.storage.connection() as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='search_shadow'").fetchone()[0]
    assert "search_shadow_content" not in names
    assert {"search_shadow_map", "search_shadow_src", "search_shadow"} <= names
    assert "content='search_shadow_src'" in sql.replace(" ", "")


def _map_matches_base(conn) -> None:
    base = sum(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
               for t in ("entities", "state_documents", "reference_documents", "journal_events"))
    assert conn.execute("SELECT count(*) FROM search_shadow_map").fetchone()[0] == base
    # every map row resolves to exactly one base row, and per-tier counts agree
    for tier, table in (("entity", "entities"), ("state", "state_documents"),
                        ("reference", "reference_documents"), ("journal", "journal_events")):
        n_map = conn.execute("SELECT count(*) FROM search_shadow_map WHERE tier=?",
                             (tier,)).fetchone()[0]
        n_base = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        assert n_map == n_base, tier
    conn.execute("INSERT INTO search_shadow(search_shadow, rank) VALUES('integrity-check', 1)")


def test_w9_map_tracks_base_through_mixed_workload(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    rng = random.Random(11)
    for i in range(40):
        c.set_entity(f"c{i % 3}", f"e{i}", {"t": f"alpha {i}"})
        if i % 4 == 0:
            c.set_state(f"s{i}", {"t": f"beta {i}"})
        if i % 5 == 0:
            c.set_reference(f"r{i}", f"gamma {i}")
        if i % 2 == 0:
            c.write_event(evaluated={"t": f"delta {i}"})
    for i in rng.sample(range(40), 10):
        c.set_entity(f"c{i % 3}", f"e{i}", {"t": f"alpha changed {i}" * (i % 3 + 1)})
    for i in rng.sample(range(40), 8):
        try:
            c.delete_entity(f"c{i % 3}", f"e{i}")
        except Exception:
            pass
    c.delete_reference("r10")
    c.archive_entity("c1", "e1")
    with c.storage.connection() as conn:
        _map_matches_base(conn)
    # tenant adoption renames every DEFAULT_TENANT row (journal included)
    from sibyl_memory_client import _adopt
    r = _adopt.adopt_default_tenant(c.storage, "acct-9", SimpleNamespace(ten="acct-9", sub="acct-9"))
    assert r.status == "moved"
    with c.storage.connection() as conn:
        _map_matches_base(conn)
        assert conn.execute("SELECT count(*) FROM search_shadow_map WHERE tenant_id=?",
                            (DEFAULT_TENANT,)).fetchone()[0] == 0
        assert _shadow.shadow_search(conn, "acct-9", "delta")
        assert not _shadow.shadow_search(conn, DEFAULT_TENANT, "delta")
    # a journal delete is followed by both indexes
    with c.storage.transaction() as conn:
        conn.execute("DELETE FROM journal_events")
    with c.storage.connection() as conn:
        _map_matches_base(conn)
        assert conn.execute("SELECT count(*) FROM journal_events_fts").fetchone()[0] == 0


_FUZZ_CHARS = (list(_shadow.FOLD_MAP) + list(_shadow._BOUNDARY_CHARS)
               + [chr(c) for c in _shadow._BOUNDARY_CHAR_CODES]
               + list("ÀÉÎÕÜÇŁŚŻĄĘ ΑΒΓ ДЖЯ İ ﬁ") + list("北京烤鸭東京タワー한국어")
               + ["😀", "🇵🇱", "́", "\\u00e9", '\\"', "\\n", "_", "a", "Z", "9", " "])


def test_w9_rendering_parity_view_vs_normalize_py(tmp_path: Path) -> None:
    rng = random.Random(1207)
    c = MemoryClient(Storage(tmp_path / "m.db"), tenant_id="t1",
                     entitlement_gate=NullEntitlementGate(), cap_gate=_NoCap())
    for i in range(120):
        word = "".join(rng.choice(_FUZZ_CHARS) for _ in range(rng.randint(1, 40)))
        c.set_entity(f"cat{i % 4}", f"n{i}", {"t": word, "k": [word, i], word[:6]: 1})
        c.set_state(f"s{i}", {"t": word})
        c.set_reference(f"r{i}", word)
        c.write_event(evaluated={"t": word}, acted=word, extra={"x": [word]})
    with c.storage.connection() as conn:
        rows = conn.execute("SELECT id, tier FROM search_shadow_map").fetchall()
        py = _shadow._txt_for_ids(conn, [(r[0], r[1]) for r in rows])
        bad = 0
        for rid, tier in rows:
            v = conn.execute("SELECT txt FROM search_shadow_src WHERE id = ?", (rid,)).fetchone()[0]
            bad += v != py[rid]
        assert len(rows) == 480 and bad == 0


# The base-commit (marker 6) shadow DDL, reproduced for the upgrade test: a
# standalone FTS5 table holding the rendered text, ten triggers, no map.
def _old_shadow_sqls() -> list[str]:
    def sel(tier, p, src):
        k1 = {"entity": f"{p}category"}.get(tier, "''")
        k2 = {"entity": f"{p}name", "state": f"{p}document_key",
              "reference": f"{p}doc_key", "journal": f"{p}id"}[tier]
        return _shadow.normalize_select(
            _shadow.raw_expr(tier, p), [(f"'{tier}'", "tier"), (k1, "k1"), (k2, "k2"),
                                        (f"{p}tenant_id", "tid")], src)
    ins = "INSERT INTO search_shadow(txt, tier, k1, k2, tenant_id) "
    out = ["CREATE VIRTUAL TABLE search_shadow USING fts5(txt, tier UNINDEXED, "
           "k1 UNINDEXED, k2 UNINDEXED, tenant_id UNINDEXED, "
           f"{_shadow.trigram_tokenizer_clause()})"]
    tables = {"entity": "entities", "state": "state_documents",
              "reference": "reference_documents", "journal": "journal_events"}
    keys = {"entity": "k1 = old.category AND k2 = old.name",
            "state": "k2 = old.document_key", "reference": "k2 = old.doc_key"}
    for tier, tb in tables.items():
        out.append(f"CREATE TRIGGER {tb}_ai_shadow AFTER INSERT ON {tb} BEGIN "
                   f"{ins}{sel(tier, 'new.', None)}; END")
        if tier == "journal":
            continue
        dele = (f"DELETE FROM search_shadow WHERE tier = '{tier}' AND {keys[tier]} "
                f"AND tenant_id = old.tenant_id")
        out.append(f"CREATE TRIGGER {tb}_ad_shadow AFTER DELETE ON {tb} BEGIN {dele}; END")
        out.append(f"CREATE TRIGGER {tb}_au_shadow AFTER UPDATE ON {tb} BEGIN {dele}; "
                   f"{ins}{sel(tier, 'new.', None)}; END")
    for tier, tb in tables.items():
        out.append(ins + sel(tier, "", tb))
    return out


def _make_marker6_store(db: Path) -> MemoryClient:
    c = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    c.set_entity("city", "Bełżyce", {"text": "magazyn główny"})
    c.set_entity("food", "duck", {"text": "北京烤鸭 is roast duck"})
    c.set_state("cfg", {"note": "Straßenbahnhaltestelle"})
    c.set_reference("doc/a", "kompaktowanieprzestrzeni dyskowej")
    c.write_event(evaluated={"t": "zażółć gęślą jaźń"})
    c.storage.close()
    raw = sqlite3.connect(str(db), isolation_level=None)
    raw.execute("BEGIN IMMEDIATE")
    _shadow.force_drop_shadow(raw)
    for st in _old_shadow_sqls():
        raw.execute(st)
    raw.execute("PRAGMA user_version = 6")
    raw.execute("COMMIT")
    raw.close()
    return c


def test_w9_upgrade_from_marker6_store(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    _make_marker6_store(db)
    raw = sqlite3.connect(str(db))
    assert raw.execute("SELECT 1 FROM sqlite_master WHERE name='search_shadow_content'").fetchone()
    before = {t: [tuple(r) for r in raw.execute(f"SELECT * FROM {t} ORDER BY rowid")]
              for t in ("entities", "state_documents", "reference_documents", "journal_events")}
    raw.close()
    c = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    with c.storage.connection() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 7
        assert _shadow.shadow_format_current(conn)
        _map_matches_base(conn)
        for t, rows in before.items():
            assert [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] == rows
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='search_shadow_content'").fetchone()
    assert any(h["key"] == "doc/a" for h in c.search("przestrzeni", limit=5))   # substring
    assert any(h["key"] == "Bełżyce" for h in c.search("Belzyce", limit=5))     # diacritic fold


def test_w9_old_reader_query_still_works(tmp_path: Path) -> None:
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1")
    c.set_entity("n", "a", {"text": "kompaktowanieprzestrzeni"})
    c.set_reference("r", "przestrzeniami dyskowymi")
    c.write_event(evaluated={"t": "zupełnie inna przestrzeni"})
    MemoryClient.local(tmp_path / "m.db", tenant_id="t2").set_entity(
        "n", "x", {"text": "przestrzeni other tenant"})
    with c.storage.connection() as conn:
        old = conn.execute(
            "SELECT txt, tier, k1, k2, rank FROM search_shadow WHERE search_shadow MATCH ? "
            "AND tenant_id = ? ORDER BY rank LIMIT ?", ('"przestrzeni"', "t1", 80)).fetchall()
        new = _shadow._match_rows(conn, '"przestrzeni"', "t1", "", [], 80)
    assert [r[1:4] for r in old] == [r[1:4] for r in new]
    assert [r[0] for r in old] == [r[0] for r in new]
    assert len(old) == 3


# ======================================================================
# W5: the free cap measures stored content; deleting frees room
# ======================================================================

from sibyl_memory_client import usage as _usage  # noqa: E402
from sibyl_memory_client.exceptions import CapExceededError  # noqa: E402
from sibyl_memory_client.storage import db_size_bytes  # noqa: E402
from sibyl_memory_client.tiers import FREE, SOFT_CAPS  # noqa: E402

_CAP = SOFT_CAPS[FREE]


def _recount(conn) -> int:
    return _usage.count_content_bytes(conn)


def _counter(c: MemoryClient) -> int:
    with c.storage.connection() as conn:
        return _usage.read_usage(conn)


def test_w5_fill_to_cap_delete_then_write_again(tmp_path: Path) -> None:
    """Tracer / Ledger reproduction with the real free gate (no account, no
    network): at the cap, deleting frees room and the next writes succeed."""
    c = MemoryClient.local(tmp_path / "memory.db")
    chunk = "x" * (200 * 1024)
    n = 0
    with pytest.raises(CapExceededError):
        for n in range(100):
            c.set_reference(f"doc/{n}", chunk + str(n))
    assert db_size_bytes(c.storage.db_path) > _CAP - 2 * len(chunk)
    for i in range(n):
        c.delete_reference(f"doc/{i}")
    assert _counter(c) < 10_000
    c.set_entity("note", "small", {"text": "y" * 3000})
    c.set_reference("doc/again", chunk)


def test_r9_archive_allowed_at_cap_but_frees_nothing(tmp_path: Path) -> None:
    """R9 (2026-12-08): archived bodies are metered. Archiving works at the cap
    but frees no room; deleting frees room at once."""
    from sibyl_memory_client import usage as U
    c = MemoryClient.local(tmp_path / "memory.db")
    body = {"text": "z" * (100 * 1024)}
    names = []
    with pytest.raises(CapExceededError):
        for i in range(200):
            c.set_entity("bulk", f"e{i}", body)
            names.append(f"e{i}")
    for name in names[: len(names) // 2]:
        c.archive_entity("bulk", name, reason="free room")
    with pytest.raises(CapExceededError):
        c.set_entity("bulk", "after-archive", body)
    with c.storage.connection() as conn:
        assert U.read_usage(conn) == U.count_content_bytes(conn)
    c.delete_entity("bulk", names[-1])
    with c.storage.connection() as conn:
        assert U.read_usage(conn) == U.count_content_bytes(conn)
    c.set_entity("bulk", "after-delete", body)


def test_r9_reason_and_ts_validation(tmp_path: Path) -> None:
    from sibyl_memory_client.exceptions import ValidationError
    c = MemoryClient.local(tmp_path / "memory.db", entitlement_gate=NullEntitlementGate())
    c.set_entity("n", "a", {"t": 1})
    # Fix round 2026-12-14: a long reason is cut to 200 characters, never refused.
    c.archive_entity("n", "a", reason="r" * 501)
    with c.storage.connection() as conn:
        assert conn.execute("SELECT archive_reason FROM archived_entities").fetchone()[0] == "r" * 200
    for bad in ("x" * 41, "yesterday", "2026-12-08T10:00:00Z" + " " * 20, 20261208):
        with pytest.raises(ValidationError, match="ISO-8601"):
            c.write_event(evaluated={"x": 1}, ts=bad)
    for good in ("2026-12-08T10:00:00.123Z", "2026-12-08 10:00", "2026-12-08T10:00:00+00:00"):
        c.write_event(evaluated={"x": 1}, ts=good)


def test_r9_archived_counted_on_upgrade_without_version_bump(tmp_path: Path) -> None:
    """A store counted by an earlier build (no archived-row triggers) is
    recounted once on open: the trigger-count check fires (at the current
    USAGE_VERSION, so no version bump is needed for it)."""
    from sibyl_memory_client import usage as U
    db = tmp_path / "memory.db"
    c = MemoryClient.local(db, entitlement_gate=NullEntitlementGate())
    c.set_entity("n", "a", {"t": "y" * 5000})
    c.archive_entity("n", "a")
    c.storage.close()
    con = sqlite3.connect(str(db))
    for k in ("ai", "ad", "au"):
        con.execute(f"DROP TRIGGER archived_entities_{k}_usage")
    con.execute("UPDATE sibyl_memory_usage SET content_bytes = 0")
    con.commit()
    con.close()
    c = MemoryClient.local(db, entitlement_gate=NullEntitlementGate())
    with c.storage.connection() as conn:
        assert U.USAGE_VERSION == 2
        assert U.read_usage(conn) == U.count_content_bytes(conn) > 5000


def test_r9_free_cap_clamped_client_side(tmp_path: Path) -> None:
    from sibyl_memory_client._capcheck import CapGate, TierCache, TierCacheEntry
    import time as _t
    cap = 1_572_864
    size = int(1.6 * 1024 * 1024)

    def server(url, payload, timeout=4.0):
        return {"ok": True, "tier": "free", "cap_bytes": 5 * 1024 * 1024}
    gate = CapGate(account_id="a", session_token="s", db_size_fn=lambda: size,
                   local_tier_hint="free", cache=TierCache(tmp_path / "tc.json"), check_fn=server)
    with pytest.raises(CapExceededError) as ei:
        gate.check(10)
    assert ei.value.cap == cap
    cache = TierCache(tmp_path / "tc2.json")
    cache.store(TierCacheEntry(account_id="a", tier="free", checked_at=_t.time(),
                               cap_bytes=5 * 1024 * 1024, last_known_size=0))
    g2 = CapGate(account_id="a", session_token="s", db_size_fn=lambda: size,
                 local_tier_hint="free", cache=cache, check_fn=server)
    with pytest.raises(CapExceededError):
        g2.check(10)
    assert g2.current_cap() == cap

    def paid(url, payload, timeout=4.0):
        return {"ok": True, "tier": "pro", "cap_bytes": None}
    g3 = CapGate(account_id="a", session_token="s", db_size_fn=lambda: 50 * 1024 * 1024,
                 local_tier_hint="pro", cache=TierCache(tmp_path / "tc3.json"), check_fn=paid)
    g3.check(10)


def test_r9_no_hardcoded_cap_in_src() -> None:
    import re as _re
    root = Path(__file__).resolve().parents[2]
    for pkg in ("client", "cli", "mcp", "hermes", "langgraph"):
        for py in (root / f"sibyl-memory-{pkg}" / "src").rglob("*.py"):
            assert not _re.search(r"\b5 ?Mi?B\b", py.read_text()), py


def test_w5_counter_exact_after_mixed_workload(tmp_path: Path) -> None:
    from sibyl_memory_client import _adopt
    from sibyl_memory_client.client import entity_ref, state_ref
    rng = random.Random(5)
    c = MemoryClient.local(str(tmp_path / "memory.db"), entitlement_gate=NullEntitlementGate())
    for i in range(60):
        c.set_entity(f"c{i % 4}", f"e{i}", {"t": "ab" * rng.randint(1, 400)})
        if i % 3 == 0:
            c.set_state(f"s{i}", {"t": "é" * rng.randint(1, 300)})
        if i % 5 == 0:
            c.set_reference(f"r{i}", "ü" * rng.randint(1, 500), metadata={"m": i})
        if i % 2 == 0:
            c.write_event(evaluated={"t": "北" * rng.randint(1, 50)}, acted=[i])
    for i in rng.sample(range(60), 20):   # growing and shrinking updates
        c.set_entity(f"c{i % 4}", f"e{i}", {"t": "q" * rng.randint(0, 2000)})
    for i in rng.sample(range(60), 10):
        c.delete_entity(f"c{i % 4}", f"e{i}")
    for i in range(0, 60, 9):
        try:
            c.link(entity_ref(f"c{i % 4}", f"e{i}"), state_ref("s0"), "about",
                   metadata={"why": "x" * i})
        except Exception:
            pass
    try:
        with c.storage.transaction() as conn:
            conn.execute("UPDATE entities SET body = ? WHERE rowid IN "
                         "(SELECT rowid FROM entities LIMIT 5)", ('{"t": "rolled back"}',))
            raise RuntimeError("roll back")
    except RuntimeError:
        pass
    c.archive_entity("c1", "e1") if any(e["name"] == "e1" for e in c.list_entities()) else None
    _adopt.adopt_default_tenant(c.storage, "acct-5", SimpleNamespace(ten="acct-5", sub="acct-5"))
    with c.storage.connection() as conn:
        assert _usage.read_usage(conn) == _recount(conn)
        assert _usage.usage_current(conn)


def test_w5_indexes_do_not_count(tmp_path: Path) -> None:
    c = MemoryClient(Storage(tmp_path / "m.db"), tenant_id="t1",
                     entitlement_gate=NullEntitlementGate(), cap_gate=_NoCap())
    rng = random.Random(3)
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel",
             "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa"]
    content = 0
    i = 0
    while content < 1_000_000:
        text = " ".join(rng.choice(words) + str(rng.randint(0, 9999)) for _ in range(150))
        c.set_entity("doc", f"d{i}", {"text": text})
        i += 1
        with c.storage.connection() as conn:
            content = _usage.read_usage(conn)
    with c.storage.connection() as conn:
        logical = c.storage.logical_size_bytes(conn)
        file_bytes = c.storage.file_size_bytes(conn)
        raw = conn.execute("SELECT SUM(length(CAST(category AS BLOB)) + length(CAST(name AS BLOB))"
                           " + length(CAST(body AS BLOB))) FROM entities").fetchone()[0]
    assert abs(logical - raw) <= 0.10 * raw
    assert file_bytes > 2.5 * logical, (file_bytes, logical)


def _strip_usage(db: Path) -> None:
    """Make a store look like 0.10.0 left it: no counter, no usage triggers."""
    raw = sqlite3.connect(str(db), isolation_level=None)
    for name in _usage.USAGE_TRIGGER_NAMES:
        raw.execute(f"DROP TRIGGER IF EXISTS {name}")
    raw.execute(f"DROP TABLE IF EXISTS {_usage.USAGE_TABLE}")
    raw.close()


def test_w5_upgrade_counts_once_then_fast_path(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "memory.db"
    c = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    c.set_entity("n", "a", {"t": "hello" * 50})
    c.set_reference("r", "world" * 80)
    c.write_event(evaluated={"x": 1})
    c.storage.close()
    _strip_usage(db)
    assert db_size_bytes(db) > 0                         # v6-shaped store: live pages
    c2 = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    with c2.storage.connection() as conn:
        assert _usage.usage_current(conn)
        assert _usage.read_usage(conn) == _recount(conn) > 0
    c2.storage.close()
    stmts: list[str] = []
    real_connect = Storage._connect

    def traced(self):
        conn = real_connect(self)
        conn.set_trace_callback(stmts.append)
        return conn
    monkeypatch.setattr(Storage, "_connect", traced)
    Storage(db).close()
    assert not [s for s in stmts if s.strip().upper().startswith("BEGIN")], stmts


def test_w5_upgrade_of_090_fixture_counts_exactly(tmp_path: Path) -> None:
    fixture = Path(__file__).resolve().parent / "fixtures" / "store_v5_0_9_0.db"
    if not fixture.exists():
        pytest.skip("0.9.0 fixture store not present")
    import shutil
    db = tmp_path / "memory.db"
    shutil.copyfile(fixture, db)
    c = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    with c.storage.connection() as conn:
        assert _usage.read_usage(conn) == _recount(conn) > 0


def test_w5_db_size_bytes_on_v6_store_counts_content(tmp_path: Path) -> None:
    """F1 (2026-12-13): a store with no counter is charged its content, recounted
    read-only, never its pages; a SQLite file with none of the plugin's tables
    is charged its live pages."""
    db = tmp_path / "memory.db"
    c = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    c.set_entity("n", "a", {"t": "hello" * 50})
    with c.storage.connection() as conn:
        want = _recount(conn)
    c.storage.close()
    _strip_usage(db)
    assert db_size_bytes(db) == want > 0
    other = tmp_path / "other.db"
    raw = sqlite3.connect(str(other))
    raw.execute("CREATE TABLE t (v TEXT)")
    raw.execute("INSERT INTO t VALUES (?)", ("x" * 5000,))
    raw.commit()
    pages = raw.execute("PRAGMA page_count").fetchone()[0]
    free = raw.execute("PRAGMA freelist_count").fetchone()[0]
    size = raw.execute("PRAGMA page_size").fetchone()[0]
    raw.close()
    assert db_size_bytes(other) == (pages - free) * size
    bogus = tmp_path / "not-a-db.db"
    bogus.write_bytes(b"hello, not sqlite" * 10)
    assert db_size_bytes(bogus) == 170
    assert db_size_bytes(tmp_path / "missing.db") == 0


def test_w5_compact_shrinks_and_keeps_search(tmp_path: Path) -> None:
    c = MemoryClient(Storage(tmp_path / "m.db"), tenant_id="t1",
                     entitlement_gate=NullEntitlementGate(), cap_gate=_NoCap())
    for i in range(300):
        c.set_entity("doc", f"d{i}", {"text": f"zebra{i} " + "lorem ipsum dolor " * 200})
    c.set_reference("keep", "kompaktowanieprzestrzeni stays searchable")
    for i in range(280):
        c.delete_entity("doc", f"d{i}")
    out = c.storage.compact()
    assert out["after_bytes"] < out["before_bytes"] / 2, out
    with c.storage.connection() as conn:
        assert out["content_bytes"] == _usage.read_usage(conn) == _recount(conn)
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == _shadow.SHADOW_MARKER
        _map_matches_base(conn)
        assert conn.execute("SELECT count(*) FROM entities_fts WHERE entities_fts MATCH 'zebra290'"
                            ).fetchone()[0] == 1
    assert any(h["key"] == "d295" for h in c.search("zebra295", limit=5))
    assert any(h["key"] == "keep" for h in c.search("przestrzeni", limit=5))
    assert _mode(c.storage.db_path) == "600"


def test_w5_crash_after_compact_marker_is_healed_on_open(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    c = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    c.set_entity("n", "a", {"text": "crashsimulationtoken here"})
    c.write_event(evaluated={"t": "journalcrashtoken"})
    c.storage.close()
    raw = sqlite3.connect(str(db))
    raw.execute("PRAGMA user_version = 2")
    raw.commit()
    raw.close()
    c2 = MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())
    with c2.storage.connection() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == _shadow.SHADOW_MARKER
    assert any(h["key"] == "a" for h in c2.search("crashsimulationtoken", limit=5))
    assert c2.search("journalcrashtoken", limit=5)
    assert any(h["key"] == "a" for h in c2.search("simulationtok", limit=5))


# ======================================================================
# W7: integrity check, backup, restore, typed corruption error
# ======================================================================

import threading  # noqa: E402

from sibyl_memory_client import backup as _backup  # noqa: E402
from sibyl_memory_client import check_store, list_backups  # noqa: E402
from sibyl_memory_client.exceptions import StoreCorruptError  # noqa: E402
from sibyl_memory_client.storage import _is_corruption  # noqa: E402


def _client(db: Path) -> MemoryClient:
    return MemoryClient.local(str(db), entitlement_gate=NullEntitlementGate())


def test_w7_backup_of_busy_store(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = _client(db)
    for i in range(50):
        c.set_entity("seed", f"s{i}", {"t": "x" * 500})
    acked: list[int] = []
    stop = threading.Event()

    def writer():
        w = _client(db)
        i = 0
        while not stop.is_set():
            w.set_entity("busy", f"b{i}", {"t": "y" * 300})
            acked.append(i)
            i += 1
    t = threading.Thread(target=writer)
    t.start()
    while len(acked) < 20:
        pass
    at_start = len(acked)
    out = _backup.backup_store(c.storage)
    stop.set()
    t.join()
    con = sqlite3.connect(out["path"])
    n_busy = con.execute("SELECT count(*) FROM entities WHERE category='busy'").fetchone()[0]
    assert con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    con.close()
    assert n_busy >= at_start
    assert _mode(Path(out["path"])) == "600"
    assert _mode(Path(out["path"]).parent) == "700"


def test_w7_prune_keeps_newest_manual(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = _client(db)
    c.set_entity("n", "a", {"t": 1})
    paths = [_backup.backup_store(c.storage, keep=2)["path"] for _ in range(4)]
    left = [b["path"] for b in list_backups(db) if b["label"] == "manual"]
    assert sorted(left) == sorted(paths[-2:])


def test_w7_restore_round_trip(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = _client(db)
    c.set_entity("n", "A", {"t": "restoreroundtripalpha"})
    bk = _backup.backup_store(c.storage)["path"]
    c.set_entity("n", "B", {"t": "beta"})
    c.delete_entity("n", "A")
    second = _client(db)                       # another opener, connection cached
    assert {e["name"] for e in second.list_entities()} == {"B"}
    out = _backup.restore_store(c.storage, bk)
    assert out["replaced_file"] is False and out["check"]["ok"]
    assert Path(out["safety_backup"]).exists()
    assert {e["name"] for e in c.list_entities()} == {"A"}
    assert {e["name"] for e in second.list_entities()} == {"A"}
    assert any(h["key"] == "A" for h in c.search("restoreroundtripalpha", limit=3))
    assert any(h["key"] == "A" for h in c.search("roundtripalph", limit=3))
    with c.storage.connection() as conn:
        assert _usage.read_usage(conn) == _recount(conn)


def test_w7_restore_of_base_format_backup_migrates(tmp_path: Path) -> None:
    old = tmp_path / "old" / "memory.db"
    _make_marker6_store(old)
    _strip_usage(old)
    db = tmp_path / "live" / "memory.db"
    c = _client(db)
    out = _backup.restore_store(c.storage, old)
    assert out["check"]["ok"]
    with c.storage.connection() as conn:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == _shadow.SHADOW_MARKER
        assert _usage.usage_current(conn)
        _map_matches_base(conn)
    assert any(h["key"] == "doc/a" for h in c.search("przestrzeni", limit=5))


def test_w7_restore_refusals_leave_live_store_untouched(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = _client(db)
    c.set_entity("n", "keep", {"t": 1})
    notdb = tmp_path / "notdb.db"
    notdb.write_bytes(b"not a database at all" * 100)
    good = Path(_backup.backup_store(c.storage)["path"])
    link = tmp_path / "link.db"
    link.symlink_to(good)
    future = tmp_path / "future.db"
    import shutil
    shutil.copyfile(good, future)
    con = sqlite3.connect(str(future))
    con.execute("INSERT INTO sibyl_memory_schema_version (version, description) VALUES (99, 'x')")
    con.commit()
    con.close()
    other = tmp_path / "other.db"
    con = sqlite3.connect(str(other))
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    n_backups = len(list_backups(db))
    for bad in (notdb, link, future, other, tmp_path / "missing.db"):
        with pytest.raises(StorageError):
            _backup.restore_store(c.storage, bad)
    assert [e["name"] for e in c.list_entities()] == ["keep"]
    assert len(list_backups(db)) == n_backups


def _corrupt_entities_page(db: Path) -> None:
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    pages = [r[0] for r in con.execute(
        "SELECT pageno FROM dbstat WHERE name='entities' AND pagetype='leaf' ORDER BY pageno")]
    size = con.execute("PRAGMA page_size").fetchone()[0]
    con.close()
    with open(db, "r+b") as f:
        for pg in pages:
            f.seek((pg - 1) * size + size // 2)
            f.write(b"\x00" * (size // 2))


def test_w7_corruption_typed_error_latch_and_restore(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = _client(db)
    for i in range(40):
        c.set_entity("n", f"e{i}", {"t": "corruptionfill " * 40})
    bk = _backup.backup_store(c.storage)["path"]
    c.storage.close()
    _corrupt_entities_page(db)
    assert check_store(db)["ok"] is False
    c2 = MemoryClient(Storage(db), entitlement_gate=NullEntitlementGate())
    with pytest.raises(StoreCorruptError) as ei:
        c2.list_entities(limit=100)
    assert "sibyl memory check" in ei.value.recovery
    with c2.storage.connection() as conn:
        before = conn.execute("SELECT count(*) FROM journal_events").fetchone()[0]
    with pytest.raises(StoreCorruptError):
        c2.set_entity("n", "new", {"t": 1})
    with pytest.raises(StoreCorruptError):
        c2.write_event(evaluated={"t": 1})
    with c2.storage.connection() as conn:
        assert conn.execute("SELECT count(*) FROM journal_events").fetchone()[0] == before
    out = _backup.restore_store(c2.storage, bk)
    assert out["check"]["ok"]
    assert len(c2.list_entities(limit=100)) == 40
    c2.set_entity("n", "after", {"t": 1})
    assert check_store(db)["ok"]


def test_w7_malformed_json_does_not_set_latch(tmp_path: Path) -> None:
    s = Storage(tmp_path / "m.db")
    assert not _is_corruption(sqlite3.OperationalError("malformed JSON"))
    assert not _is_corruption(sqlite3.OperationalError("fts5: malformed MATCH expression"))
    assert _is_corruption(sqlite3.DatabaseError("database disk image is malformed"))
    with pytest.raises(StorageError):
        with s.connection() as conn:
            conn.execute("SELECT json_extract('{bad', '$.a')")
    assert s._corrupt is False
    with s.transaction() as conn:
        conn.execute("SELECT 1")


def test_w7_check_store_reports(tmp_path: Path) -> None:
    db = tmp_path / "memory.db"
    c = _client(db)
    c.set_entity("n", "a", {"t": 1})
    r = check_store(db, full=True)
    assert r["ok"] and r["index_ok"] and r["schema_version"] == 7
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"x" * 4096)
    assert check_store(junk) == {**check_store(junk), "ok": False}
    assert check_store(junk)["messages"] == ["file is not a readable SQLite database"]


# ======================================================================
# W2 (storage part): secure_delete. The purge primitive was dropped
# (2026-12-13); erasure is delete, then compact (test_compact_erasure_2026_12_13).
# ======================================================================


def test_w2_secure_delete_on_every_connection(tmp_path: Path) -> None:
    s = Storage(tmp_path / "m.db")
    with s.connection() as conn:
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    got = []

    def worker():
        with s.connection() as conn:
            got.append(conn.execute("PRAGMA secure_delete").fetchone()[0])
    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert got == [1]
