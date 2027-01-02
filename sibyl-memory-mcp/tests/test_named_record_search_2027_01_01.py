"""memory_search finds the record a query names and shows what it is
(0.12.0 everyday test, 2027-01-01)."""
from __future__ import annotations

import asyncio
import json

import pytest
from mcp.types import CallToolRequest

import sibyl_memory_mcp.server as server

pytestmark = pytest.mark.lean_hits      # the default hit shape


def _search(**args):
    h = server.build_server()._mcp_server.request_handlers[CallToolRequest]
    res = asyncio.run(h(CallToolRequest(method="tools/call",
                                        params={"name": "memory_search", "arguments": args})))
    text = res.root.content[0].text
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


@pytest.fixture
def store(monkeypatch, entitled_test_home):
    monkeypatch.setenv("SIBYL_MEMORY_TELEMETRY", "0")
    c = server._open_client()
    # the role sits after 1,500 characters of other fields
    c.set_entity("people", "jy", {"handle": "JY", "notes": "mailbox history " * 120,
                                  "role": "growth lead", "scope": "partner calls " * 200})
    for i in range(12):
        c.set_entity("note", f"n{i}", {"text": "an email about the growth call with JY"})
    return c


@pytest.mark.parametrize("q", ["JY", "who is JY", "who is jy", "what's JY's email", "JY email",
                               "what does JY do", "email from JY"])
def test_named_person_first_and_role_in_the_response(store, q):
    out = _search(query=q)
    first = out["results"][0]
    assert (first["name"], first["match"]) == ("jy", "name")
    assert "growth lead" in json.dumps(first["body"])
    assert first["truncated"] and first["chars"] > 4_000
    assert len(json.dumps(first["body"])) <= 1_700


def test_two_letters_stay_refused_on_the_raw_path(store):
    out = _search(query="JY", tiers="entity")
    assert out["count"] == 0 and out["verdict"]["code"] == "no_match"
    assert _search(query="")["count"] == 0


def test_a_short_named_record_is_sent_whole(store):
    store.set_entity("people", "bo", {"role": "designer"})
    assert _search(query="who is bo")["results"][0]["body"] == {"role": "designer"}


def test_cap_fields_with_more_fields_than_room():
    body, cut = server._cap_fields({f"field{i}": "x" * 50 for i in range(400)}, 1_500)
    assert cut and isinstance(body, str) and len(body) <= 1_501


def test_description_stays_short():
    tools = asyncio.run(server.build_server().list_tools())
    assert len(next(t.description for t in tools if t.name == "memory_search")) < 2_400
