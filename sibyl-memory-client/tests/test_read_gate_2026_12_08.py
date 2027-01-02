"""R1 / R2 / R3 (2026-12-08): the read gate.

A "legacy store" holds every R4 sample verbatim in every place a value can
live. Every client read surface returns it masked (sweep rows 1 to 15, 27,
28); a store written now keeps values byte for byte (R3); whole-key queries
are refused and fragments of a masked key never confirm a hit (R2); the
structural tests keep the sweep true for methods added later.
"""
from __future__ import annotations

import ast
import json
import random
import re
import sqlite3
from pathlib import Path

import pytest

import sibyl_memory_client.client as C
from sibyl_memory_client import MemoryClient
from sibyl_memory_client.client import entity_ref, reference_ref, state_ref
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate
from legacy_fixture import SAMPLES, assert_no_secret, build_legacy_store, leaks

ROOT = Path(__file__).resolve().parents[2]
TENANT = "t-legacy"


@pytest.fixture()
def legacy(tmp_path):
    db = tmp_path / "memory.db"
    info = build_legacy_store(db, TENANT)
    c = MemoryClient.local(db, tenant_id=TENANT, entitlement_gate=NullEntitlementGate(),
                           tier="pro")
    raw = MemoryClient.local(db, tenant_id=TENANT, entitlement_gate=NullEntitlementGate(),
                             mask_reads=False)
    assert leaks(raw.list_entities(limit=1000)), "fixture must hold raw secrets"
    return c, db, info


def test_rows_1_to_4_basic_reads(legacy):
    c, db, _ = legacy
    out = [c.list_entities(limit=1000)]
    raw = MemoryClient.local(db, tenant_id=TENANT, entitlement_gate=NullEntitlementGate(),
                             mask_reads=False)
    for e in raw.list_entities(limit=1000):          # the stored names, to look each one up
        out.append(c.get_entity(e["category"], e["name"]))
    for i in range(len(SAMPLES)):
        out += [c.get_state(f"cfg-{i}"), c.get_reference(f"doc/{i}")]
    out += [c.read_events(limit=500), c.list_references(limit=1000)]
    assert_no_secret(out)
    assert len(out[0]) >= 3 * len(SAMPLES)


def test_row_5_paged_reference_straddling_a_page_edge(legacy):
    c, _, _ = legacy
    raw = MemoryClient.local(c.storage.db_path, tenant_id=TENANT,
                             entitlement_gate=NullEntitlementGate(), mask_reads=False)
    s = SAMPLES["aws"]
    raw.set_reference("doc/edge", "x" * 94 + " " + s + " tail")
    pages, off = [], 0
    while off is not None:
        p = c.read_reference("doc/edge", offset=off, max_chars=100)
        pages.append(p)
        off = p["next_offset"]
    assert_no_secret(pages)
    assert "[redacted:aws:" in "".join(p["body"] for p in pages)


def test_rows_6_to_9_search_exits(legacy):
    c, _, _ = legacy
    out = [c.search("deploy", limit=50), c.search("runbook", limit=50),
           c.search("ebracor", limit=50), c.search("orn", limit=50),
           c.search_entities("deploy", limit=50), c.search_entities("note", limit=50)]
    for scope in ("all", "graph"):
        for wl in (False, True):
            out.append(multi_record_search(c, "deploy note", scope=scope, with_links=wl))
            out.append(multi_record_search(c, "runbook end", scope=scope, with_links=wl))
    assert_no_secret(out)
    hits = [h for h in out[0] if "[redacted:" in json.dumps(h)]
    assert hits and all(h.get("snippet") is None for h in hits)


def test_row_7_anvil_n1_substring_snippets(tmp_path):
    raw = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(),
                             mask_reads=False)
    for k, s in SAMPLES.items():
        raw.set_entity("ops", f"k-{k}", {"note": f"zebracorn {k} credential " + s})
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate())
    for q in ("ebracor", "bracorn", "zebracorn credential"):
        res = c.search(q, limit=50)
        assert res and all(h.get("snippet") is None for h in res)
        assert_no_secret(res)
        assert_no_secret(multi_record_search(c, q, limit=50))


def test_rows_10_to_14_graph_learner_lint(legacy):
    c, db, info = legacy
    hits = c.search("deploy", limit=20)
    out = [c._decorate_hits([dict(h) for h in hits], with_links=True)]
    out.append(c.neighbors(entity_ref("notes", "body-0"), preview=True))
    out.append(c.neighbors(reference_ref("doc/1"), preview=True))
    out.append(c.links_of([entity_ref("notes", f"body-{i}") for i in range(len(SAMPLES))]))
    out.append(c.doc_neighborhood("notes", "body-0"))
    props = c.list_skill_proposals(limit=100)
    out.append(props)
    out.append(c.lint())
    assert_no_secret(out)
    assert len(props) == len(SAMPLES)
    acc = c.accept_skill_proposal(props[0].id)
    rej = c.reject_skill_proposal(props[1].id)
    assert_no_secret([acc, rej])
    report = c.learn()
    assert_no_secret([report, c.list_skill_proposals(limit=200, status="pending")])
    con = sqlite3.connect(str(db))
    try:
        stored = con.execute("SELECT body, metadata FROM reference_documents WHERE doc_key LIKE "
                             "'skill/%'").fetchall()
        new_props = con.execute("SELECT proposed_title, proposed_body, evidence FROM "
                                "skill_proposals WHERE summarizer != 'local-deterministic' OR "
                                "created_at > (SELECT MIN(created_at) FROM skill_proposals) "
                                "AND proposed_slug NOT LIKE 'deploy-skill-%'").fetchall()
    finally:
        con.close()
    assert stored
    assert_no_secret([list(r) for r in stored] + [list(r) for r in new_props])


def test_row_13_learner_masks_events_n3(tmp_path):
    raw = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(),
                             mask_reads=False)
    s = SAMPLES["github"]
    for i in range(12):
        raw.write_event(acted={"kind": "deploy", "body": {"cmd": f"deploy with {s}",
                                                          "step": i % 3}},
                        extra={"category": "ops", "name": "deploy"})
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(), tier="pro")
    events = c.learner()._load_events()
    assert events and "[redacted:github:" in json.dumps(events)
    assert_no_secret(events)
    c.learn()
    con = sqlite3.connect(str(tmp_path / "m.db"))
    try:
        rows = [list(r) for r in con.execute(
            "SELECT proposed_title, proposed_body, evidence FROM skill_proposals")]
    finally:
        con.close()
    assert_no_secret(rows)


def test_row_15_write_method_returns(legacy):
    c, _, _ = legacy
    s = SAMPLES["anthropic"]
    out = [c.set_entity("w", "x", {"v": s}),
           c.set_reference("doc/w", f"body {s}", metadata={"title": s}),
           c.link(entity_ref("w", "x"), reference_ref("doc/w"), "about", metadata={"m": s}),
           c.archive_entity("w", "x", reason=f"why {s}"),
           c.delete_reference_details("doc/w")]
    assert_no_secret(out)


def test_row_27_proposal_names_in_hook_text(legacy):
    from sibyl_memory_client.lifecycle import proposals as P
    c, db, _ = legacy
    con = sqlite3.connect(str(db))
    import time as _t
    from datetime import datetime, timezone
    now = _t.time()
    ev = [{"ts": datetime.fromtimestamp(now - 43200 * k, timezone.utc).isoformat()} for k in range(6)]
    con.execute("UPDATE skill_proposals SET proposed_slug = ?, evidence = ? WHERE rowid = 1",
                ("deploy-" + SAMPLES["aws"].lower(), json.dumps(ev)))
    con.commit()
    con.close()
    names, n = P.read_relevant(db, TENANT, now, anchor=None)
    assert n and not leaks(names)


def test_row_28_langgraph_store_reads_masked(tmp_path):
    lg = pytest.importorskip("sibyl_memory_langgraph")
    store = lg.SibylStore(path=str(tmp_path / "lg.db"), entitlement_gate=NullEntitlementGate())
    s = SAMPLES["aws"]
    store.put(("ns",), "k", {"text": f"deploy {s}"})
    got = store.get(("ns",), "k")
    assert "[redacted:aws:" in got.value["text"]
    assert_no_secret([got.value, [i.value for i in store.search(("ns",), query="deploy")]])
    exact = lg.SibylStore(path=str(tmp_path / "lg.db"), entitlement_gate=NullEntitlementGate(),
                          mask_reads=False)
    assert exact.get(("ns",), "k").value["text"] == f"deploy {s}"


# ---- R3: writes store values byte for byte ----------------------------------

def test_write_paths_store_verbatim(tmp_path):
    db = tmp_path / "m.db"
    c = MemoryClient.local(db, entitlement_gate=NullEntitlementGate())
    s = SAMPLES["aws"]
    c.set_entity("c", s, {"v": s})
    c.set_state("st", {"v": s})
    c.set_reference("doc/" + s, s, metadata={"t": s})
    c.write_event(evaluated={"v": s}, acted={"v": s}, forward={"v": s}, extra={"v": s})
    c.set_entity("c", "other", {"v": 1})
    c.link(entity_ref("c", "other"), state_ref("st"), "about", metadata={"v": s})
    c.archive_entity("c", s, reason=s)
    con = sqlite3.connect(str(db))
    try:
        for table, col in (("state_documents", "body"), ("reference_documents", "body"),
                           ("reference_documents", "doc_key"), ("reference_documents", "metadata"),
                           ("journal_events", "evaluated"), ("journal_events", "extra"),
                           ("memory_links", "metadata"), ("archived_entities", "body"),
                           ("archived_entities", "name"), ("archived_entities", "archive_reason")):
            vals = [r[0] for r in con.execute(f"SELECT {col} FROM {table}")]
            assert any(s in (v or "") for v in vals), (table, col)
    finally:
        con.close()


# ---- R2: anti-oracle ---------------------------------------------------------

def test_whole_key_queries_refused(legacy):
    c, _, _ = legacy
    for name, s in SAMPLES.items():
        r = c.search(s, limit=20)
        assert list(r) == [] and r.verdict.tokens_total == 0, name
        assert list(c.search_entities(s)) == [], name
        assert list(multi_record_search(c, s)) == [], name


def test_visible_query_still_returns_the_row(tmp_path):
    raw = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(),
                             mask_reads=False)
    raw.set_entity("ops", "k", {"text": "deploy key " + SAMPLES["aws"]})
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate())
    for res in (c.search("deploy"), multi_record_search(c, "deploy")):
        hit = [h for h in res if h.get("key") == "k"][0]
        assert "[redacted:aws:" in json.dumps(hit) and hit.get("snippet") is None


def test_fragment_windows_never_hit(legacy):
    c, _, _ = legacy
    rng = random.Random(7)
    for name, s in SAMPLES.items():
        for _ in range(10):
            n = rng.randint(6, 20)
            i = rng.randint(0, max(0, len(s) - n))
            w = s[i:i + n]
            if len(re.sub(r"[^A-Za-z0-9]", "", w)) < 6 or s.endswith(w[-4:]) and i + n == len(s):
                continue
            hay = json.dumps(c.list_entities(limit=2000)) + json.dumps(c.read_events(limit=500))
            from sibyl_memory_client.client import _match_tokens
            if c._refuses(w) or all(t in hay.lower() for t in _match_tokens(w)):
                continue          # every token of this window is visible text
            assert_no_secret([c.search(w, limit=20), multi_record_search(c, w)])
            # A masked document may answer for the words it shows (2026-12-29);
            # the hidden ones must change nothing: same rows as a wrong guess.
            wrong = re.sub(r"[A-Za-z0-9]+", lambda m: m[0] if m[0].lower() in hay.lower()
                           else m[0][0] + "".join(rng.choice("qxzjv") for _ in m[0][1:]), w)
            keys = [[(h["tier"], h["key"], h["category"]) for h in c.search(q, limit=20)]
                    for q in (w, wrong)]
            assert keys[0] == keys[1], (name, w, wrong)


def test_mask_reads_false_is_the_only_opt_out(tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(),
                           mask_reads=False)
    c.set_entity("c", "n", {"v": SAMPLES["aws"]})
    assert c.get_entity("c", "n")["body"]["v"] == SAMPLES["aws"]
    assert c.search("AKIA" "Q7ZX3MPLW9RT2KV4")


# ---- structural ---------------------------------------------------------------

_EXPECTED_UNMASKED = {"local", "get_tenant", "set_tenant", "schema_version", "get_tier",
                      "set_tier", "tier_for_display", "require_entitlement",
                      "enable_lifecycle_counting", "adoption_notice", "entitlement_notice",
                      "free_tier_status", "learner"}


def test_every_public_method_is_gated():
    assert C._UNMASKED == _EXPECTED_UNMASKED
    # finish-up 2026-12-13: methods that mask their own output at their single
    # exit (no second generic pass). Adding one means proving its exit masks.
    assert C._SELF_MASKED == {"search", "search_entities", "_decorate_hits"}
    for name, fn in vars(C.MemoryClient).items():
        if isinstance(fn, (staticmethod, classmethod, property)) or not callable(fn):
            continue
        if name.startswith("_") and name not in C._GATED_PRIVATE:
            continue
        assert getattr(fn, "__read_gate__", False) or name in C._UNMASKED, name


def _src_files(*pkgs):
    for p in pkgs:
        yield from (ROOT / f"sibyl-memory-{p}" / "src").rglob("*.py")


def test_no_private_client_calls_across_packages():
    allowed_imports = {"_page_text", "_encode_ref_cursor"}
    client_names = {"client", "_client", "c", "cl", "self._client", "sibyl._client"}
    for py in _src_files("mcp", "hermes", "cli", "langgraph"):
        tree = ast.parse(py.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "sibyl_memory_client.client":
                for a in node.names:
                    assert not a.name.startswith("_") or a.name in allowed_imports, (py, a.name)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr.startswith("_") and not attr.startswith("__") and attr != "_decorate_hits":
                    owner = ast.unparse(node.func.value)
                    assert owner not in client_names, (py, owner, attr)


def test_no_content_sql_outside_client():
    ok = re.compile(r"SELECT\s+(COUNT|count)\(\*\)|sqlite_master|PRAGMA")
    allowed = {("migrate.py", "SELECT category, COUNT(*) c FROM entities GROUP BY category "
                              "ORDER BY c DESC")}       # names routed through mask()
    for py in _src_files("mcp", "hermes", "cli"):
        for node in ast.walk(ast.parse(py.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and re.search(r"\bSELECT\b", node.value):
                if (py.name, node.value) in allowed:
                    assert "mask(" in py.read_text()
                    continue
                assert ok.search(node.value), (py, node.value[:80])


def test_agent_surfaces_never_disable_masking():
    for py in _src_files("mcp", "hermes", "cli"):
        assert "mask_reads" not in py.read_text(), py


# ---- masking runs once per output string (finish-up 2026-12-13) -------------

def _count_mask_text(monkeypatch):
    """Count every mask_text call (one per string the masker visits)."""
    from sibyl_memory_client import redact as R
    calls = [0]
    orig = R.mask_text

    def counting(text):
        calls[0] += 1
        return orig(text)
    monkeypatch.setattr(R, "mask_text", counting)
    return calls


_DECORATION_KEYS = {"chars", "title", "links"}   # literal key names _decorate_hits adds


def _leaves(obj) -> int:
    """Strings in an output (dict keys included, bar the decoration's own
    literal key names), as redact._walk visits them."""
    if isinstance(obj, str):
        return 1
    if isinstance(obj, dict):
        return sum((0 if k in _DECORATION_KEYS else _leaves(k)) + _leaves(v)
                   for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return sum(_leaves(v) for v in obj)
    return 0


def test_each_output_string_is_masked_once(tmp_path, monkeypatch):
    """search / search_entities / multi_record_search (with decoration) and a
    write's returned entity: one masker visit per output string, no more."""
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate())
    for i in range(5):
        c.set_entity("notes", f"n{i}", {"text": f"kestrel harbor quartz lantern number {i}"})
    c.set_reference("doc/k", "kestrel reference body text here",
                    metadata={"title": "Kestrel runbook title"})
    c.link(entity_ref("notes", "n0"), reference_ref("doc/k"), "source_of")
    calls = _count_mask_text(monkeypatch)
    # a search also checks its query once (R2 refusal): the "+ 1"
    for run, query_checks in ((lambda: c.search("kestrel", limit=20), 1),
                              (lambda: c.search_entities("kestrel", limit=20), 1),
                              (lambda: multi_record_search(c, "kestrel", with_links=True), 1),
                              (lambda: c.set_entity("notes", "w", {"text": "a write returns it"}), 0),
                              (lambda: c.list_entities(limit=50), 0)):
        calls[0] = 0
        out = run()
        assert out and calls[0] == _leaves(out) + query_checks, (calls[0], _leaves(out))


def test_decorated_hits_mask_titles_and_links(tmp_path):
    """The decoration adds stored text (a reference title, edge summaries):
    it is masked although the hits themselves are not walked again."""
    key = SAMPLES["aws"]
    raw = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(),
                             mask_reads=False)
    raw.set_reference("doc/zebra", "zebrafinch runbook", metadata={"title": "key " + key})
    raw.set_entity("ops", "zebra-" + key.lower(), {"text": "zebrafinch node"})
    raw.link(entity_ref("ops", "zebra-" + key.lower()), reference_ref("doc/zebra"),
             "source_of", metadata={"note": key})
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate())
    hits = c._decorate_hits(list(c.search("zebrafinch", tiers=("reference", "entity"))),
                            with_links=True)
    assert hits and any(h.get("title") for h in hits) and any(h.get("links") for h in hits)
    assert_no_secret(hits)
    assert_no_secret(multi_record_search(c, "zebrafinch", with_links=True))
