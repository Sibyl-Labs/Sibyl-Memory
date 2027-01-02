"""R2 at recall time (fix round 2026-12-14, P0).

A match a masked document does not show (the word is only inside its credential)
is removed before it is counted, scored, used to pick a fallback or given a
LIMIT slot; since 2026-12-29 the document still answers for the words it shows. So no field of a search result or a
verdict can tell "matched only inside a masked credential" from "did not
match". Before the fix the multi_record_search verdict's
best_pre_gate_coverage rebuilt a 64-hex key from its last4 in ~470 queries,
and search() skipped the relaxed ladder when the strict head held only the
secret row.
"""
from __future__ import annotations

import json
import random
import re
import secrets
import string

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client import redact as R
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate


def _client(tmp_path, name="m.db"):
    return MemoryClient.local(tmp_path / name, tenant_id="t1",
                              entitlement_gate=NullEntitlementGate(), tier="pro")


def _verdict(res, swap=None):
    v = json.dumps(res.verdict.as_dict(), sort_keys=True, default=str)
    if swap:
        for a, b in swap:
            v = v.replace(a, b)
    return v


def _keys(rows):
    return [(r.get("tier"), r.get("key"), r.get("category")) for r in rows]


@pytest.fixture
def wallet(tmp_path):
    c = _client(tmp_path)
    key = secrets.token_hex(32)
    c.set_entity("wallet", "hot", {"text": f"hot wallet private key: 0x{key} keep safe"})
    for i in range(20):
        c.set_entity("note", f"n{i}", {"text": f"ordinary note {i} about wallets {secrets.token_hex(8)}"})
    return c, key


def test_key_rebuild_through_the_verdict_recovers_nothing(wallet):
    """The repro attack (rebuild_key_mrs.py): extend the shown last4 one hex
    char at a time while the verdict says the fragment exists."""
    c, key = wallet
    masked = str(c.get_entity("wallet", "hot"))
    known = re.search(r"\[redacted:evm-key:([0-9a-f]{4})\]", masked).group(1)
    assert key.endswith(known)
    for _ in range(3):
        hits = [ch for ch in "0123456789abcdef"
                if multi_record_search(c, ch + known).verdict.as_dict()
                .get("best_pre_gate_coverage") is not None]
        assert hits == []
        known = key[-len(known) - 1:]      # even fed the true prefix, nothing confirms


def test_gated_fragment_reads_exactly_like_an_absent_one(wallet):
    """Every field: rows and the full verdict, for the true next char vs a
    wrong one (the token name swapped)."""
    c, key = wallet
    frag = key[-6:]
    wrong = ("0" if frag[0] != "0" else "1") + frag[1:]
    for f in (lambda q: multi_record_search(c, q), lambda q: c.search(q),
              lambda q: c.search(q, prefix=True), lambda q: c.search_entities(q)):
        a, b = f(frag), f(wrong)
        assert _keys(a) == _keys(b)
        assert _verdict(a, [(frag, "<t>")]) == _verdict(b, [(wrong, "<t>")])


def test_fragment_with_a_common_word_does_not_suppress_the_relaxed_ladder(tmp_path):
    """fragment_oracle.py: 'body + ci' returned 0 rows when the body was
    present (the secret row was the strict head, then gated) and 19 when absent."""
    c = _client(tmp_path)
    body = "Zq7Lm2Np9Rt4Vx8Ab3Cd6Ef1Gh5Jk0Mn2Pq4"
    c.set_entity("note", "deploy", {"text": "github token ghp_" + body + " for ci"})
    for i in range(30):
        c.set_entity("note", f"filler{i}", {"text": f"ordinary note number {i} about ci deploys"})
    absent = "Yq7Lm2Np9Rt4Vx8Ab3Cd6Ef1Gh5Jk0Mn2Pq4"
    for q_p, q_a in ((body + " ci", absent + " ci"), (body, absent),
                     (body[:6], absent[:6]), (body[10:22], "Q9Q9Q9Q9Q9Q9")):
        for kw in ({}, {"prefix": True}):
            a, b = c.search(q_p, **kw), c.search(q_a, **kw)
            assert _keys(a) == _keys(b), (q_p, kw)
        m_a, m_b = multi_record_search(c, q_p), multi_record_search(c, q_a)
        assert _keys(m_a) == _keys(m_b)
        assert _verdict(m_a, [(q_p.lower(), "<q>")] + [(t, "<t>") for t in q_p.lower().split()]) == \
            _verdict(m_b, [(q_a.lower(), "<q>")] + [(t, "<t>") for t in q_a.lower().split()])


def test_a_hidden_row_never_takes_a_limit_slot(tmp_path):
    """A row matching a common word only inside its credential leaves the
    result exactly as if that row did not exist."""
    a, b = _client(tmp_path, "a.db"), _client(tmp_path, "b.db")
    for c in (a, b):
        for i in range(12):
            c.set_entity("note", f"r{i:02d}", {"text": f"relay station alpha {i} "
                                               + "filler words for length " * 8})
    # 'relay' appears in a's row only inside the masked PEM block
    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIB {} " + "Kq" * 20 + "\n-----END PRIVATE KEY-----"
    a.set_entity("note", "zz-secret", {"text": pem.format("relay") + " station"})
    b.set_entity("note", "zz-secret", {"text": pem.format("xqzvw") + " station"})
    assert "relay" not in json.dumps(a.get_entity("note", "zz-secret"))
    for q in ("relay", "relay station"):
        for lim in (3, 5, 20):
            assert _keys(a.search(q, limit=lim)) == _keys(b.search(q, limit=lim))
            assert _keys(multi_record_search(a, q, limit=lim)) == \
                _keys(multi_record_search(b, q, limit=lim))


def test_visible_rows_with_credentials_still_come_back_masked(tmp_path):
    c = _client(tmp_path)
    key = "ghp_" + "A1b2C3d4" * 4 + "Zz9y"
    c.set_entity("ops", "deploy-bot", {"text": "kestrel deploy bot uses " + key})
    for f in (lambda: c.search("kestrel deploy"), lambda: multi_record_search(c, "kestrel deploy"),
              lambda: c.search_entities("kestrel")):
        out = f()
        assert len(out) == 1 and key not in json.dumps(out, default=str)


def test_raw_hint_prefilter_is_sound():
    """may_hold_secret(stored JSON) is True whenever mask_counts masks: the
    claim the recall gate's cheap filter rests on."""
    rng = random.Random(7)
    A = string.ascii_letters + string.digits

    def r(n, al=A):
        return "".join(rng.choice(al) for _ in range(n))
    pieces = [lambda: "sk-ant-api03-" + r(40), lambda: "sk-proj-" + r(30), lambda: "sk-" + r(34),
              lambda: "AKIA" + r(16, string.ascii_uppercase + string.digits),
              lambda: "ghp_" + r(36), lambda: "github_pat_" + r(30), lambda: "glpat-" + r(22),
              lambda: "npm_" + r(36), lambda: "hf_" + r(32), lambda: "xox" "b-123456789-" + r(20),
              lambda: "sk_live_" + r(20), lambda: "whsec_" + r(30), lambda: "AIza" + r(35),
              lambda: "eyJ" + r(20) + ".eyJ" + r(30) + "." + r(20),
              lambda: "Authorization: Bearer " + r(30),
              lambda: "private key: 0x" + r(64, "0123456789abcdef"),
              lambda: "-----BEGIN RSA PRIVATE KEY-----\n" + r(64) + "\n" + r(40),
              lambda: r(rng.randint(1, 30)), lambda: "\n", lambda: " ", lambda: "é"]
    seps = [" ", "-", "_", "\n", "", ".", "/", "\t", " "]
    masked = 0
    for _ in range(20000):
        x = "".join(rng.choice(pieces)() + rng.choice(seps) for _ in range(rng.randint(1, 5)))
        if rng.random() < 0.3:
            x = x.lower()
        if rng.random() < 0.2:
            x = x.upper()
        obj = rng.choice([x, {"text": x}, {"private_key": x[-64:]}, {"Authorization": x}, [x, "y"]])
        if R.mask_counts(obj)[1]:
            masked += 1
            raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).lower()
            assert R.may_hold_secret(raw), repr(obj)[:200]
    assert masked > 5000
