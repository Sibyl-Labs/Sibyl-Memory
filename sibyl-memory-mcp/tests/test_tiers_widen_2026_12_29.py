"""memory_search with `tiers` that hold nothing answers from every tier and says so."""
import asyncio
import json

import pytest

import sibyl_memory_mcp.server as srv
from sibyl_memory_client import MemoryClient
from sibyl_memory_client.testing import NullEntitlementGate

pytestmark = pytest.mark.lean_hits


def _call(monkeypatch, tmp_path, **args):
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1", entitlement_gate=NullEntitlementGate(), tier="pro")
    c.set_entity("note", "gold", {"text": "cluster rollback plan"})
    monkeypatch.setattr(srv, "_open_client", lambda *a, **k: c)
    out = asyncio.run(srv.build_server().call_tool("memory_search", args))
    block = out[0] if isinstance(out, tuple) else out
    return json.loads(block[0].text)


def test_empty_tier_widens_with_a_note(monkeypatch, tmp_path):
    r = _call(monkeypatch, tmp_path, query="cluster rollback", tiers="reference")
    assert [h["name"] for h in r["results"]] == ["gold"]
    assert "all tiers" in r["note"]


def test_no_note_when_the_tier_answers_or_nothing_does(monkeypatch, tmp_path):
    assert "note" not in _call(monkeypatch, tmp_path, query="cluster rollback", tiers="entity")
    r = _call(monkeypatch, tmp_path, query="zorbulate", tiers="reference")
    assert r["count"] == 0 and "note" not in r
