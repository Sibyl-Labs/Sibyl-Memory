"""Naming a record finds it, first (0.12.0 everyday test, 2027-01-01).

A short name ("JY"), a name inside a question, a name written with spaces for
hyphens, and a state or reference document named by its key. The abstentions,
the masked-credential rule and the tenant limit are unchanged.
"""
from __future__ import annotations

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate


def _client(tmp_path, tenant="t1", name="m.db") -> MemoryClient:
    return MemoryClient.local(str(tmp_path / name), tenant_id=tenant,
                              entitlement_gate=NullEntitlementGate())


@pytest.fixture
def c(tmp_path) -> MemoryClient:
    cl = _client(tmp_path)
    cl.set_entity("person", "JY", {"role": "growth lead", "email": "growth@example.com"})
    cl.set_entity("person", "bilbo", {"role": "developer"})
    cl.set_entity("product", "lab-tracker", {"what": "the project board"})
    cl.set_entity("note", "lab-tracker-keep-current", {"rule": "write to the lab tracker at once"})
    cl.set_entity("note", "lgn_not_shared_memory_yet", {"rule": "domain data sets"})
    cl.set_entity("note", "vendor", {"state": "approved last week"})
    cl.set_entity("note", "ok", {"text": "fine"})
    for i in range(5):
        cl.set_entity("note", f"n{i}", {"text": "email the lab about the tracker status and JY, "
                                         "sent to check this contact address"})
    cl.set_state("current-focus", {"task": "launch"})
    cl.set_reference("visual-identity", "fonts and colors")
    return cl


def _first(c, q, **kw):
    res = multi_record_search(c, q, limit=10, **kw)
    return (res[0]["tier"], res[0]["key"], res[0]["match"]) if res else None


@pytest.mark.parametrize("q", [
    "JY", "who is JY", "who is jy", "what's JY's email", "JY email", "what does JY do",
    "JY sent you an email check on this", "email from JY", "JY growth", "JY contact address"])
def test_a_named_person_comes_first(c, q):
    res = multi_record_search(c, q, limit=10)
    assert (res[0]["key"], res[0]["match"]) == ("JY", "name")
    assert res[0]["body"]["role"] == "growth lead"
    assert all("_in" not in h for h in res)


@pytest.mark.parametrize("q,key", [
    ("lab tracker", "lab-tracker"), ("lab_tracker", "lab-tracker"), ("Lab-Tracker", "lab-tracker"),
    ("lgn not shared memory yet", "lgn_not_shared_memory_yet"),
    ("lgn-not-shared-memory-yet", "lgn_not_shared_memory_yet")])
def test_spaces_hyphens_and_underscores_are_one_separator(c, q, key):
    assert _first(c, q) == ("entity", key, "name")


@pytest.mark.parametrize("q,hit", [
    ("current focus", ("state", "current-focus", "name")),
    ("Visual Identity", ("reference", "visual-identity", "name")),
    ("what is our visual identity", ("reference", "visual-identity", "name"))])
def test_documents_are_found_by_their_whole_key(c, q, hit):
    assert _first(c, q) == hit
    assert _first(c, "visual") != hit and _first(c, "focus") != hit     # whole key only


def test_graph_scope_never_returns_a_reference(c):
    res = multi_record_search(c, "visual identity", scope="graph")
    assert all(h["tier"] in ("entity", "state") for h in res)
    assert _first(c, "current focus", scope="graph") == ("state", "current-focus", "name")


@pytest.mark.parametrize("q,key", [
    ("who is bilbo", "bilbo"), ("what is the lab tracker", "lab-tracker"),
    ("status of lab tracker", "lab-tracker")])
def test_a_name_inside_a_question_comes_first(c, q, key):
    assert _first(c, q) == ("entity", key, "name")


def test_negation_keeps_only_a_whole_name(c):
    for q in ("vendor not approved", "what is lgn not shared memory yet"):
        res = multi_record_search(c, q)
        assert res == [] and res.verdict.code.value == "negation_abstain"


def test_ordinary_short_words_name_nothing(c):
    assert multi_record_search(c, "is it ok to go") == []
    assert _first(c, "ok") == ("entity", "ok", "name")      # the whole query still does
    assert multi_record_search(c, "zorblatt quux") == []


def test_odd_input_does_not_crash(c):
    for q in ("", " ", ":", "-", "_ _", "JY\x00", "\ud800", "a" * 5000, "jy " * 400, "😀 JY", "JY:"):
        multi_record_search(c, q)


def test_names_stay_inside_the_tenant(tmp_path, c):
    other = _client(tmp_path, tenant="t2")
    assert other._name_matches("who is JY") == []
    assert other._name_matches("visual identity") == []


def test_a_guess_at_a_masked_key_reads_the_same(tmp_path):
    got = []
    for inner in ("qalphatok", "zgammatok"):
        cl = _client(tmp_path, name=inner + ".db")
        secret = f"bot token xox" f"b-1234567890-{inner}-AbCdEfGhIjKl"
        cl.set_entity("person", "QA", {"role": "tester", "t": secret})
        cl.set_state("ask-ops", {"t": secret})
        cl.set_entity("note", "other", {"t": "ask ops about the tester"})
        out = []
        for q in ("QA qalphatok", "who is QA qalphatok", "ask ops qalphatok", "qalphatok"):
            r = multi_record_search(cl, q)
            out.append(([(h["key"], h["match"]) for h in r], r.verdict.code.value,
                        r.verdict.tokens, r.verdict.explain()))
        assert "qalphatok" not in repr(multi_record_search(cl, "who is QA"))
        assert multi_record_search(cl, "who is QA")[0]["key"] == "QA"
        got.append(out)
    assert got[0] == got[1]


def test_every_name_lookup_uses_an_index(c):
    seen: list[str] = []
    with c._storage.connection() as conn:
        conn.set_trace_callback(seen.append)
        try:
            c._name_matches("what is the status of the lab tracker and JY")
        finally:
            conn.set_trace_callback(None)
        lookups = [s for s in seen if s.lstrip().startswith("SELECT") and " IN (" in s]
        assert len(lookups) >= 6        # whole query and names inside it, three tiers
        for sql in lookups:
            assert "tenant_id = " in sql
            plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
            assert "SEARCH" in plan and "SCAN" not in plan, plan


def test_a_named_record_answers_when_another_word_was_never_saved(tmp_path):
    from sibyl_memory_client import MemoryClient
    from sibyl_memory_client.testing import NullEntitlementGate
    c = MemoryClient.local(tmp_path / "n.db", entitlement_gate=NullEntitlementGate())
    c.set_entity("person", "JY", {"role": "growth"})
    c.set_entity("person", "Bilbo", {"role": "design"})
    for q, name in (("JY phone number", "JY"), ("jy zorblatt", "JY"), ("bilbo phone number", "Bilbo")):
        r = multi_record_search(c, q, limit=5)
        assert [h["key"] for h in r] == [name]
        assert r.verdict.code.value == "ranked_fallback" and r.verdict.tokens
        assert r.verdict.tokens[0] in r.verdict.explain()
    assert list(multi_record_search(c, "phone number", limit=5)) == []
    assert list(multi_record_search(c, "JY not approved", limit=5)) == []
