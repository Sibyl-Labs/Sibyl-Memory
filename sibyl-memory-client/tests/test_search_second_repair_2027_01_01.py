"""Second search repair before 0.12.0 (2027-01-01).

Ranked order: which words a row holds decides before how strongly it holds
them, one order serves every limit, and the shortlist counts what the score
counts. Counting: whether a word is there and whether it is common is asked of
the rows that show it. No pattern rescans a long run."""
import json
import random
import re
import time

import pytest

import sibyl_memory_client.client as C
import sibyl_memory_client.multi_record as M
from sibyl_memory_client import MemoryClient, redact, shadow
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.verdicts import VerdictCode

FILL = "general update about nothing special for the weekly notes and other small matters "
TOKEN = "xox" "b-123456789012-{}-bravotoken-9xYz"          # made up
EVERYDAY = ("deploy cluster latency rollback plan weekly report budget invoice customer meeting "
            "notes database migration release server error login password reset schedule vendor "
            "contract review design approved summary action item owner priority ticket support "
            "billing refund upgrade feature request bug fix patch version test staging "
            "production").split()


def _client(path, rows=()):
    c = MemoryClient.local(str(path), tenant_id="t1", entitlement_gate=NullEntitlementGate(),
                           tier="pro", telemetry=False)
    _notes(c, rows)
    return c


def _notes(c, rows, start=0):
    with c._storage.connection() as cn:
        cn.execute("BEGIN")
        for i, (name, text) in enumerate(rows, start):
            cn.execute("INSERT INTO entities(id,tenant_id,category,name,status,body) "
                       "VALUES(?,?,?,?,'active',?)",
                       (f"e{start}-{i}", "t1", "note", name, json.dumps({"text": text})))
        cn.execute("COMMIT")


def names(rows):
    return [h["key"] for h in rows]


def _text(r, n, extra=()):
    words = [r.choice(EVERYDAY) for _ in range(n)] + list(extra)
    r.shuffle(words)
    return " ".join(words)


@pytest.fixture
def shallow(monkeypatch):
    """A 400-row store stands for a large one: depth 20, no small-store floor."""
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    monkeypatch.setattr(M, "RECALL_FRACTION", 0.0)
    monkeypatch.setattr(M, "RECALL_DEPTH_MAX", 20)
    monkeypatch.setattr(M, "RANKED_LARGE_STORE_ROWS", 100)


# ---- 1. a long run in a stored text ------------------------------------------

def test_a_long_run_of_backslashes_costs_its_length():
    """The gate indexes a masked text once more with its escaped line breaks
    cut out. A record holding thousands of backslashes took seconds."""
    gate = C._SearchGate()
    text = json.dumps({"text": "deploy guide " + "\\" * 12000 + " end of page\\nappendix"})
    started = time.perf_counter()
    assert gate.matches('"deploy"', text) and gate.matches('"appendix"', text)
    assert not gate.matches('"nappendix" AND "absent"', text)
    assert time.perf_counter() - started < 1.5


def _patterns(module):
    found = {}

    def walk(value, depth=0):
        if isinstance(value, re.Pattern):
            found[(value.pattern, value.flags)] = value
        elif isinstance(value, (tuple, list, set, frozenset)) and depth < 3:
            for item in value:
                walk(item, depth + 1)
        elif isinstance(value, dict) and depth < 3:
            for key, item in value.items():
                walk(key, depth + 1)
                walk(item, depth + 1)
    for value in vars(module).values():
        walk(value)
    return list(found.values())


@pytest.mark.parametrize("module", [C, M, redact, shadow], ids=lambda m: m.__name__.split(".")[-1])
def test_no_pattern_of_the_search_modules_rescans_a_long_run(module):
    runs = ["\\", "a", "1", " ", "-", "a ", "1 ", "march ", "may 5 ", "1 of ", "sk-", "x=", "a.",
            "\\n", "begin ", "2026-03-", "[ "]
    slow = []
    for rx in _patterns(module) + [re.compile(r"\\+[nrtbf]")]:     # the last one is the old fault
        for run in runs:
            for head, tail in (("", ""), ("", "!"), ("1", "!"), ("march", "!")):
                text = head + run * (24000 // len(run)) + tail
                started = time.perf_counter()
                rx.search(text)
                if time.perf_counter() - started > 1.0:
                    slow.append((rx.pattern, run))
    assert {pattern for pattern, _run in slow} == {r"\\+[nrtbf]"}   # found, and nothing else


def test_a_long_run_in_a_query_is_read_once():
    started = time.perf_counter()
    for q in ("march " * 800, "1 " * 2000, "may 5 " * 700, "2026-03-" * 500, "13 of " * 600):
        C._sanitize_fts5_query(q)
        M._significant_tokens(q)
    assert time.perf_counter() - started < 1.0


# ---- 2. a word inside a masked key decides nothing ----------------------------

def _seen(rows):
    return ([(h["tier"], "key-row" if "redacted" in json.dumps(h, default=str) else h["key"],
              round(h["rank"], 9)) for h in rows],
            rows.verdict.code, list(rows.verdict.tokens))


def _pair(tmp_path, build):
    """The same store twice, one word inside a masked token apart."""
    out = []
    for inner in ("qalphatok", "zgammatok"):
        c = _client(tmp_path / f"{inner}.db")
        out.append(build(c, TOKEN.format(inner)))
    return out


@pytest.mark.parametrize("copies", [150, 201, 260])
def test_many_records_holding_one_key_do_not_confirm_a_word_of_it(tmp_path, copies):
    """More records hold the key than the search depth lists (200). A right
    guess at a word of the key is answered like a wrong one: as a word no record holds."""
    def build(c, token):
        _notes(c, [(f"n{i}", f"team note {i} about the deploy pipeline and the staging servers")
                   for i in range(300)])
        _notes(c, [(f"k{j}", f"deploy runbook rotation copy{j}. bot token {token} ask ops")
                   for j in range(copies)], start=1000)
        return [_seen(multi_record_search(c, q, limit=n))
                for q in ("deploy qalphatok", "qalphatok staging", "staging qalphatok servers")
                for n in (3, 10)]
    a, b = _pair(tmp_path, build)
    assert a == b
    assert all(code is VerdictCode.RANKED_FALLBACK and toks == ["qalphatok"] for _rows, code, toks in a)


def test_a_word_many_keys_hide_is_weighed_by_the_rows_that_show_it(tmp_path):
    """Five notes show the guessed word and 260 records hide it in one key.
    It weighs what a word of five rows weighs, in every score."""
    def build(c, token):
        _notes(c, [(f"n{i}", f"team note {i} about the deploy pipeline and the staging servers")
                   for i in range(300)])
        _notes(c, [(f"own{i}", f"qalphatok staging plan {i}") for i in range(5)], start=500)
        _notes(c, [(f"k{j}", f"deploy runbook rotation copy{j}. bot token {token} ask ops")
                   for j in range(260)], start=1000)
        return [_seen(multi_record_search(c, q, limit=10))
                for q in ("qalphatok staging servers", "deploy qalphatok pipeline")]
    a, b = _pair(tmp_path, build)
    assert a == b and a[0][1] is VerdictCode.OK and a[0][0][0][1].startswith("own")


def test_a_hidden_whole_word_does_not_pick_the_path(tmp_path, shallow):
    """One note shows the guessed word only as part of a longer word, which
    the part-word search finds. A key that holds it as a whole word must not
    send the query down the other path."""
    def build(c, token):
        rows = [(f"fill-{i}", f"cluster latency {FILL} item{i}") for i in range(300)]
        _notes(c, rows + [("part", "megaqalphatokland cluster latency"),
                          ("vault", f"rotation bot token {token} " + FILL)])
        got = [_seen(multi_record_search(c, q, limit=10))
               for q in ("cluster qalphatok latency", "qalphatok cluster")]
        return [([row[:2] for row in rows_], code, toks) for rows_, code, toks in got]
    a, b = _pair(tmp_path, build)
    assert a == b


@pytest.mark.parametrize("visible", [19, 20, 21, 40])
def test_one_hidden_match_does_not_move_a_word_past_the_depth(tmp_path, shallow, visible):
    """`visible` notes show the guessed word and one key hides it. With as
    many visible notes as the depth lists (20 here), the hidden match would be
    the one that switches ranked order on."""
    def build(c, token):
        rows = [(f"fill-{i}", f"cluster {FILL} item{i}") for i in range(300)]
        rows += [(f"own-{i}", f"qalphatok harvest {FILL} item{i}") for i in range(visible)]
        _notes(c, rows + [("vault", f"harvest rotation bot token {token} " + FILL)])
        got = [_seen(multi_record_search(c, q, limit=10))
               for q in ("harvest qalphatok rotation", "qalphatok harvest")]
        # Which rows, in which order, and the verdict. Not `rank`: while no word
        # is past the depth it is the index's own score, which counts the key.
        return [([row[:2] for row in rows], code, toks) for rows, code, toks in got]
    a, b = _pair(tmp_path, build)
    assert a == b and a[0][1] is VerdictCode.OK


def test_visible_count_passes_the_rows_that_hide_a_word(tmp_path):
    c = _client(tmp_path / "m.db", [(f"k{j}", f"runbook copy{j} bot token {TOKEN.format('qalphatok')}")
                                    for j in range(30)] + [(f"v{j}", f"qalphatok note {j}") for j in range(7)])
    gate = C._SearchGate()
    assert c._visible_count("qalphatok", None, 0, gate)[0] == 1         # the first visible row is the 31st
    assert c._visible_count("qalphatok", None, 5, gate)[0] == 6
    assert c._visible_count("qalphatok", None, 6, gate) == (7, 0)       # seven plain rows: nothing looked into
    assert c._visible_count("qalphatok", None, 20, gate) == (7, 30)     # exact: fewer than asked for
    assert c._visible_count("runbook", None, 20, gate) == (21, 0)
    assert c._visible_count("zgammatok", None, 20, gate) == (0, 0)
    c.mask_reads = False
    assert c._visible_count("qalphatok", None, 40, gate) == (37, 0)


def test_visible_count_masks_nothing_when_plain_rows_settle_it(tmp_path, monkeypatch):
    """Rows the masker cannot change show what they hold. Twelve of them among
    the first rows read are more than the ten asked for."""
    rows = [(f"p{j}", f"harbour notes {j}") for j in range(12)]
    rows += [(f"k{j}", f"harbour copy{j} bot token {TOKEN.format('qalphatok')}") for j in range(12)]
    c = _client(tmp_path / "m.db", rows)
    masked = []
    real = redact.mask_counts
    monkeypatch.setattr(redact, "mask_counts", lambda obj: masked.append(1) or real(obj))
    assert c._visible_count("harbour", None, 10, C._SearchGate()) == (11, 0) and not masked
    assert c._visible_count("harbour", None, 12, C._SearchGate()) == (13, 0) and masked    # the key rows show it too
    assert c._visible_count("qalphatok", None, 10, C._SearchGate()) == (0, 12)


def test_a_row_the_masker_leaves_alone_is_masked_again_after_it_changes(tmp_path):
    """Rows full of hint words ("task", "live") are checked once per version.
    A credential written into such a row later is masked like any other."""
    c = _client(tmp_path / "m.db", [(f"n{i}", f"task list for the live rollout {i}") for i in range(30)])
    assert c._visible_count("rollout", None, 50, C._SearchGate()) == (30, 0)
    assert len(c._flag_cache) == 30 and not any(flag for _sig, flag in c._flag_cache.values())
    masked = []
    real = redact.mask_counts
    redact_seen = lambda obj: masked.append(1) or real(obj)
    try:
        redact.mask_counts = redact_seen
        assert c._visible_count("rollout", None, 50, C._SearchGate()) == (30, 0)
    finally:
        redact.mask_counts = real
    assert not masked                       # the same rows, unchanged: not masked again
    c.set_entity("note", "n3", {"text": f"task list for the live rollout, bot token {TOKEN.format('qalphatok')}"})
    got = c.search("rollout task", limit=50)
    assert len(got) == 30 and "qalphatok" not in json.dumps(list(got))
    assert c._visible_count("qalphatok", None, 50, C._SearchGate()) == (0, 1)
    assert names(c.search("rollout qalphatok", limit=50)) == names(c.search("rollout zgammatok", limit=50))
    right, wrong = (multi_record_search(c, f"rollout {w}") for w in ("qalphatok", "zgammatok"))
    assert names(right) == names(wrong) and right.verdict.tokens == ["qalphatok"]


@pytest.mark.parametrize("inner, guesses", [
    ("qqqqredactedqqqq", ["redacted", "dacte", "deploy redacted", "redacted rotation", "slack"]),
    ("body-tier-category", ["tier", "category", "body", "deploy tier", "body rotation runbook", "entity"]),
    ("redacted-slack-9xyz", ["redacted", "slack", "deploy redacted", "slack rotation", "9xyz"])])
def test_the_mask_and_the_field_names_confirm_nothing(tmp_path, inner, guesses):
    """The masked text reads "[redacted:slack:...]" and a hit calls its fields
    tier, key, category and body. A guess that is one of those words is
    answered as for a key that does not hold it."""
    out = []
    for token in (TOKEN.format(inner), TOKEN.format("wxyzwxyz-abcd-efghijkl")):
        c = _client(tmp_path / f"{len(out)}.db", [(f"n{i}", f"team note {i} about the deploy pipeline")
                                                  for i in range(120)])
        c.set_entity("secret", "k0", {"text": f"deploy pipeline staging rotation runbook. bot token {token} ask ops"})
        out.append([(names(fn(q)), fn(q).verdict.code) for q in guesses
                    for fn in (lambda q: c.search(q, limit=5), lambda q: multi_record_search(c, q, limit=5))])
    assert out[0] == out[1]


# ---- 3. the shortlist counts what the score counts ----------------------------

def test_shortlist_asks_the_index_for_neighbors_too(tmp_path, shallow, monkeypatch):
    c = _client(tmp_path / "m.db", [(f"fill-{i}", f"cluster latency {FILL} rollback item{i}")
                                    for i in range(400)])
    asked = []
    real = C.MemoryClient._ranked_window
    monkeypatch.setattr(C.MemoryClient, "_ranked_window",
                        lambda self, tier, q, *a, **k: asked.append(q) or real(self, tier, q, *a, **k))
    multi_record_search(c, "cluster latency rollback", limit=5)
    assert asked and all('NEAR("cluster" "latency", 8)' in q and 'NEAR("latency" "rollback", 8)' in q
                         for q in asked)
    asked.clear()
    monkeypatch.setenv("SIBYL_MEMORY_RANKED_NEAR", "0")
    multi_record_search(c, "cluster latency rollback", limit=5)
    assert asked and not any("NEAR" in q for q in asked)


def test_neighbors_bring_a_row_into_a_narrow_shortlist(tmp_path, shallow, monkeypatch):
    """Every note holds both words, far apart, so the index tells none of them
    from the record that has the two side by side. That record was written
    last, and five rows are read per pass here (50 released)."""
    r = random.Random(4)
    far = " ".join(r.choices(EVERYDAY, k=12))
    rows = [(f"d{i}", f"alder {far} item{i} {far} birch") for i in range(360)]
    c = _client(tmp_path / "m.db", rows + [("gold", f"{far} alder birch item {far}")])
    monkeypatch.setattr(C, "_RANKED_WINDOW", 5)
    got = multi_record_search(c, "alder birch", limit=3)
    assert names(got)[0] == "gold" and got[0]["rank"] < got[1]["rank"]


def test_rows_with_every_word_are_asked_for_only_while_a_pass_can_read_them_all(tmp_path, shallow,
                                                                               monkeypatch):
    """Every note holds both words, so holding both tells none of them apart:
    the index chooses, and it counts the words standing side by side. Asked
    for by name, the shortest notes would come as well, whatever the index
    says. Five rows per pass here (50 released)."""
    r = random.Random(4)
    far = " ".join(r.choices(EVERYDAY, k=12))
    rows = [(f"apart{i}", f"alder item{i} {far} birch") for i in range(300)]
    rows += [(f"side{i}", f"{far} alder birch item{i} {far}") for i in range(5)]
    c = _client(tmp_path / "m.db", rows)
    monkeypatch.setattr(C, "_RANKED_WINDOW", 5)
    scored = []
    real = C.MemoryClient._ranked_scores
    monkeypatch.setattr(C.MemoryClient, "_ranked_scores",
                        lambda self, found, *a: scored.append(sorted(h["key"] for h in found)) or real(self, found, *a))
    got = multi_record_search(c, "alder birch", limit=5)
    assert sorted(names(got)) == scored[0] == [f"side{i}" for i in range(5)]
    # one more word, which a single note holds: now few rows hold every word
    c.set_entity("note", "long", {"text": f"alder {far} {far} cedar {far} {far} birch"})
    del scored[:]
    assert names(multi_record_search(c, "alder birch cedar", limit=5))[0] == "long"
    assert "long" in scored[0]


# ---- 5. which words a row holds decides first ---------------------------------

def _runbook_store(path, long_words=600, notes=700, loud=0):
    """Everyday notes, one long record that holds every word of the query and
    the only rare one, and a short note that holds the rare word."""
    r = random.Random(9)
    rows = [(f"note{i}", _text(r, 25)) for i in range(notes)]
    rows += [(f"loud{i}", "deploy cluster rollback plan " * 4 + f"item{i}") for i in range(loud)]
    c = _client(path, rows + [("runbook-7", _text(r, long_words, ["zanzibar", "quokka", "deploy"]))])
    c.set_state("status-note", {"text": _text(r, 10, ["zanzibar", "quokka", "deploy"])})
    return c


@pytest.mark.parametrize("long_words, loud", [(600, 0), (60, 0), (3000, 0), (600, 40)])
def test_record_with_every_word_is_never_behind_one_without_the_rare_word(tmp_path, long_words, loud):
    c = _runbook_store(tmp_path / "m.db", long_words, loud=loud)
    for limit in (1, 2, 5, 10, 50):
        got = multi_record_search(c, "deploy cluster zanzibar rollback plan", limit=limit)
        assert names(got)[0] == "runbook-7", limit
        lacking = [i for i, h in enumerate(got) if "zanzibar" not in json.dumps(h["body"])]
        holding = [i for i, h in enumerate(got) if "zanzibar" in json.dumps(h["body"])]
        assert not lacking or max(holding) < min(lacking)
        if limit > 1:
            assert names(got)[1] == "status-note"


def test_strength_adds_at_most_its_gain():
    """However often a row repeats a word and however short it is, the word
    counts at most (1 + gain) times its weight, and never less than once."""
    w = {"rare": 6.0, "a": 1.0, "b": 1.0, "c": 1.0}
    once = C._row_score(w, {"rare": 0.0}, {})
    assert once == 6.0
    assert C._row_score(w, {"rare": 1e9}, {"rare": 50}) <= 6.0 * (1 + C._STRENGTH_GAIN)
    assert C._row_score(w, {"rare": C._STRENGTH_HALF}, {}) == pytest.approx(6.0 * (1 + C._STRENGTH_GAIN / 2))
    assert C._row_score(w, {"rare": 1.0}, {}) == pytest.approx(6.0 * (1 + C._STRENGTH_GAIN / 3))
    assert C._row_score(w, {"rare": 1.0}, {"rare": 1}) > C._row_score(w, {"rare": 1.0}, {})
    # every word, barely held, against the common words held as strongly as can
    # be: the rare word is two thirds of this query
    every = C._row_score(w, {t: 0.0 for t in w}, {})
    common = C._row_score(w, {t: 1e9 for t in "abc"}, {t: 9 for t in "abc"})
    assert C._STRENGTH_GAIN <= 2.0 and every >= common


def test_word_weight_is_steep_and_never_zero():
    assert C._word_weight(1000, 1000) > 0 and C._word_weight(1000, 5000) > 0
    assert C._word_weight(1000, 2) > 4 * C._word_weight(1000, 400)
    assert all(C._word_weight(1000, n) > C._word_weight(1000, n + 1) for n in range(0, 1000, 7))
    assert C._share_weight(1000, 500) == 0.0 and C._share_weight(1000, 600) == 0.0


# ---- 5. one order for every limit ---------------------------------------------

@pytest.mark.parametrize("query", ["deploy cluster zanzibar rollback plan", "budget invoice customer",
                                   "deploy quokka", "release plan approved"])
def test_a_shorter_list_is_the_start_of_a_longer_one(tmp_path, query):
    c = _runbook_store(tmp_path / "m.db")
    whole = names(multi_record_search(c, query, limit=50))
    for limit in (1, 2, 3, 5, 10, 30):
        assert names(multi_record_search(c, query, limit=limit)) == whole[:limit], limit


@pytest.mark.parametrize("query", ["cluster latency rollback plan", "cluster latency approved plan"])
def test_a_list_longer_than_one_pass_continues_the_shorter_one(tmp_path, shallow, monkeypatch, query):
    """Passes of 4, 16 and 64 rows here (50, 200 and 800 released). Every
    third note is a draft, which a question about the approved plan leaves out
    unless the note says "approved" itself."""
    r = random.Random(2)
    rows = [(f"n{i}", ("draft " if i % 3 == 0 else "") + "cluster latency "
             + " ".join(r.choices(["rollback", "plan", "approved", "alpha", "beta", "gamma"], k=r.randint(2, 9))))
            for i in range(400)]
    c = _client(tmp_path / "m.db", rows)
    monkeypatch.setattr(C, "_RANKED_WINDOW", 4)
    whole = multi_record_search(c, query, limit=40)
    assert len(whole) == 40 and len(set(names(whole))) == 40
    for limit in (1, 2, 3, 4, 5, 7, 12, 16, 17, 30):
        assert names(multi_record_search(c, query, limit=limit)) == names(whole)[:limit], limit
    drafts = [h["key"] for h in whole if M._pure_prep(json.dumps(h["body"]).lower())]
    assert bool(drafts) is ("approved" not in query)
    ranks = [h["rank"] for h in whole[:4]]
    assert ranks == sorted(ranks)               # within a pass: best score first


def test_small_store_floor_is_judged_before_the_cut(tmp_path):
    """Three words most notes hold and one word a single note holds: the
    first hit is that note at every limit."""
    r = random.Random(6)
    rows = [(f"n{i}", "change request traffic " + _text(r, 20)) for i in range(600)]
    c = _client(tmp_path / "m.db", rows + [("gold", "subtly " + _text(r, 400) + " change request traffic")])
    for limit in (1, 2, 10):
        assert names(multi_record_search(c, "change request subtly traffic", limit=limit))[0] == "gold"
    assert names(multi_record_search(c, "change request subtly traffic", limit=10)) == ["gold"]


def test_floor_counts_a_word_for_nothing_near_half_the_store(tmp_path, monkeypatch):
    """Three words that 45% of the notes hold together add up to little next
    to the one word a single note holds: those notes do not pad the result.
    (192 of 427 rows: a count the rounding of `_coarse` leaves as it is.)"""
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    monkeypatch.setattr(M, "RECALL_FRACTION", 0.0)
    monkeypatch.setattr(M, "RECALL_DEPTH_MAX", 20)
    rows = [(f"n{i}", ("cedar birch dune " if i < 191 else "") + f"{FILL} item{i}") for i in range(426)]
    c = _client(tmp_path / "m.db", rows + [("gold", "alder cedar birch dune " + FILL)])
    assert C._coarse(192) == 192
    assert names(multi_record_search(c, "alder cedar birch dune", limit=50)) == ["gold"]


def test_drafts_left_out_make_room_for_the_next_rows(tmp_path, shallow):
    """The thirty best matches are drafts. A question about what was approved
    gets the rows behind them, as many as it asked for."""
    rows = [(f"d{i}", f"draft cluster latency zebra item{i}") for i in range(30)]
    rows += [(f"a{i}", f"cluster latency approved {FILL} item{i}") for i in range(400)]
    c = _client(tmp_path / "m.db", rows)
    got = multi_record_search(c, "cluster latency zebra approved", limit=5)
    assert len(got) == 5 and all(k.startswith("a") for k in names(got))
    assert names(multi_record_search(c, "cluster latency zebra approved", limit=2)) == names(got)[:2]
    assert got.verdict.gates.prep_filter >= 30


def test_a_huge_or_negative_limit_is_clamped(tmp_path, shallow, monkeypatch):
    c = _client(tmp_path / "m.db", [(f"fill-{i}", f"cluster latency {FILL} rollback item{i}")
                                    for i in range(400)])
    assert len(multi_record_search(c, "cluster latency rollback", limit=10 ** 9)) == 400
    monkeypatch.setattr(C, "MAX_LIMIT", 130)        # 10,000 released, as for search()
    assert len(multi_record_search(c, "cluster latency rollback", limit=10 ** 9)) == 130
    assert len(c._ranked_ids(["cluster", "latency"], limit=10 ** 9, df={"cluster": 400, "latency": 400})) == 130
    assert list(multi_record_search(c, "cluster latency rollback", limit=-5)) == []
    assert list(c._ranked_ids(["cluster", "latency"], limit=0, df={"cluster": 400, "latency": 400})) == []
