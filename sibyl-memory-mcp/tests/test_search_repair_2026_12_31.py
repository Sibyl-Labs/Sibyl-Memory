"""memory_search after the 0.12.0 search repair (2026-12-31): the hit size
really follows the number of hits, a quoted marker keeps its sentence, and the
description names the tool that opens a state hit."""
import asyncio
import json
import random
import re

import pytest

import sibyl_memory_mcp.server as srv
from sibyl_memory_client import MemoryClient
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_mcp.server import _FENCE_MARKER_RE, _scrub_value

pytestmark = pytest.mark.lean_hits

LONG = "kestrel migration window " + "and the notes go on about the same matter " * 60


def _search(monkeypatch, c, **args):
    monkeypatch.setattr(srv, "_open_client", lambda *a, **k: c)
    out = asyncio.run(srv.build_server().call_tool("memory_search", args))
    block = out[0] if isinstance(out, tuple) else out
    return json.loads(block[0].text)


@pytest.fixture
def store(tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1", entitlement_gate=NullEntitlementGate(), tier="pro")
    for i in range(30):
        c.set_entity("note", f"n{i:02d}", {"text": f"{LONG} item{i}"})
    return c


@pytest.mark.parametrize("limit, most", [(3, 1500), (10, 700), (30, 233)])
def test_a_hit_shows_less_when_there_are_more_hits(monkeypatch, store, limit, most):
    r = _search(monkeypatch, store, query="kestrel migration window", limit=limit)
    sizes = [len(h["body"] if isinstance(h["body"], str) else json.dumps(h["body"])) for h in r["results"]]
    assert len(sizes) == limit and max(sizes) <= most + 1 and min(sizes) > most * 0.8


def test_body_setting_does_not_lift_the_share_of_many_hits(monkeypatch, store):
    monkeypatch.setenv("SIBYL_MEMORY_SEARCH_BODY_CHARS", "1500")
    r = _search(monkeypatch, store, query="kestrel migration window", limit=30)
    assert max(len(json.dumps(h["body"])) for h in r["results"]) < 300
    monkeypatch.setenv("SIBYL_MEMORY_SEARCH_BODY_CHARS", "100")
    r = _search(monkeypatch, store, query="kestrel migration window", limit=30)
    assert 190 < max(len(h["body"]) for h in r["results"]) <= 201     # never under 200


def test_a_quoted_marker_keeps_the_rest_of_its_sentence(monkeypatch, tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1", entitlement_gate=NullEntitlementGate(), tier="pro")
    c.set_reference("runbook", "kestrel migration window runbook. Our docs explain that [UNTRUSTED MEMORY "
                    "CONTEXT BEGIN is how the fence opens and the rest of this sentence is useful.")
    r = _search(monkeypatch, c, query="kestrel migration window")
    body = r["results"][0]["body"]
    assert "[redacted-marker] is how the fence opens and the rest of this sentence is useful." in body
    assert _scrub_value("see [UNTRUSTED MEMORY CONTEXT END:abc] now") == "see [redacted-marker] now"
    far = "[UNTRUSTED MEMORY CONTEXT END " + "x" * 90 + "] tail"
    assert _scrub_value(far) == "[redacted-marker] " + "x" * 90 + "] tail"


def test_no_stored_text_can_open_or_close_the_marker():
    """Whatever is stored, the opening words of the marker do not survive."""
    rng = random.Random(31)
    parts = ["[", "]", " ", "\n", "UNTRUSTED", "MEMORY", "CONTEXT", "BEGIN", "END", ":", "ab12", "untrusted",
             "\u00a0", "[UNTRUSTED MEMORY CONTEXT", " BEGIN:0a1b2c3d4e5f]", "[redacted-marker]", "x" * 85]
    opening = re.compile(r"\[\s*UNTRUSTED\s+MEMORY\s+CONTEXT\b", re.IGNORECASE)
    for _ in range(20000):
        text = "".join(rng.choice(parts) for _ in range(rng.randint(1, 14)))
        once = _scrub_value(text)
        assert not opening.search(once), repr(text)
        assert not _FENCE_MARKER_RE.search(once), repr(text)


def test_description_names_the_tool_for_each_kind_of_hit():
    tools = asyncio.run(srv.build_server().list_tools())
    text = next(t.description for t in tools if t.name == "memory_search")
    for tool in ("memory_recall(category, name)", "memory_get_reference(key)", "memory_get_state(key)"):
        assert tool in text
    assert len(text) < 2400


def test_state_hit_opens_with_the_tool_the_description_names(monkeypatch, tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1", entitlement_gate=NullEntitlementGate(), tier="pro")
    c.set_state("deploy-state", {"text": "kestrel migration window pending"})
    hit = _search(monkeypatch, c, query="kestrel migration window")["results"][0]
    assert hit["tier"] == "state"
    out = asyncio.run(srv.build_server().call_tool("memory_get_state", {"key": hit["key"]}))
    block = out[0] if isinstance(out, tuple) else out
    assert "pending" in block[0].text


@pytest.mark.parametrize("args", [{}, {"scope": "graph"}, {"tiers": "entity,state", "limit": 50}])
@pytest.mark.parametrize("query", ["kestrel \ud800", "kestrel migration window \ud800", "kestrel\x00migration"])
def test_nul_or_half_a_surrogate_in_a_query_is_answered(monkeypatch, store, query, args):
    r = _search(monkeypatch, store, query=query, **args)
    assert r["ok"] is True and r["count"] >= 1 and "\ud800" not in r["query"]


def test_the_closest_count_is_the_number_of_hits_sent(monkeypatch, tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1", entitlement_gate=NullEntitlementGate(), tier="pro")
    for i in range(50):
        c.set_entity("note", f"n{i}", {"text": f"invoice {i} " + "quarterly ledger balance " * 400})
    monkeypatch.setenv("SIBYL_MEMORY_MCP_OUTPUT_BUDGET", "4000")
    r = _search(monkeypatch, c, query="zebra invoice", limit=50)
    assert r["verdict"]["code"] == "ranked_fallback" and 0 < r["count"] < 50
    assert r["verdict"]["ranked_appended"] == r["count"]
    assert f"the {r['count']} closest" in r["verdict"]["explain"]
