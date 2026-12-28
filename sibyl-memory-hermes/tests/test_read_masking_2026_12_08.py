"""R1 sweep rows 21 to 23 (2026-12-08): every Hermes read surface returns a
legacy store's credentials masked, because every one reads through the
client's gate (the adapter has no masking code of its own)."""
from __future__ import annotations

import importlib.util
import json
import random
from pathlib import Path

import pytest

from sibyl_memory_hermes import SibylMemoryProvider
from sibyl_memory_hermes._hermes_plugin.adapter import SibylAdapter

_FIX = Path(__file__).resolve().parents[2] / "sibyl-memory-client" / "tests" / "legacy_fixture.py"
if not _FIX.exists():
    pytest.skip("needs the monorepo's client test fixture", allow_module_level=True)
_spec = importlib.util.spec_from_file_location("legacy_fixture", _FIX)
LF = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(LF)


@pytest.fixture()
def adapter(tmp_path):
    a = SibylAdapter()
    a._sibyl = SibylMemoryProvider(db_path=str(tmp_path / "adapter.db"),
                                   autoload_credentials=False)
    a._session_id = "s"
    a._hermes_home = tmp_path
    LF.build_legacy_store(tmp_path / "adapter.db", a._sibyl.tenant_id)
    return a


def test_row_21_prefetch_block(adapter):
    for q in ("deploy note", "runbook end", "title", "state"):
        out = adapter.prefetch(q)
        LF.assert_no_secret(out)
    assert "[redacted:" in adapter.prefetch("deploy note")


def test_row_22_tools(adapter):
    outs = [adapter.handle_tool_call("sibyl_search", {"query": q})
            for q in ("deploy note", "runbook", "ebracor")]
    outs.append(adapter.handle_tool_call("sibyl_list", {"limit": 200}))
    for cat in ("notes", "status", "names"):
        outs.append(adapter.handle_tool_call("sibyl_list", {"category": cat, "limit": 200}))
    outs.append(adapter.handle_tool_call("sibyl_recall", {"category": "notes", "name": "body-3"}))
    outs.append(adapter.handle_tool_call("sibyl_recall", {"category": "status", "name": "st-4"}))
    LF.assert_no_secret(outs)
    for k, s in LF.SAMPLES.items():
        out = json.loads(adapter.handle_tool_call("sibyl_search", {"query": s}))
        # the verdict may name the caller's own query token; nothing from memory
        assert out["results"] == [], k


def test_row_23_provider(adapter):
    p = adapter._sibyl
    out = [p.load_context(limit=200), p.list(limit=500), p.search("deploy", limit=50),
           p.search_multi_record("deploy note", limit=50)]
    for i in range(len(LF.SAMPLES)):
        out += [p.get_state(f"cfg-{i}"), p.get_reference(f"doc/{i}"),
                p.recall("notes", f"body-{i}"), p.recall("status", f"st-{i}")]
    LF.assert_no_secret(out)


def test_whole_key_and_fragment_searches_find_nothing(adapter):
    rng = random.Random(3)
    for k, s in LF.SAMPLES.items():
        assert json.loads(adapter.handle_tool_call("sibyl_search", {"query": s})).get(
            "results", []) == []
        w = s[len(s) // 2 - 6: len(s) // 2 + 6]
        res = json.loads(adapter.handle_tool_call("sibyl_search", {"query": w}))
        assert not [h for h in res.get("results", []) if "[redacted:" in json.dumps(h)], (k, w)
        rng.random()
