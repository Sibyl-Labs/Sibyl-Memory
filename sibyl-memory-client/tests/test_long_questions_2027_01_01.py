"""A long question that would come back empty gets the closest records, marked as such."""
import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client.multi_record import multi_record_search as search
from sibyl_memory_client.testing import NullEntitlementGate

GOLD = "Router rollout notes: the staged rollout of the office router allows guest devices on Friday"


def _store(path, n=60):
    c = MemoryClient.local(str(path), entitlement_gate=NullEntitlementGate(), telemetry=False)
    c.set_entity("note", "gold", {"t": GOLD})
    for i in range(n):
        c.set_entity("note", f"n{i}", {"t": f"weekly meeting summary {i} budget hiring travel"})
    return c


LONG = "which setting during the staged rollout allows guest devices on the office router {}"


@pytest.mark.parametrize("extra", ["permanently", "not", "hiring budget travel summary meeting weekly"])
def test_long_question_gets_the_closest_record_first(tmp_path, extra):
    r = search(_store(tmp_path / "m.db"), LONG.format(extra), limit=5)
    assert r and r[0]["key"] == "gold"


def test_the_verdict_says_closest_and_names_the_missing_word(tmp_path):
    r = search(_store(tmp_path / "m.db"), LONG.format("permanently"), limit=5)
    d = r.verdict.as_dict()
    assert d["code"] == "ranked_fallback" and "'permanently'" in d["explain"]
    assert all(h["match"] == "ranked" for h in r)


def test_short_question_with_a_missing_word_gets_the_closest_records(tmp_path):
    c = _store(tmp_path / "m.db")
    for q, missing in (("router rollout permanently", "permanently"), ("rollout zebulon", "zebulon")):
        r = search(c, q, limit=5)
        assert r and all(h["match"] == "ranked" for h in r)
        assert r.verdict.code.value == "ranked_fallback" and r.verdict.tokens == [missing]
        assert "ask for more context" in r.verdict.explain()


def test_a_word_or_phrase_nobody_saved_still_finds_nothing(tmp_path):
    c = _store(tmp_path / "m.db")
    for q in ("zebulon", "zebulon quandrix", "router zebulon quandrix"):
        r = search(c, q, limit=5)
        assert list(r) == [] and r.verdict.code.value == "abstained_on"


def test_question_mostly_about_things_not_in_the_store_is_refused(tmp_path):
    q = "router volcano lighthouse penguin orchestra saxophone glacier"
    assert list(search(_store(tmp_path / "m.db"), q, limit=5)) == []


def test_off_switch(tmp_path, refuse_long_questions):
    assert list(search(_store(tmp_path / "m.db"), LONG.format("permanently"), limit=5)) == []


def test_a_draft_does_not_answer_a_question_about_the_final_version(tmp_path):
    c = _store(tmp_path / "m.db")
    c.set_entity("note", "draft", {"t": "draft prepared " + GOLD})
    r = search(c, "was the staged rollout of the office router guest devices finally approved permanently", limit=5)
    assert "draft" not in [h["key"] for h in r]


@pytest.mark.parametrize("copies", [1, 4])
def test_a_guessed_word_of_a_masked_key_changes_nothing(tmp_path, copies):
    got = []
    for word in ("zebrawood", "quagmires"):
        c = _store(tmp_path / f"{word}.db")
        for i in range(copies):
            c.set_entity("note", f"k{i}", {"t": f"office router sk-ant-api03-{word}-" + "Ab3dEf7h" * 10})   # made up
        r = search(c, LONG.format("zebrawood"), limit=10)
        d = r.verdict.as_dict()
        d.pop("links_ms")
        got.append(([(h["key"], h.get("rank")) for h in r], d))
    assert got[0] == got[1] and got[0][0]


def test_a_draft_does_not_answer_when_the_question_says_final(tmp_path):
    c = _store(tmp_path / "m.db", n=5)
    c.set_entity("note", "draft", {"t": "DRAFT vendor contract price, Berlin summer lease: 40k"})
    r = search(c, "final vendor contract price for Berlin summer lease zebulon", limit=5)
    assert "draft" not in [h["key"] for h in r]


def test_a_query_that_is_an_entity_name_answers_as_before(tmp_path, monkeypatch):
    name = "Customers Not Migrated Before March Billing Platform Cutover"
    c = _store(tmp_path / "m.db", n=5)
    c.set_entity("project", name, {"t": "on hold"})
    c.set_entity("note", "other", {"t": "customers migrated before march to the billing platform at cutover"})
    for limit in (1, 5):
        r = search(c, name, limit=limit)
        assert [h["key"] for h in r] == [name] and r.verdict.code.value == "ok"


def test_a_draft_named_in_part_does_not_come_back(tmp_path):
    c = _store(tmp_path / "m.db", n=5)
    c.set_entity("note", "Berlin vendor budget not approved by finance committee yet", {"status": "draft"})
    c.set_entity("note", "b", {"t": "Berlin vendor budget approved by finance committee"})
    r = search(c, "Berlin vendor budget not approved by finance committee", limit=5)
    assert [h["key"] for h in r] == ["b"]
    assert "'not' was ignored" in r.verdict.explain() and r.verdict.dropped_function == ["not"]


def test_the_verdict_names_only_words_nothing_in_scope_holds(tmp_path):
    c = _store(tmp_path / "m.db", n=5)
    c.set_entity("note", "k", {"t": "Berlin vendor contract price summer lease redeployment"})
    c.write_event(evaluated="zebulon called")
    d = {}
    r = search(c, "not Berlin vendor contract price summer lease zebulon deployment", limit=5, scope="graph", diagnostics=d)
    assert r[0]["key"] == "k" and "no entity or state record holds 'zebulon'" in r.verdict.explain()
    assert r.verdict.tokens == ["zebulon"] and d["negation_dropped"] == ["not"]


def test_a_negation_cut_by_the_word_cap_is_still_named(tmp_path):
    c = _store(tmp_path / "m.db", n=5)
    words = [f"topicword{chr(97 + i)}" for i in range(25)]
    c.set_entity("note", "k", {"t": "contract approved " + " ".join(words)})
    r = search(c, "contract not approved " + " ".join(words) + " zebulonlongestword", limit=5)
    assert r[0]["key"] == "k" and "'not' was ignored" in r.verdict.explain()


def test_a_draft_does_not_push_the_final_record_out(tmp_path):
    c = _store(tmp_path / "m.db", n=100)
    c.set_entity("note", "b", {"t": "Northwind contract signed"})
    for i in range(6):
        c.set_entity("note", f"w{i}", {"t": "vendor renewal pricing terms agreed".split()[i % 5] + " only"})
    q = "final northwind vendor contract renewal pricing terms agreed zebra"
    before = [h["key"] for h in search(c, q, limit=30)]
    c.set_entity("note", "a", {"t": "Draft: Northwind vendor contract renewal pricing terms agreed"})
    for limit in (1, 5, 30):
        assert [h["key"] for h in search(c, q, limit=limit)][:1] == ["b"]
        assert "a" not in [h["key"] for h in search(c, q, limit=limit)]
    assert before[0] == "b"


def test_many_drafts_do_not_switch_the_closest_records_off(tmp_path):
    c = _store(tmp_path / "m.db", n=5)
    q = "which vendor contract renewal terms were approved quarterly budget meeting"
    for i, t in enumerate(("vendor contract renewal", "quarterly budget meeting", "approved")):
        c.set_entity("note", f"real{i}", {"t": t})
    for i in range(9):
        c.set_entity("note", f"draft{i}", {"t": "DRAFT terms vendor contract", "status": "draft"})
    keys = [h["key"] for h in search(c, q, limit=10)]
    assert keys and not [k for k in keys if k.startswith("draft")]


def test_a_negated_question_a_record_answers_is_not_called_unmatched(tmp_path):
    c = _store(tmp_path / "m.db", n=5)
    c.set_entity("note", "k", {"t": "The vendor contract renewal did not pass legal review"})
    r = search(c, "why did the vendor contract renewal not pass legal review", limit=5)
    assert r[0]["key"] == "k" and "No record" not in r.verdict.explain()


def test_a_short_negated_query_is_not_answered_with_the_opposite(tmp_path):
    c = _store(tmp_path / "m.db")
    c.set_entity("deal", "berlin", {"t": "vendor contract approved"})
    for q in ("vendor not approved", "vendor contract not approved zebulon"):
        assert list(search(c, q, limit=5)) == []


def test_a_name_with_an_unknown_word_finds_the_record(tmp_path):
    c = _store(tmp_path / "m.db")
    c.set_entity("person", "Maya Patel", {"role": "lead"})
    r = search(c, "maya patel zqxvwyk", limit=5)
    assert r[0]["key"] == "Maya Patel" and r.verdict.tokens == ["zqxvwyk"]


def test_contractions_and_never_count_as_negations(tmp_path):
    c = _store(tmp_path / "m.db")
    c.set_entity("deal", "acme", {"t": "Acme invoice approved by the finance committee for the spring lease"})
    for w in ("wasn't", "wasn\u2019t", "never"):
        assert list(search(c, f"Acme invoice {w} approved", limit=5)) == []
        r = search(c, f"Acme invoice {w} approved finance committee spring lease zebulon", limit=5)
        assert r[0]["key"] == "acme" and "may say the opposite" in r.verdict.explain()


def test_a_draft_does_not_answer_a_question_about_the_signed_one(tmp_path):
    c = _store(tmp_path / "m.db")
    c.set_entity("deal", "acme", {"t": "Draft Acme contract"})
    for w in ("signed", "approved"):
        r = search(c, f"{w} Acme contract", limit=5)
        assert list(r) == [] and "no record that can be shown" in r.verdict.explain()


def test_signed_as_a_detail_of_a_long_question_keeps_the_draft(tmp_path):
    c = _store(tmp_path / "m.db")
    c.set_entity("mail", "pilot", {"t": "retail pilot sandbox acceptance examples deletion attestation staging deadline, draft attached"})
    r = search(c, "retail pilot sandbox acceptance examples with a signed deletion attestation "
                  "afterward, what was the staging deadline", limit=5)
    assert r[0]["key"] == "pilot" and "afterward" in r.verdict.tokens
