"""R1 sweep rows 16 to 20, R2 and R14 over MCP (2026-12-08).

A legacy store holds every R4 sample verbatim; every MCP read tool returns it
masked (the server has no masking code: the client's read gate does it).
Whole-key queries find nothing; fragments of a masked key get the same
verdict as a string that occurs nowhere (Anvil N2); the Anvil N1 substring
scenario returns no fragment; write tools add the secret-manager note.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import random
import re
import string
from pathlib import Path

import pytest
from mcp.types import CallToolRequest

import sibyl_memory_mcp.server as server

_FIX = Path(__file__).resolve().parents[2] / "sibyl-memory-client" / "tests" / "legacy_fixture.py"
if not _FIX.exists():
    pytest.skip("needs the monorepo's client test fixture", allow_module_level=True)
_spec = importlib.util.spec_from_file_location("legacy_fixture", _FIX)
LF = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(LF)


def _call(name, args, h):
    res = asyncio.run(h(CallToolRequest(method="tools/call",
                                        params={"name": name, "arguments": args})))
    r = res.root
    text = r.content[0].text if r.content else ""
    if r.isError and not text.startswith("{"):
        text = text[text.index("{"):]
    return r.isError, text


@pytest.fixture()
def h(monkeypatch):
    # Many calls in one test: keep the usage heartbeat (a network send) off.
    monkeypatch.setenv("SIBYL_MEMORY_TELEMETRY", "0")
    return server.build_server()._mcp_server.request_handlers[CallToolRequest]


@pytest.fixture()
def legacy(h):
    c = server._open_client()
    LF.build_legacy_store(Path(c.storage.db_path), c.get_tenant())
    return h


def _no_secret(h, name, args):
    err, text = _call(name, args, h)
    assert not err, text[:300]
    LF.assert_no_secret(text)
    return json.loads(text)


def test_rows_16_to_19_read_tools(legacy):
    h = legacy
    for i in range(len(LF.SAMPLES)):
        _no_secret(h, "memory_recall", {"category": "notes", "name": f"body-{i}"})
        _no_secret(h, "memory_recall", {"category": "status", "name": f"st-{i}"})
        _no_secret(h, "memory_get_state", {"key": f"cfg-{i}"})
        off = 0
        while off is not None:
            page = _no_secret(h, "memory_get_reference",
                              {"key": f"doc/{i}", "offset": off, "max_chars": 1000})
            off = page.get("next_offset")
        _no_secret(h, "memory_neighbors",
                   {"node": {"tier": "entity", "category": "notes", "key": f"body-{i}"}})
    for args in ({"query": "deploy note"}, {"query": "runbook end", "tiers": "reference,journal"},
                 {"query": "deploy", "scope": "graph"}, {"query": "title", "with_links": True},
                 {"query": "ebracor"}):
        _no_secret(h, "memory_search", args)
    for cat in (None, "notes", "names", "status"):
        _no_secret(h, "memory_list", {"category": cat, "limit": 500} if cat else {"limit": 500})
    _no_secret(h, "memory_list_references", {"limit": 500})


def test_row_20_write_results_and_note(h):
    s = LF.SAMPLES["github"]
    for name, args in (
            ("memory_remember", {"category": "c", "name": "n", "body": {"v": s}}),
            ("memory_set_state", {"key": "k", "body": {"v": s}}),
            ("memory_record_event", {"kind": "k", "body": {"v": s}}),
            ("memory_set_reference", {"key": "doc/x", "body": f"text {s}"}),
            ("memory_link", {"from_node": {"tier": "entity", "category": "c", "key": "n"},
                             "to_node": {"tier": "state", "key": "k"}, "relation": "about",
                             "metadata": {"m": s}})):
        err, text = _call(name, args, h)
        out = json.loads(text)
        assert not err and "secret manager" in out["note"] and "Doppler" in out["note"], name
        LF.assert_no_secret(out)
    err, text = _call("memory_remember", {"category": "c", "name": "plain", "body": {"v": 1}}, h)
    assert "note" not in json.loads(text)


def test_anvil_n1_substring_snippets(h):
    c = server._open_client()
    from sibyl_memory_client import MemoryClient
    from sibyl_memory_client.testing import NullEntitlementGate
    raw = MemoryClient.local(c.storage.db_path, tenant_id=c.get_tenant(),
                             entitlement_gate=NullEntitlementGate(), mask_reads=False)
    for k, s in LF.SAMPLES.items():
        raw.set_entity("ops", f"k-{k}", {"note": f"zebracorn {k} credential " + s})
    for q in ("ebracor", "bracorn", "zebracorn"):
        out = _no_secret(h, "memory_search", {"query": q, "limit": 50})
        assert out["results"] and all(r.get("snippet") is None for r in out["results"])


def test_whole_key_queries_find_nothing(legacy):
    for k, s in LF.SAMPLES.items():
        err, text = _call("memory_search", {"query": s}, legacy)
        assert json.loads(text)["results"] == [], k


def _shape(v: dict) -> tuple:
    return (v.get("code"), len(v.get("tokens") or []), v.get("returned"), v.get("candidates"))


def test_window_probes_are_not_an_oracle_n2(legacy):
    h = legacy
    c = server._open_client()
    from sibyl_memory_client.client import _match_tokens
    from sibyl_memory_client.multi_record import _df0_droppable
    from sibyl_memory_client.redact import mask
    import sqlite3
    con = sqlite3.connect(str(c.storage.db_path))
    rows = [list(r) for t in ("entities", "state_documents", "reference_documents",
                              "journal_events", "memory_links", "archived_entities")
            for r in con.execute(f"SELECT * FROM {t}")]
    con.close()
    visible = json.dumps(mask(rows), ensure_ascii=False).lower()   # what any read shows
    rng = random.Random(1208)
    checked = 0
    for k, s in LF.SAMPLES.items():
        last4 = re.sub(r"[^A-Za-z0-9]", "", s)[-4:]
        for _ in range(50):
            n = rng.randint(4, 20)
            i = rng.randint(0, max(0, len(s) - n))
            w = s[i:i + n]
            toks = _match_tokens(w)
            if not toks or all(t in visible for t in toks) or w in last4:
                continue
            if c._refuses(w):
                continue          # refused whatever the store holds: not an oracle
            # Words of the window that are visible text may find documents
            # (client 2026-12-29); the hidden ones must change nothing, so the
            # twin swaps only those, digit for digit and letter for letter.
            twin = re.sub(r"[A-Za-z0-9]+", lambda m: m[0] if m[0].lower() in visible else "".join(
                rng.choice(string.digits if ch.isdigit() else string.ascii_lowercase) for ch in m[0]), w)
            if any(t in visible for t in set(_match_tokens(twin)) - set(toks)) or c._refuses(twin):
                continue
            if any(_df0_droppable(t) for t in toks if t not in visible):
                continue          # a filler word ("pro") is dropped at zero matches, its twin is not
            err, text = _call("memory_search", {"query": w}, h)
            got = json.loads(text)
            err, text2 = _call("memory_search", {"query": twin}, h)
            rows = [[(r["tier"], r["key"]) for r in x["results"]] for x in (got, json.loads(text2))]
            assert rows[0] == rows[1], (k, w, twin)
            assert _shape(got["verdict"]) == _shape(json.loads(text2)["verdict"]), (k, w, twin)
            checked += 1
    assert checked > 200


def test_purge_tool_is_gone(h):
    tools = asyncio.run(server.build_server().list_tools())
    assert "memory_purge" not in {t.name for t in tools} and len(tools) == 15
    doc = (server.memory_remember.__doc__ if hasattr(server, "memory_remember") else "") or ""
    src = Path(server.__file__).read_text()
    assert "store the key's name and where it lives" in src and "memory_purge" not in src
    # The removed purge does not come back as a tool. Since the cap cutover
    # (O1, 2026-12-14) the only mention is the CAP_EXCEEDED recovery pointer to
    # the terminal-only `sibyl memory purge`, which says this server cannot purge.
    rest = src.replace("`sibyl memory purge` in a terminal; this server cannot purge.", "")
    assert "purge" not in rest
