"""Search repair before 0.12.0 (2026-12-31): ranked order scores every record
type on one scale from visible figures, never leaves out a record for its
length, and ``search()`` reads the full matches before it counts anything."""
import json
import random

import pytest

import sibyl_memory_client.client as C
import sibyl_memory_client.multi_record as M
from sibyl_memory_client import MemoryClient
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.verdicts import VerdictCode

FILL = "general update about nothing special for the weekly notes and other small matters "
TOKEN = "xox" "b-123456789012-{}-bravotoken-9xYz"          # made up


def _client(path, rows=()):
    c = MemoryClient.local(str(path), tenant_id="t1", entitlement_gate=NullEntitlementGate(),
                           tier="pro", telemetry=False)
    _notes(c, rows)
    return c


def _notes(c, rows, tenant="t1", start=0):
    with c._storage.connection() as cn:
        cn.execute("BEGIN")
        for i, (name, text) in enumerate(rows, start):
            cn.execute("INSERT INTO entities(id,tenant_id,category,name,status,body) "
                       "VALUES(?,?,?,?,'active',?)",
                       (f"{tenant}-e{i}", tenant, "note", name, json.dumps({"text": text})))
        cn.execute("COMMIT")


def _put(c, tier, key, text):
    if tier == "entity":
        c.set_entity("note", key, {"text": text})
    elif tier == "state":
        c.set_state(key, {"text": text})
    elif tier == "reference":
        c.set_reference(key, text)
    else:
        c.write_event(evaluated=text, acted="noted")


def _words(seed, n=900):
    r = random.Random(seed)
    return r, ["".join(r.choice("bcdfgklmnprst") + r.choice("aeiou") for _ in range(3))
               for _ in range(n)]


def names(rows):
    return [h["key"] for h in rows]


def _holds(rows, needle):
    return [i for i, h in enumerate(rows) if needle in json.dumps(h, default=str)]


@pytest.fixture
def shallow(monkeypatch):
    """A 400-row store stands for a large one: depth 20, no small-store floor."""
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    monkeypatch.setattr(M, "RECALL_FRACTION", 0.0)
    monkeypatch.setattr(M, "RECALL_DEPTH_MAX", 20)
    monkeypatch.setattr(M, "RANKED_LARGE_STORE_ROWS", 100)


# ---- a record is never left out for its length ------------------------------

@pytest.mark.parametrize("tier", ["entity", "state", "reference", "journal"])
def test_long_record_with_every_word_is_returned_at_every_limit(tmp_path, tier):
    """Two records hold "budget review": a four-word reminder and the 250-word
    minutes, which also hold "project" like every other record."""
    r, W = _words(11)
    c = _client(tmp_path / "m.db")
    for i in range(300):
        _put(c, tier, f"note-{i}", "project " + " ".join(r.choices(W, k=r.randint(12, 30))))
    _put(c, tier, "reminder", "budget review: remind Ilse")
    _put(c, tier, "minutes", f"project steering minutes {' '.join(r.choices(W, k=125))} the budget "
         f"review is moved to the ninth, Ilse presents HALDEN-FIGURES {' '.join(r.choices(W, k=125))}")
    for limit in (2, 10, 50):
        got = multi_record_search(c, "project budget review", limit=limit)
        assert _holds(got, "HALDEN"), (tier, limit)
        assert len(got) == 2                    # and no record that holds only "project"
    one = multi_record_search(c, "project budget review", limit=1)
    assert [h["key"] for h in one] == [h["key"] for h in got[:1]]   # the first row of the longer list


def test_long_record_with_every_word_keeps_a_place_among_common_words(tmp_path):
    """Every word is past the depth, and 900 short notes hold two of the three.
    The index's own order puts the long record nowhere near the top."""
    r, W = _words(3)
    pairs = [("alder", "birch"), ("birch", "cedar"), ("alder", "cedar")]
    rows = [(f"n{i}", " ".join(pairs[i % 3]) + " " + " ".join(r.choices(W, k=8))) for i in range(900)]
    gold = ("gold", f"{' '.join(r.choices(W, k=150))} alder ZZGOLD birch {' '.join(r.choices(W, k=150))} cedar")
    c = _client(tmp_path / "m.db", rows + [gold])
    for limit in (2, 5, 30):
        assert names(multi_record_search(c, "alder birch cedar", limit=limit))[0] == "gold", limit


def test_long_record_with_the_rare_words_is_not_passed_over(tmp_path):
    """The long record holds both rare words and not the common one. 210 short
    notes hold the common word only, and the index ranks all of them higher."""
    r, W = _words(5)
    rows = [(f"f{i}", " ".join(r.choices(W, k=10))) for i in range(1800)]
    rows += [(f"c{i}", "harbour " + " ".join(r.choices(W, k=6))) for i in range(210)]
    rows.append(("long", f"{' '.join(r.choices(W, k=300))} zebrafish supplier {' '.join(r.choices(W, k=300))}"))
    c = _client(tmp_path / "m.db", rows)
    assert names(multi_record_search(c, "harbour zebrafish supplier", limit=5)) == ["long"]


def test_six_words_in_a_long_record_beat_one_in_a_short_one(tmp_path, shallow):
    """Length lowers what a word is worth in a row, down to a bound."""
    r, W = _words(8)
    rare = "alder birch cedar dogwood elm fir"
    rows = [(f"fill-{i}", f"cluster {FILL} item{i}") for i in range(400)]
    rows.append(("short", "cluster alder"))
    rows.append(("long", f"cluster {' '.join(r.choices(W, k=400))} {rare} {' '.join(r.choices(W, k=400))}"))
    c = _client(tmp_path / "m.db", rows)
    assert names(multi_record_search(c, "cluster " + rare, limit=2)) == ["long", "short"]


# ---- every record type on one scale, whichever is the largest ----------------

def _journal_heavy(path, largest):
    r, W = _words(7)
    rows = [(f"note-{i}", "project update " + " ".join(r.choices(W, k=8))) for i in range(600)]
    rows.append(("zebra-note", "project update: the zebrafish tank supplier is Halden Aquatics. "
                 + " ".join(r.choices(W, k=30))))
    c = _client(path, rows)
    c.set_state("focus", {"text": "current project focus is the quarterly report"})
    texts = [f"tool call {i} finished " + " ".join(r.choices(W, k=6)) for i in range(700)]
    if largest == "reference":
        for i, text in enumerate(texts):
            c.set_reference(f"ref-{i}", text)
        return c
    with c._storage.connection() as cn:
        cn.execute("BEGIN")
        for i, text in enumerate(texts):
            cn.execute("INSERT INTO journal_events(id,tenant_id,ts,evaluated) VALUES(?,?,?,?)",
                       (f"j{i}", "t1", "2026-12-01T00:00:00Z", json.dumps({"t": text})))
        cn.execute("COMMIT")
    return c


@pytest.mark.parametrize("largest", ["journal", "reference"])
def test_rare_word_counts_when_the_largest_type_lacks_the_words(tmp_path, largest):
    c = _journal_heavy(tmp_path / "m.db", largest)
    for query in ("zebrafish project update", "project zebrafish supplier"):
        for kw in ({}, {"scope": "graph"}):
            assert names(multi_record_search(c, query, limit=10, **kw)) == ["zebra-note"], (query, kw)


def test_rare_word_counts_in_search_with_tiers(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)      # search() ranks past 400 rows
    c = _journal_heavy(tmp_path / "m.db", "journal")
    for tiers in (None, ("entity", "state"), ("entity",)):
        got = c.search("zebrafish project update absentword", limit=5, tiers=tiers)
        assert names(got)[0] == "zebra-note", tiers


def test_rare_word_outweighs_two_common_ones(tmp_path, shallow):
    rows = [(f"fill-{i}", f"cluster latency {FILL * 2} item{i}") for i in range(400)]
    c = _client(tmp_path / "m.db", rows + [("gold", "rollback " + FILL * 2)])
    assert names(multi_record_search(c, "cluster latency rollback", limit=3))[0] == "gold"


def test_other_tenant_rows_do_not_blow_up_a_score(tmp_path, shallow):
    """In a shared file the index weighs a word by every tenant's rows. What
    a word adds to a row's score stays within its bound whatever the index says."""
    c = _client(tmp_path / "m.db", [(f"g{i}", f"greta cluster {FILL} item{i}") for i in range(60)]
                + [("gold", "greta cluster rollback")])
    _notes(c, [(f"o{i}", f"other tenant {FILL} item{i}") for i in range(3000)], tenant="t2")
    got = multi_record_search(c, "greta cluster rollback", limit=5)
    assert names(got)[0] == "gold" and "other" not in json.dumps(list(got))
    assert all(-h["rank"] <= 3 * (1 + C._STRENGTH_GAIN) * C._word_weight(61, 1) for h in got)


# ---- the small-store floor ----------------------------------------------------

def _floor_store(path, n):
    """`dune` is in every row. Besides it, the gold row holds a word of one
    row (`alder`), one of 30 rows (`birch`) and one of 120 (`cedar`)."""
    rows = [(f"b{i}", f"dune birch item{i}") for i in range(29)]
    rows += [(f"c{i}", f"dune cedar item{i}") for i in range(119)]
    rows += [(f"d{i}", f"dune item{i}") for i in range(n - 149)]
    return _client(path, rows + [("gold", "dune alder birch cedar")])


def test_floor_keeps_a_rarer_word_and_drops_a_common_one(tmp_path):
    c = _floor_store(tmp_path / "m.db", 400)
    got = names(multi_record_search(c, "dune alder birch cedar", limit=50))
    assert got[0] == "gold" and len(got) == 30
    assert all(k.startswith("b") for k in got[1:])


@pytest.mark.parametrize("n, padded", [(3990, False), (4010, True)])
def test_floor_ends_where_large_stores_begin(tmp_path, n, padded):
    c = _floor_store(tmp_path / "m.db", n)
    got = names(multi_record_search(c, "dune alder birch cedar", limit=50))
    assert got[0] == "gold" and (len(got) == 50) is padded


@pytest.mark.usefixtures("refuse_long_questions")
def test_long_negated_question_is_refused_on_a_small_store_only(tmp_path, monkeypatch):
    rows = [(f"n{i}", f"greta birthday planning office owner team item{i}") for i in range(400)]
    c = _client(tmp_path / "m.db", rows)
    q = "why does greta not have the birthday planning office owner team"
    r = multi_record_search(c, q, limit=5)
    assert list(r) == [] and r.verdict.code is VerdictCode.NEGATION_ABSTAIN
    monkeypatch.setattr(M, "RANKED_LARGE_STORE_ROWS", 100)
    r = multi_record_search(c, q, limit=5)
    assert len(r) == 5 and "not" in r.verdict.dropped_function


# ---- a letter that folds to another in a query --------------------------------

def test_long_s_in_a_query_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    c = _client(tmp_path / "m.db", [(f"n{i}", f"project meeting notes {i}") for i in range(410)])
    assert len(c.search("project meeting \u017fep 5", limit=5)) == 5
    r = multi_record_search(c, "project meeting \u017fep 5", limit=5)
    assert r.verdict.tokens == ["\u017fep"]                  # a word no record holds


# ---- nothing tells a right guess at a key from a wrong one --------------------

def _pair(tmp_path, build):
    """The same store twice, one word inside a masked token apart."""
    out = []
    for inner in ("qalphatok", "zgammatok"):
        c = _client(tmp_path / f"{inner}.db")
        out.append(build(c, TOKEN.format(inner)))
    return out


def _seen(rows):
    return [(h["tier"], "key-row" if "redacted" in json.dumps(h, default=str) else
             (h["key"] if h["tier"] != "journal" else "event"), round(h["rank"], 9)) for h in rows]


def test_word_weight_does_not_count_a_match_inside_a_key(tmp_path):
    """The guess is a plain word in a state note. A key in an entity holds it
    too: it must not weigh less for that."""
    def build(c, token):
        _notes(c, [(f"n{i}", ("cluster " if i % 2 else "weekly ") + f"general notes item{i}")
                   for i in range(430)])
        for k in range(0, 8, 2):
            c.set_entity("note", f"yard{k}", {"text": "zebrafish" + " general notes" * k})
        c.set_entity("note", "vault", {"text": f"bot token {token}"})
        c.set_state("other-state", {"text": "status board"})
        c.set_state("my-guess", {"text": "qalphatok padding words padding words"})
        return _seen(multi_record_search(c, "cluster zebrafish qalphatok", limit=10))
    a, b = _pair(tmp_path, build)
    assert a == b and ("state", "my-guess") in [x[:2] for x in a]


def test_word_past_the_depth_weighs_the_same_with_one_hidden_match(tmp_path, shallow):
    def build(c, token):
        rows = [(f"fill-{i}", f"cluster latency {FILL * 2} item{i}") for i in range(400)]
        rows += [(f"d{i}", f"qalphatok cluster {FILL * 3}") for i in range(30)]
        _notes(c, rows + [("vault", f"cluster latency bot token {token} " + FILL)])
        return _seen(multi_record_search(c, "cluster latency qalphatok", limit=50))
    a, b = _pair(tmp_path, build)
    assert a == b and "key-row" in [x[1] for x in a]
    assert C._coarse(1000) == 768 and C._coarse(31) == C._coarse(30) == 24 and C._coarse(3) == 3
    assert all(C._coarse(n) <= C._coarse(n + 1) <= n + 1 for n in range(5000))


def test_key_row_is_scored_on_the_words_it_shows(tmp_path, shallow):
    """The key row shows two query words and hides a third inside its token."""
    def build(c, token):
        rows = [(f"fill-{i}", f"cluster latency {FILL * 2} item{i}") for i in range(400)]
        _notes(c, rows + [("vault", f"cluster latency bot token {token}"),
                          ("own", "qalphatok cluster")])
        return _seen(multi_record_search(c, "cluster latency qalphatok", limit=50))
    a, b = _pair(tmp_path, build)
    assert a == b and "key-row" in [x[1] for x in a]


def test_journal_event_with_a_key_takes_no_slot(tmp_path):
    """A journal event that holds a key and loses its place on its visible
    words: the event behind it moves up, as for a wrong guess."""
    def build(c, token):
        r = random.Random(1)
        _notes(c, [(f"n{i}", ("cluster " if i % 3 else "") + "weekly notes "
                    + " ".join(r.choices(["alpha", "beta", "gamma", "delta", "omega"], k=8)))
                   for i in range(450)])
        for i in range(40):
            c.write_event(evaluated=f"cluster latency call about the cluster latency rollback {i}",
                          acted="done", ts=f"2026-03-{i % 28 + 1:02d}T00:00:00Z")
        c.write_event(evaluated=f"cluster notes: slack bot token {token} was pasted here by mistake "
                                "during the long weekly review meeting", acted="noted",
                      ts="2026-03-13T00:00:00Z")
        c.set_entity("note", "my-guess", {"text": "qalphatok"})
        return [_seen(multi_record_search(c, "cluster latency qalphatok", limit=n)) for n in (5, 10, 30)]
    a, b = _pair(tmp_path, build)
    assert a == b and len(a[1]) == 10


@pytest.mark.parametrize("copies", [3, 25, 120])
def test_copies_of_a_key_take_no_ranked_slot(tmp_path, copies):
    """Fewer copies than the recall depth (200): past it the word of the key
    is weighed on its rounded count, as in 0.11.0 on its raw count."""
    def build(c, token):
        r = random.Random(1)
        rows = [(f"n{i:03d}", ("cluster " if i % 3 else "") + ("latency " * (i % 4)) + "weekly notes "
                 + " ".join(r.choices(["alpha", "beta", "gamma", "delta", "omega"], k=8)))
                for i in range(4300)]
        rows += [(f"copy{i:03d}", f"cluster weekly notes about the bot, its token {token} and a long "
                  "list of other small matters for the review meeting") for i in range(copies)]
        _notes(c, rows + [("my-guess", "qalphatok")])
        for i in range(30):
            c.set_state(f"s{i:02d}", {"text": f"cluster latency status board {i}"})
        return [_seen(multi_record_search(c, "cluster latency qalphatok", limit=n)) for n in (10, 50)]
    a, b = _pair(tmp_path, build)
    assert a == b and len(a[0]) == 10


# ---- search(): full matches first, a bounded count, rarer words rank the fill --

@pytest.fixture
def large(monkeypatch):
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)      # search() ranks past 400 rows


def _rows(extra=()):
    return [(f"fill-{i}", f"cluster latency {FILL * 2} item{i}") for i in range(400)] + list(extra)


GOLD = ("gold", "cluster cluster latency latency rollback rollback plan " + FILL)


def test_search_with_enough_full_matches_reads_nothing_else(tmp_path, large, monkeypatch):
    c = _client(tmp_path / "m.db", _rows([GOLD]))
    for name in ("_holder_rows", "_tier_counts", "_tier_count", "_ranked_ids"):
        monkeypatch.setattr(C.MemoryClient, name, lambda *a, **k: pytest.fail("read past the full matches"))
    assert len(c.search("cluster latency weekly notes", limit=5)) == 5


def test_search_counts_a_common_word_only_up_to_the_depth(tmp_path, large, monkeypatch):
    c = _client(tmp_path / "m.db", _rows([GOLD]))
    monkeypatch.setattr(C, "_HIDDEN_ROWS_ASKED", 0)
    counted, listed = [], []
    count, rows = C.MemoryClient._tier_counts, C.MemoryClient._holder_rows
    monkeypatch.setattr(C.MemoryClient, "_tier_counts",
                        lambda self, *a, **k: counted.append(count(self, *a, **k)) or counted[-1])
    monkeypatch.setattr(C.MemoryClient, "_holder_rows",
                        lambda self, t, *a: listed.append(t) or rows(self, t, *a))
    monkeypatch.setattr(C.MemoryClient, "_tier_count", lambda *a, **k: pytest.fail("a full count"))
    # an unknown word: free places are filled as on the usual path
    assert names(c.search("cluster rollback plan absentword", limit=5))[0] == "gold"
    assert {t: sum(n.values()) for t, n in counted[0].items()} == {
        "cluster": 21, "rollback": 1, "plan": 1, "absentword": 0}     # depth 20 here, 200 released
    assert listed == ["rollback", "plan"] and len(counted) == 1


def test_common_words_do_not_rank_the_fill(tmp_path, large, monkeypatch):
    c = _client(tmp_path / "m.db", _rows([GOLD, ("decoy", "notwithstanding " + FILL)]))
    asked = []
    real = C.MemoryClient._ranked_ids
    monkeypatch.setattr(C.MemoryClient, "_ranked_ids",
                        lambda self, toks, **k: asked.append(list(toks)) or real(self, toks, **k))
    got = names(c.search("notwithstanding cluster latency rollback plan", limit=5))
    assert got[:2] == ["gold", "decoy"] and asked == [["notwithstanding", "rollback", "plan"]]


def test_only_common_words_take_the_usual_path(tmp_path, large, monkeypatch):
    c = _client(tmp_path / "m.db", _rows([("odd", "cluster matters")]) + [
        (f"x{i}", f"latency alone {i}") for i in range(60)])
    monkeypatch.setattr(C.MemoryClient, "_ranked_ids", lambda *a, **k: pytest.fail("ranked"))
    got = c.search("cluster latency absentword", limit=5)
    monkeypatch.setenv("SIBYL_MEMORY_RANKED_ORDER", "0")
    assert got and list(got) == list(c.search("cluster latency absentword", limit=5))


@pytest.mark.usefixtures("refuse_long_questions")
def test_multi_record_counts_in_bounded_steps(tmp_path, shallow, monkeypatch):
    """Is every word in the index (one row each), then every word counted up
    to the depth, a look at the rows that show it (one row for a listed word,
    the depth and one more for a commoner one), and only then the full count
    of the words past the depth."""
    c = _client(tmp_path / "m.db", _rows([GOLD]))
    asked, looked = [], []
    real, look = C.MemoryClient._tier_counts, C.MemoryClient._visible_count
    monkeypatch.setattr(C.MemoryClient, "_tier_counts", lambda self, toks, tiers=None, cap=None: (
        asked.append((list(toks), cap)), real(self, toks, tiers, cap=cap))[1])
    monkeypatch.setattr(C.MemoryClient, "_visible_count", lambda self, tok, tiers, most, gate: (
        looked.append((tok, most)), look(self, tok, tiers, most, gate))[1])
    multi_record_search(c, "cluster rollback zorbulate", limit=5)
    assert asked == [(["cluster", "rollback", "zorbulate"], 0)] and looked == []
    del asked[:], looked[:]
    multi_record_search(c, "cluster rollback plan", limit=5)
    assert asked == [(["cluster", "rollback", "plan"], 0), (["cluster", "rollback", "plan"], 20),
                     (["cluster"], None)]
    assert looked == [("cluster", 20), ("rollback", 0), ("plan", 0)]


# ---- a query the index cannot take ----------------------------------------------

@pytest.mark.parametrize("q", ["kestrel\x00migration", "\x00", "kestrel \ud800 migration", "\ud800",
                               "n1\x00", "kestrel\udc00 window"])
def test_nul_or_half_a_surrogate_in_a_query_is_answered(tmp_path, q):
    c = _client(tmp_path / "m.db", [(f"n{i}", f"kestrel migration window note {i}") for i in range(30)])
    for scope in ("all", "graph"):
        r = multi_record_search(c, q, limit=5, scope=scope)
        assert isinstance(r, list) and r.verdict.code is not None
    assert isinstance(c.search(q, limit=5), list)
    assert len(multi_record_search(c, "kestrel\x00migration", limit=5)) == 5
