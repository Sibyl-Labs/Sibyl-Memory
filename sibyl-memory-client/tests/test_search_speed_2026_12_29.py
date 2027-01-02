"""Search speed on large stores (2026-12-29): each stored row is judged once
per search, and the masker runs only on rows one of its own rules matches.
Neither may change a result."""
from __future__ import annotations

import random
import string

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client import client as C
from sibyl_memory_client import multi_record as M
from sibyl_memory_client import redact as R
from sibyl_memory_client.testing import NullEntitlementGate


def _obj(rng):
    al = string.ascii_letters + string.digits

    def r(n, a=al):
        return "".join(rng.choice(a) for _ in range(n))
    keys = [lambda: "sk-ant-" + r(rng.randint(15, 30)), lambda: "sk-proj-" + r(rng.randint(15, 25)),
            lambda: "sk-" + r(rng.randint(28, 36)), lambda: "AKIA" + r(16, string.ascii_uppercase),
            lambda: "ghp_" + r(rng.randint(28, 38)), lambda: "github_pat_" + r(rng.randint(5, 25)),
            lambda: "glpat-" + r(rng.randint(5, 22)), lambda: "npm_" + r(rng.randint(28, 38)),
            lambda: "hf_" + r(rng.randint(28, 33)),
            lambda: "xoxb-" + rng.choice(["123456789", "\u0663\u0664\u0665\u0666\u0667\u0668"]) + "-" + r(20),
            lambda: "sk_live_" + r(rng.randint(14, 18)), lambda: "whsec_" + r(rng.randint(22, 26)),
            lambda: "AIza" + r(rng.randint(20, 36)), lambda: "eyJ" + r(12) + ".eyJ" + r(12) + "." + r(12),
            lambda: rng.choice(["Authorization", "author\u0131zation"]) + ": Bearer " + r(rng.randint(15, 25)),
            lambda: (rng.choice(["private", "secret", "priv", "\u017fecret", "pr\u0131vate"]) + rng.choice(" _-")
                     + rng.choice(["key", "\u212aey"]) + rng.choice([": ", "=", " "])
                     + r(rng.choice([15, 16, 40, 63, 64]), "0123456789abcdef")),
            lambda: "-----BEGIN PRIVATE KEY-----\n" + r(40), lambda: "[redacted:openai]"]
    words = ["task", "risk", "secret", "key", "private", "bearer", "live", "\u00e9", "\u0142", "\u2026", "\\u00e9", "\x00"]

    def text():
        out = ""
        for _ in range(rng.randint(1, 5)):
            s = rng.choice(keys)() if rng.random() < .4 else rng.choice(words)
            s = rng.choice([str, str, str.lower, str.upper,
                            lambda x: x.replace("-", " ").replace("_", " ")])(s)
            out += s + rng.choice([" ", " ", "\n", "-", "_", "", "\u00e9", '"'])
        return out
    return {"tier": "entity", "key": text(), "category": "n", "_rid": 1, "ts": "t", "body": rng.choice([
        text, lambda: {"text": text(), "n": 3}, lambda: {rng.choice(["private_key", "a"]): text()},
        lambda: [text(), None, {"x": text()}]])()}


def test_may_mask_never_misses_what_the_masker_masks():
    rng = random.Random(29)
    masked = clean = 0
    for _ in range(20000):
        o = _obj(rng)
        if R.mask_counts(o)[1]:
            masked += 1
            assert R.may_mask(o), repr(o)[:300]
        elif not R.may_mask(o):
            clean += 1
    assert masked > 5000 and clean > 1000     # it also says no, or it is no use


def test_shortcut_forms_stay_tied_to_their_rules():
    """An override applies only while its rule's pattern is unchanged, and the
    byte form of the canonical text is safe only for ASCII classes."""
    exact = {rx.pattern for _k, rx, _g, _h in R.PATTERNS}
    canon = {rx.pattern for _k, rx, _h in R.CANON_PATTERNS}
    assert set(R._NEED_EXACT) <= exact and set(R._NEED_CANON) <= canon
    for p in canon - set(R._NEED_CANON):
        assert not any(c in p for c in (r"\d", r"\w", r"\s", r"\W", r"\S", r"\D", "[^", "(?!", "(?<!")), p


@pytest.fixture
def store(tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1",
                           entitlement_gate=NullEntitlementGate(), tier="pro")
    for i in range(60):
        c.set_entity("note", f"task-{i}", {"text": f"relay station task {i} for the wallet"})
    for i in range(12):
        c.set_entity("ops", f"key-{i}", {"text": f"relay station ghp_{'aB3dE6gH9' * 4}{i:02d} wallet"})
    return c


def test_a_stored_row_is_read_once_per_search(store, monkeypatch):
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    monkeypatch.setattr(M, "RECALL_DEPTH_MAX", 20)
    real, read = C.MemoryClient._flagged_rows, []
    monkeypatch.setattr(C.MemoryClient, "_flagged_rows", lambda self, conn, tier, rids: (
        read.extend((tier, r) for r in rids), real(self, conn, tier, rids))[1])
    M.multi_record_search(store, "relay station task wallet", limit=5)
    assert read and len(read) == len(set(read))
    first = len(read)
    M.multi_record_search(store, "relay station task wallet", limit=5)
    # No text is kept between searches. A row the masker left alone ("task" is
    # a hint word, nothing more) is remembered as such until it changes, so
    # the second search reads again only the rows that hold a key.
    with store._storage.connection() as conn:
        keys = {r[0] for r in conn.execute("SELECT rowid FROM entities WHERE category = 'ops'")}
    assert {rid for _tier, rid in read[first:]} <= keys
    del read[:]
    for _turn in range(2):
        M.multi_record_search(store, "relay station wallet", limit=5)
    assert {rid for _tier, rid in read} == keys and len(read) == 2 * len(keys)


def test_a_refill_does_not_count_again(store, monkeypatch):
    monkeypatch.setenv("SIBYL_MEMORY_RANKED_ORDER", "0")    # the per-word path
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    monkeypatch.setattr(M, "RECALL_DEPTH_MAX", 20)
    real, n = C.MemoryClient._tier_count, []
    monkeypatch.setattr(C.MemoryClient, "_tier_count",
                        lambda self, *a: (n.append(a[1:]), real(self, *a))[1])
    M.multi_record_search(store, "relay station task", limit=5)
    assert len(n) == len(set(n)) == 3


# ---- a document that holds a key is found by the words it shows -------------

KEY = "ghp_" + "A1b2C3d4" * 4 + "Zz9y"


def _all(c, q):
    return {"multi": M.multi_record_search(c, q), "search": c.search(q)}


@pytest.fixture
def ops(tmp_path):
    c = MemoryClient.local(tmp_path / "k.db", tenant_id="t1",
                           entitlement_gate=NullEntitlementGate(), tier="pro")
    c.set_entity("ops", "bot", {"text": f"kestrel deploy bot runs nightly with {KEY} at the café"})
    c.set_reference("runbook", f"line one\nkestrel setup steps\ntoken {KEY}")
    for i in range(15):
        c.set_entity("note", f"n{i}", {"text": f"ordinary note {i} about gardens and rotation"})
    return c


def test_a_word_the_document_lacks_no_longer_hides_it(ops):
    """'rotation' is in the store, not in the key document: 0.11.0 returned
    nothing for the key document here."""
    for name, rows in _all(ops, "kestrel deploy bot nightly rotation").items():
        hit = [r for r in rows if r["key"] == "bot"]
        assert hit, name
        assert KEY not in str(rows) and "[redacted:github:" in str(hit) and hit[0]["snippet"] is None


def test_inflected_and_accented_words_count_as_shown(ops):
    for q in ("kestrel deploys", "kestrel cafe", "kestrel step"):
        for name, rows in _all(ops, q).items():
            assert {r["key"] for r in rows} & {"bot", "runbook"}, (q, name)


def test_a_piece_of_the_key_is_worth_nothing(ops):
    """Beside words the document shows, a true piece answers like a wrong one."""
    piece, wrong = KEY[4:16], "A9x9X9x9X9x9"
    for q in ("{}", "kestrel {}", "kestrel deploy bot {}", "{} rotation"):
        true, false = _all(ops, q.format(piece)), _all(ops, q.format(wrong))
        for name in true:
            a, b = true[name], false[name]
            assert [(r["tier"], r["key"], r["rank"]) for r in a] == [(r["tier"], r["key"], r["rank"]) for r in b]
            va, vb = ({k: v for k, v in x.verdict.as_dict().items() if k != "links_ms"} for x in (a, b))
            assert str(va).replace(piece.lower(), "<t>") == str(vb).replace(wrong.lower(), "<t>")


def test_a_broken_character_beside_a_key_does_not_break_search(ops):
    """A lone surrogate, only reachable by a raw SQL write."""
    with ops._storage.connection() as conn:
        conn.execute("UPDATE entities SET body=? WHERE name='bot'",
                     ('{"text":"kestrel deploy bot ' + KEY + ' \\ud800 tail"}',))
    for name, rows in _all(ops, "kestrel deploys").items():
        assert "bot" in {r["key"] for r in rows}, name
    assert not ops.search(KEY[4:16]) and not ops.search_entities("deploy " + KEY[4:16])


@pytest.mark.parametrize("copies", [1, 4, 9, 40, 300])
def test_copies_of_a_key_take_no_result_slot(tmp_path, copies):
    """One key in many rows: a true piece must not push out the row that shows
    the same text, in any search."""
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1",
                           entitlement_gate=NullEntitlementGate(), tier="pro")
    pem = "-----BEGIN PRIVATE KEY-----\n{} MIIE" + "Kq" * 20 + "\n-----END PRIVATE KEY-----"
    for i in range(copies):
        c.set_entity("w", f"k{i}", {"text": pem.format("zebrafinch")})
    c.set_entity("n", "whole", {"text": "one zebrafinch " + "and some longer filler text " * 9})
    c.set_entity("n", "part", {"text": "xxebrafincyy " + "and some longer filler text " * 9})
    for q, want in (("zebrafinch", "whole"), ("ebrafinc", "part")):
        for name, f in (("multi", lambda: M.multi_record_search(c, q, limit=1)),
                        ("search", lambda: c.search(q, limit=1)),
                        ("entities", lambda: c.search_entities(q, limit=1))):
            # search_entities matches whole words only: no substring index there
            expect = [] if (name, want) == ("entities", "part") else [want]
            assert [r.get("key") or r.get("name") for r in f()] == expect, (name, q)
