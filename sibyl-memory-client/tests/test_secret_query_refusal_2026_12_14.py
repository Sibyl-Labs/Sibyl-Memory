"""Fix round 3 (2026-12-14): a secret-shaped query is refused with one short
reason, identical on search, search_entities and multi_record_search, and it
is not mistaken for a query with no searchable terms."""
from __future__ import annotations

from sibyl_memory_client import MemoryClient
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.verdicts import REFUSED_SECRET, REFUSED_SECRET_TEXT, refine_zero

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def test_three_surfaces_refuse_with_the_same_line(tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(),
                           telemetry=False)
    try:
        c.set_entity("note", "a", {"text": "hello world"})
        outs = [c.search(SECRET), c.search_entities(SECRET), multi_record_search(c, SECRET)]
        for r in outs:
            assert list(r) == []
            d = r.verdict.as_dict()
            assert d["refused"] == REFUSED_SECRET
            assert d["explain"] == REFUSED_SECRET_TEXT
            assert "searchable" not in d["explain"]
        assert len(REFUSED_SECRET_TEXT) <= 80
        # An ordinary stopword-only query keeps its own reason and no refusal key.
        plain = c.search_entities("the")
        assert "refused" not in plain.verdict.as_dict()
    finally:
        c.storage.close()


def test_refusal_is_not_relabelled_as_an_empty_store(tmp_path):
    c = MemoryClient.local(tmp_path / "e.db", entitlement_gate=NullEntitlementGate(),
                           telemetry=False)
    try:
        r = refine_zero(c, c.search_entities(SECRET))
        assert r.verdict.explain() == REFUSED_SECRET_TEXT
    finally:
        c.storage.close()
