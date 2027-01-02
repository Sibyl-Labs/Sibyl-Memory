"""Ranked order: when a query word matches more rows than the recall depth, the
result is ordered by bm25 over every match, not by coverage of cut-off lists."""
import json

import pytest

import sibyl_memory_client.multi_record as M
from sibyl_memory_client import MemoryClient
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.verdicts import VerdictCode

KEY = "0x" + "4f3a9c1be07d52886a1f" * 3 + "beef"


def _client(path, rows):
    c = MemoryClient.local(str(path), tenant_id="t1", entitlement_gate=NullEntitlementGate(),
                           tier="pro", telemetry=False)
    with c._storage.connection() as cn:
        cn.execute("BEGIN")
        for i, (name, text) in enumerate(rows):
            cn.execute("INSERT INTO entities(id,tenant_id,category,name,status,body) "
                       "VALUES(?,?,?,?,'active',?)",
                       (f"e{i}", "t1", "note", name, json.dumps({"text": text})))
        cn.execute("COMMIT")
    return c


FILL = "general update about nothing special for the weekly notes and other small matters "


def _rows(extra=()):
    # `cluster` and `latency` are in every filler row, so both pass the depth.
    rows = [(f"fill-{i}", f"cluster latency {FILL * 2} item{i}") for i in range(400)]
    return rows + list(extra)


GOLD = ("gold", "cluster cluster latency latency rollback rollback plan " + FILL)


@pytest.fixture
def shallow(monkeypatch):
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    monkeypatch.setattr(M, "RECALL_FRACTION", 0.0)
    monkeypatch.setattr(M, "RECALL_DEPTH_MAX", 20)
    monkeypatch.setattr(M, "RANKED_LARGE_STORE_ROWS", 100)   # these tests stand for a large store


def names(r):
    return [h["key"] for h in r]


def test_best_row_leads_when_words_are_cut_off(tmp_path, shallow):
    c = _client(tmp_path / "m.db", _rows([GOLD]))
    r = multi_record_search(c, "cluster latency rollback plan", limit=5)
    assert names(r)[0] == "gold" and len(r) == 5
    assert r.verdict.code is VerdictCode.OK
    assert r[0]["match"] == "text" and "[rollback]" in r[0]["snippet"]


def test_store_within_depth_is_unchanged(tmp_path, monkeypatch):
    c = _client(tmp_path / "m.db", [(f"n{i}", f"cluster latency note{i}") for i in range(40)] + [GOLD])
    on = multi_record_search(c, "cluster latency rollback", limit=10)
    monkeypatch.setenv("SIBYL_MEMORY_RANKED_ORDER", "0")
    off = multi_record_search(c, "cluster latency rollback", limit=10)
    assert list(on) == list(off) and on.verdict.as_dict().keys() == off.verdict.as_dict().keys()


@pytest.mark.usefixtures("refuse_long_questions")
def test_unsupported_word_still_abstains(tmp_path, shallow):
    c = _client(tmp_path / "m.db", _rows([GOLD]))
    r = multi_record_search(c, "cluster latency zorbulate", limit=5)
    assert not r and r.verdict.code is VerdictCode.ABSTAINED_ON and r.verdict.tokens == ["zorbulate"]


def test_negated_query_still_abstains(tmp_path, shallow):
    c = _client(tmp_path / "m.db", _rows([GOLD, ("neg", "not approved " + FILL)]))
    r = multi_record_search(c, "cluster latency not rollback", limit=5)
    assert not r and r.verdict.code is VerdictCode.NEGATION_ABSTAIN


def test_other_tenant_never_ranks(tmp_path, shallow):
    c = _client(tmp_path / "m.db", _rows())
    with c._storage.connection() as cn:
        cn.execute("INSERT INTO entities(id,tenant_id,category,name,status,body) VALUES"
                   "('x','t2','note','other',\'active\',?)", (json.dumps({"text": GOLD[1]}),))
    r = multi_record_search(c, "cluster latency weekly", limit=50)
    assert r and "other" not in names(r)


def test_key_row_is_found_masked(tmp_path, shallow):
    c = _client(tmp_path / "m.db", _rows([("vault", GOLD[1] + " private key: " + KEY)]))
    r = multi_record_search(c, "cluster latency rollback plan", limit=5)
    assert names(r)[0] == "vault"
    assert KEY not in json.dumps(list(r), default=str)


def test_guessing_a_key_moves_nothing(tmp_path, shallow):
    """A right and a wrong guess of a masked word give the same rows and order."""
    secret, wrong = "4f3a9c1be07d52886a1f" * 3 + "beef", "7b2e6d0fa1c94835be60" * 3 + "cafe"
    vault = ("vault", f"cluster latency private key: {secret} " + FILL)
    # the guess is a real word elsewhere, past the depth, so it never abstains
    decoys = [(f"d{i}", f"{secret} cluster {FILL * 3}") for i in range(30)]
    decoys2 = [(f"d{i}", f"{wrong} cluster {FILL * 3}") for i in range(30)]
    a = _client(tmp_path / "a.db", _rows([vault] + decoys))
    b = _client(tmp_path / "b.db", _rows([vault] + decoys2))
    ra = multi_record_search(a, f"cluster latency {secret}", limit=50)
    rb = multi_record_search(b, f"cluster latency {wrong}", limit=50)
    assert secret not in json.dumps([h for h in ra if h["key"] == "vault"], default=str)
    assert names(ra) == names(rb) and "vault" in names(ra)


def test_word_only_the_shadow_knows_keeps_the_old_path(tmp_path, shallow, monkeypatch):
    c = _client(tmp_path / "m.db", _rows([("pl", "cluster Packshoty produktów " + FILL)]))
    called = []
    real = type(c)._ranked_ids
    monkeypatch.setattr(type(c), "_ranked_ids", lambda self, *a, **k: called.append(1) or real(self, *a, **k))
    multi_record_search(c, "cluster packshot", limit=5)
    assert not called


def test_draft_never_answers_a_final_question(tmp_path, shallow):
    c = _client(tmp_path / "m.db", _rows([
        ("draft", "cluster latency rollback rollback plan draft proposed"),
        ("done", "cluster latency rollback plan approved final " + FILL)]))
    r = multi_record_search(c, "approved cluster latency rollback plan", limit=5)
    assert names(r)[0] == "done" and "draft" not in names(r)
    assert r.verdict.gates.prep_filter >= 1


@pytest.fixture
def large(monkeypatch):
    # search() ranks past recall_depth(0) * 20 rows: 400 here, 4,000 released
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)


def test_search_without_a_full_match_ranks_on_every_word(tmp_path, large):
    c = _client(tmp_path / "m.db", _rows([GOLD, ("decoy", "notwithstanding " + FILL)]))
    r = c.search("notwithstanding cluster latency rollback plan", limit=5, tiers=("entity",))
    assert names(r)[0] == "gold" and "decoy" in names(r)


def test_search_puts_full_matches_first_then_fills(tmp_path, large):
    c = _client(tmp_path / "m.db", _rows([GOLD, ("near", "rollback rollback rollback cluster")]))
    r = c.search("cluster rollback plan", limit=5)
    # the fill ranks on the words within the depth; places still free go to the
    # part-word index, as before, behind those
    assert names(r)[:2] == ["gold", "near"]


def test_search_masks_what_it_fills_with(tmp_path, large):
    c = _client(tmp_path / "m.db", _rows([("vault", GOLD[1] + " private key: " + KEY)]))
    r = c.search("cluster latency rollback absentword", limit=5)
    assert names(r)[0] == "vault" and KEY not in json.dumps(list(r), default=str)


@pytest.mark.parametrize("extra", ["", "latency "])
def test_search_does_not_confirm_a_key_word(tmp_path, large, extra):
    secret, wrong = "4f3a9c1be07d52886a1f" * 3 + "beef", "7b2e6d0fa1c94835be60" * 3 + "cafe"
    c = _client(tmp_path / "m.db", _rows([("vault", f"cluster latency private key: {secret} " + FILL)]))
    right, bad = (c.search(f"cluster {extra}{w}", limit=20) for w in (secret, wrong))
    assert names(right) == names(bad)


def test_long_question_with_a_not_is_answered(tmp_path, shallow):
    c = _client(tmp_path / "m.db", _rows([GOLD, ("neg", "not approved " + FILL)]))
    r = multi_record_search(c, "why does the cluster latency rollback plan not special weekly notes", limit=5)
    assert names(r)[0] == "gold" and "not" in r.verdict.dropped_function


def test_words_close_together_rank_higher(tmp_path, shallow, monkeypatch):
    apart = f"rollback {FILL * 2} window cluster"
    close = f"{FILL * 2} rollback window cluster"
    c = _client(tmp_path / "m.db", _rows([("a-apart", apart), ("b-close", close)]))
    assert names(multi_record_search(c, "cluster rollback window", limit=2))[0] == "b-close"
    monkeypatch.setenv("SIBYL_MEMORY_RANKED_NEAR", "0")
    r = multi_record_search(c, "cluster rollback window", limit=2)
    assert abs(r[0]["rank"] - r[1]["rank"]) < 1e-9      # same words, same length


def test_size_check_reads_a_bounded_number_of_rows(tmp_path):
    c = _client(tmp_path / "m.db", _rows([GOLD]))
    st, t = c._storage, c.get_tenant()
    total = st.count_rows("entities", t)
    assert st.more_rows_than(("entities", "journal_events"), t, total - 1)
    assert not st.more_rows_than(("entities", "journal_events"), t, total)
    with pytest.raises(Exception):
        st.more_rows_than(("sqlite_master",), t, 1)


def test_search_never_counts_whole_tables(tmp_path, monkeypatch):
    c = _client(tmp_path / "m.db", _rows([GOLD]))
    seen = []
    real = type(c._storage).more_rows_than
    monkeypatch.setattr(type(c._storage), "count_rows", lambda *a: pytest.fail("COUNT(*) in search()"))
    monkeypatch.setattr(type(c._storage), "more_rows_than",
                        lambda self, *a: seen.append(a) or real(self, *a))
    c.search("cluster rollback window", limit=5)
    c.search("rollback", limit=5)
    assert len(seen) == 1       # several words: one bounded check; one word: none


# --- record types on one scale, and no padding on small stores (2026-12-31) ---

def _mixed(path, n=400):
    c = _client(path, [(f"note-{i}", f"Greta {FILL} item{i}") for i in range(n)])
    c.set_state("party-plan", {"text": "Greta owns the birthday planning for the office"})
    c.set_reference("travel-policy", "Greta approves every flight booking")
    return c


@pytest.mark.parametrize("query, key", [("Greta birthday planning", "party-plan"),
                                        ("Greta flight booking", "travel-policy")])
def test_only_document_of_its_type_still_leads(tmp_path, query, key):
    c = _mixed(tmp_path / "m.db")
    for limit in (1, 10, 50):
        assert names(multi_record_search(c, query, limit=limit)) == [key]


def test_only_document_of_its_type_leads_on_a_large_store(tmp_path):
    c = _mixed(tmp_path / "m.db", n=4100)
    assert names(multi_record_search(c, "Greta birthday planning", limit=10))[0] == "party-plan"
    assert names(c.search("Greta birthday planning unrelatedword", limit=10))[0] == "party-plan"


def test_entity_leads_in_a_store_that_is_mostly_journal(tmp_path):
    c = _client(tmp_path / "m.db", [("greta", "Greta birthday planning lead")])
    with c._storage.connection() as cn:
        cn.execute("BEGIN")
        for i in range(400):
            cn.execute("INSERT INTO journal_events(id,tenant_id,ts,evaluated) VALUES(?,?,?,?)",
                       (f"j{i}", "t1", "2026-12-01T00:00:00Z", json.dumps({"t": f"Greta call {i}"})))
        cn.execute("COMMIT")
    assert names(multi_record_search(c, "Greta birthday planning", limit=10))[0] == "greta"


@pytest.mark.usefixtures("refuse_long_questions")
def test_small_store_refuses_a_long_negated_question(tmp_path):
    c = _mixed(tmp_path / "m.db")
    r = multi_record_search(c, "why does Greta not include the birthday planning office owner team")
    assert names(r) == []


def test_lone_state_document_is_scored_on_its_visible_words(tmp_path):
    out = []
    for inner in ("4f3a9c1b", "77777777"):
        c = _mixed(tmp_path / f"{inner}.db")
        c.set_state("vault", {"text": f"Greta keeps private key: 0x{inner}{'0a1b2c3d' * 7} for the office"})
        c.set_entity("note", "guess", {"text": "office Greta 4f3a9c1b 4f3a9c1b"})
        out.append([[(h["key"], h["rank"]) for h in multi_record_search(c, q, limit=10)]
                    for q in ("Greta office 4f3a9c1b", "Greta office keeps")])
    assert out[0] == out[1] and out[0][1][0][0] == "vault"


def test_rank_of_a_part_word_hit_says_nothing_about_a_masked_row(tmp_path):
    out = []
    for inner in ("Vb3Kp", "Hd8Lw"):
        c = _client(tmp_path / f"{inner}.db", [(f"f{i}", FILL) for i in range(6)])
        c.set_entity("note", "k", {"t": "ghp_" + "Zq7" * 10 + inner + "9xYz"})
        c.set_entity("note", "own", {"t": "reading qqVb3Kp9xYzqq from my own note"})
        out.append([[(h["key"], h["rank"]) for h in s] for s in
                    (c.search("Vb3Kp9xYz"), multi_record_search(c, "Vb3Kp9xYz"),
                     multi_record_search(c, "reading Vb3Kp9xYz"))])
    assert out[0] == out[1] and out[0][0][0][0] == "own"
