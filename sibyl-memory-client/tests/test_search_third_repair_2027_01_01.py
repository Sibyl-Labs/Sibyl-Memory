"""Third search repair before 0.12.0 (2027-01-01).

The rank of a prefix hit is its place. search() on a large store decides "few enough rows hold
this word" on the rows that show it. The work of a snippet is bounded."""
import json
import time

import pytest

import sibyl_memory_client.client as C
from sibyl_memory_client import MemoryClient
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.verdicts import VerdictCode

KEY_WORD = "Qz7Rk2Lm9Xp4Vt8Wb3Nc6Hd"                        # made up
TOKEN = "xox" "b-123456789012-hjkwqpzmvt-kkrrwwqqzz"            # made up


def _client(path):
    return MemoryClient.local(str(path), tenant_id="t1", entitlement_gate=NullEntitlementGate(),
                              tier="pro", telemetry=False)


def _notes(c, rows):
    with c._storage.connection() as cn:
        cn.execute("BEGIN")
        for i, (name, text) in enumerate(rows):
            cn.execute("INSERT INTO entities(id,tenant_id,category,name,status,body) "
                       "VALUES(?,?,?,?,'active',?)",
                       (f"bulk-{i}", "t1", "note", name, json.dumps({"text": text})))
        cn.execute("COMMIT")


def names(rows):
    return [h.get("key") or h.get("name") for h in rows]


# --- 2. the rank of a prefix hit ---------------------------------------------

def test_prefix_rank_is_the_place(tmp_path):
    c = _client(tmp_path / "m.db")
    for i in range(60):
        c.set_entity("note", f"n{i}", {"text": f"ordinary note number {i} about the gateway rollout"})
    c.set_entity("service", "payments", {"text": f"stripe credential sk_" f"live_{KEY_WORD} rotate monthly"})
    seen = []
    for guess in ("qz7rk2", "qz7rk9"):                    # a right and a wrong start of the key word
        c.set_entity("probe", "p", {"text": guess})
        got = c.search(guess, limit=5, prefix=True)
        seen.append([(h["key"], h["rank"]) for h in got])
    assert seen[0] == seen[1] == [("p", -1.0)]
    got = c.search("gate", limit=3, prefix=True)
    assert [h["rank"] for h in got] == [-1.0, -0.5, -1.0 / 3]


def test_prefix_order_between_record_types_ignores_hidden_rows(tmp_path):
    c = _client(tmp_path / "m.db")
    for i in range(60):
        c.set_entity("note", f"n{i}", {"text": f"ordinary note number {i} about the gateway rollout"})
        c.set_reference(f"ref{i}", f"ordinary reference number {i} about the gateway rollout")
    c.set_entity("service", "payments", {"text": f"stripe credential sk_" f"live_{KEY_WORD} rotate monthly"})
    for pad in range(6):                                  # the index's scores cross at pad 1
        seen = []
        for guess in ("qz7rk2", "qz7rk9"):
            c.set_entity("probe", "p", {"text": guess + " pad" * pad})
            c.set_reference("probe-ref", guess + " filler words here")
            seen.append([[(h["tier"], h["key"], h["rank"]) for h in c.search(guess, limit=n, prefix=True)]
                         for n in (1, 5)])
        assert seen[0] == seen[1]
        assert seen[0][1] == [("entity", "p", -1.0), ("reference", "probe-ref", -0.5)]


# --- 3. search() on a large store: "within 200 rows" is asked of visible rows --

def test_ranked_fill_counts_visible_rows(tmp_path):
    c = _client(tmp_path / "m.db")
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima".split()
    _notes(c, [(f"r{i}", " ".join(words[(i + j) % 12] for j in range(8)) + f" row{i}")
               for i in range(4300)])
    c.set_reference("victim", f"slack bot credential {TOKEN} for the ops workspace")
    c.set_reference("anchor", "quetzalcoatl anchor note")
    right, wrong = "hjkwqpzmvt", "hjkwqpzmvx"               # a word of the key, and not one
    for g in (right, wrong):
        for i in range(200):
            c.set_reference(f"decoy-{g[-1]}-{i}", f"decoy {g} filler{i}")
    out = []
    for g in (right, wrong):
        for kw in ({}, {"tiers": ("reference",)}):
            got = c.search(f"{g} quetzalcoatl", limit=10, **kw)
            out.append([h["key"].replace(f"decoy-{g[-1]}-", "decoy-") for h in got])
    # rows that tie are ordered by row id, which differs between the two sets
    for got in out:
        assert len(got) == 10 and got[0] == "anchor" and all(k.startswith("decoy-") for k in got[1:])


# --- 6. the work of a snippet -------------------------------------------------

def test_snippet_of_one_long_record_is_bounded(tmp_path):
    c = _client(tmp_path / "m.db")
    for i in range(50):
        c.set_entity("note", f"n{i}", {"text": f"ordinary note {i} about the billing review"})
    log = "\n".join(f"2026-03-13T10:{i % 60:02d}:00Z Maria: gateway rollout step {i} ok"
                    for i in range(8000))
    c.set_reference("deploy-log", log)
    for fn, start in (
            (lambda: c.search("gateway rollout", limit=10),
             "2026-03-13T10:00:00Z Maria: [gateway] [rollout] step 0 ok"),
            (lambda: multi_record_search(c, "gateway rollout 2026-03-13", limit=10),
             "[2026]-03-13T10:00:00Z Maria: [gateway] [rollout] step 0 ok")):
        t = time.perf_counter()
        got = fn()
        assert time.perf_counter() - t < 2.0            # 5 s and more before the bound
        hit = next(h for h in got if h["key"] == "deploy-log")
        assert hit["snippet"].startswith(start)
        assert hit["snippet"].endswith("...") and len(hit["snippet"]) < 1200


def test_snippet_of_an_ordinary_long_record_is_the_index_snippet(tmp_path):
    c = _client(tmp_path / "m.db")
    text = " ".join(f"paragraph {i} talks about budgets vendors and planning." for i in range(150))
    text += " The gateway rollout was approved by Maria. " + text
    assert len(text) > 2 * C._SNIPPET_SHORT_CHARS
    c.set_reference("minutes", text)
    c.set_entity("note", "minutes-note", {"text": text})
    with c._storage.connection() as cn:
        plain = {
            "reference": cn.execute(
                "SELECT snippet(reference_documents_fts, 1, '[', ']', '...', 40) FROM "
                "reference_documents_fts WHERE reference_documents_fts MATCH '\"gateway\" \"rollout\"'"
            ).fetchone()[0],
            "entity": cn.execute(
                "SELECT snippet(entities_fts, 2, '[', ']', '...', 40) FROM entities_fts "
                "WHERE entities_fts MATCH '\"gateway\" \"rollout\"'").fetchone()[0]}
    got = c.search("gateway rollout", limit=5)
    assert {h["tier"]: h["snippet"] for h in got} == plain
    assert "[gateway] [rollout]" in plain["reference"]
    got = multi_record_search(c, "gateway rollout Maria", limit=5)
    assert all("[gateway] [rollout]" in h["snippet"] for h in got) and len(got) == 2


def test_cut_snippet_form():
    o, x = C._MARK_OPEN, C._MARK_CLOSE
    marked = "lead in words " * 40 + f"then {o}gateway{x} {o}rollout{x} " + "tail word " * 200
    s = C._cut_snippet(marked)
    assert s.startswith("...") and s.endswith("...") and "[gateway] [rollout]" in s
    assert o not in s and x not in s and len(s.split(" ")) <= C.SNIPPET_TOKENS + 2
    assert C._cut_snippet(f"{o}gateway{x} ok") == "[gateway] ok"


# --- a record with a masked key is found by its visible words like one without ---

API_KEY = "sk-" "ant-api03-Qz7Rk2Lm9Xp4Vt8Wb3Nc6HdAa11Bb22Cc33"      # made up


def _large(tmp_path):
    import random
    r = random.Random(1)
    words = "server backup alpha bravo delta echo golf hotel".split()
    c = _client(tmp_path / "m.db")
    _notes(c, [(f"x{i}", " ".join(r.choices(words, k=6))) for i in range(4500)])
    return c


def test_large_store_folded_word_duplicate_and_inflected_word(tmp_path):
    c = _large(tmp_path)
    # a visible word with a folded letter, in a record that also holds a key
    c.set_entity("note", "gold", {"t": f"hasło server zmienione wczoraj klucz {API_KEY}"})
    assert names(c.search("hasło server backup", limit=5))[0] == "gold"
    assert names(multi_record_search(c, "hasło server", limit=5))[0] == "gold"
    assert names(multi_record_search(c, "hasło server backup", limit=5))[0] == "gold"
    # a record whose name holds a key comes back once
    c.set_entity("note", "deploy sk_" "live_aB3dE5fG7hJ9kL1mN2pQ4rS6", {"t": "rotation of things"})
    got = names(c.search("deploy rotation", limit=5))
    assert len(got) == 1 and got[0].startswith("deploy [redacted")
    # a word only the part-word index knows still fills free places
    for name, text in (("kow", "Kowalski signed"), ("f1", "faktura one"), ("f2", "faktura two")):
        c.set_entity("note", name, {"t": text})
    assert names(c.search("Kowalskiego faktura", limit=5)) == ["f1", "f2", "kow"]
    # and so does another form of a word one record holds as typed
    c.set_entity("note", "typed", {"t": "Nowakowskiego umowa"})
    c.set_entity("note", "other", {"t": "Nowakowskiemu umowa"})
    assert names(c.search("Nowakowskiego umowa", limit=5)) == ["typed", "other"]
    # an unknown record type is named, as on a small store
    for tiers in (("entity", "notes"), "entity"):
        with pytest.raises(ValueError, match="unknown tiers"):
            c.search("server backup", tiers=tiers)


def test_large_store_fill_keeps_what_the_usual_path_finds(tmp_path):
    c = _client(tmp_path / "m.db")
    _notes(c, [(f"n{i}", f"notatka {i}") for i in range(4200)] + [(f"s{i}", f"service item {i}") for i in range(300)]
           + [(f"z{i}", "zephyr " + "filler text " * 50) for i in range(30)])
    # other forms of a word, when the words stand in different records
    c.set_entity("note", "a1", {"t": "Kowalskiego umowa najmu"})
    c.set_entity("note", "b1", {"t": "Kowalski service zalegla"})
    assert names(c.search("service Kowalskiego", limit=20))[:2] == ["a1", "b1"]
    # a word a record shows only inside another word: the common word still answers
    c.set_entity("note", "k1", {"t": "redeployment sk-" "ant-api03-deploy-" + "Ab3dEf7h" * 10})
    assert len(c.search("deploy service", limit=20)) == 20
    # the journal keeps to its quarter
    for i in range(40):
        c.write_event(evaluated=f"zephyr {i}")
    got = c.search("zephyr service", limit=20)
    assert len(got) == 20 and sum(h["tier"] == "journal" for h in got) == 5


def test_hidden_journal_event_takes_no_place_in_a_prefix_search(tmp_path):
    for word in ("zebra", "zebrb"):
        c = _client(tmp_path / f"{word}.db")
        c.write_event(evaluated=f"ghp_{word}" + "A1b2C3d4" * 3 + "A1b2C3d")      # made up
        for i in range(10):
            c.write_event(evaluated=f"zebra {i} " + "long filler words " * 60)
        assert len(c.search("zebra", prefix=True, limit=4, tiers=("journal",))) == 1
