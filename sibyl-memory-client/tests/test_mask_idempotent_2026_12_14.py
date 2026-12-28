"""Masking idempotency (fix round 2026-12-14, P1).

Two shapes left a credential in clear after one mask_text call:
* overlapping canonical matches: the later span was dropped, not merged, so
  the tail of a PEM block opened right after an Authorization header leaked;
* glued keys: a key directly after another key has no word boundary until the
  first one is replaced, so only a second pass caught it.
mask_text now merges overlaps and repeats inside the one call until a pass
masks nothing (at most 4 passes): still one masker call per output string.
"""
from __future__ import annotations

import json
import random
import string

from sibyl_memory_client import MemoryClient
from sibyl_memory_client import redact as R
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate

PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"
GH = "ghp_" + "Zq7Lm2Np9Rt4Vx8Ab3Cd6Ef1Gh5Jk0Mn2Pq4"
GOOGLE = "AIza" + "SyD3x9Qw2Er5Ty8Ui1Op4As7Df0Gh3Jk6Lz"
CASES = {
    "overlap": "curl -H 'authorization: bearer -----begin private key-----\n" + PEM_BODY + "\nzzz' notes",
    "glued": "keys " + GOOGLE + GH + " done",
    "glued-npm": "keys " + GOOGLE + "npm_" + "a1B2c3D4e5" * 3 + "a1B2c3 done",
}
NEEDLES = [PEM_BODY, GH[4:], "a1B2c3D4e5a1B2"]


def _leaks(obj) -> list[str]:
    s = json.dumps(obj, default=str).lower()
    return [n for n in NEEDLES if n.lower() in s]


def test_overlap_and_glued_are_masked_in_one_call():
    for name, text in CASES.items():
        out, counts = R.mask_text(text)
        assert counts and not _leaks(out), (name, out)
        assert R.mask_text(out)[0] == out


def test_overlapping_spans_merge_into_one_placeholder():
    """The bearer span ends inside the PEM span: one placeholder covers both."""
    out, counts = R.mask_text(CASES["overlap"])
    assert out.startswith("curl -H '") and out.count("[redacted:") == 1
    assert PEM_BODY.lower() not in out.lower() and "private key" not in out


def test_no_read_path_returns_the_glued_or_overlapping_key(tmp_path):
    c = MemoryClient.local(tmp_path / "m.db", tenant_id="t1",
                           entitlement_gate=NullEntitlementGate(), tier="pro")
    for k, v in CASES.items():
        c.set_entity("note", k, {"text": v})
    for k in CASES:
        assert not _leaks(c.get_entity("note", k))
    for q in ("notes", "done", "keys"):
        assert not _leaks(list(c.search(q)))
        assert not _leaks(list(c.search_entities(q)))
        assert not _leaks(list(multi_record_search(c, q, with_links=True)))
    assert not _leaks(c.list_entities(limit=50))


def test_mask_is_idempotent_fuzz():
    """A smaller cut of the panel's idem_fuzz.py (200k cases there)."""
    rng = random.Random(11)
    A = string.ascii_letters + string.digits

    def r(n, al=A):
        return "".join(rng.choice(al) for _ in range(n))
    pieces = [lambda: "sk-ant-api03-" + r(40), lambda: "sk-" + r(rng.randint(28, 40)),
              lambda: "AKIA" + r(16, string.ascii_uppercase + string.digits),
              lambda: "ghp_" + r(36), lambda: "npm_" + r(36), lambda: "hf_" + r(32),
              lambda: "sk_live_" + r(20), lambda: "AIza" + r(35),
              lambda: "eyJ" + r(20) + ".eyJ" + r(30) + "." + r(20),
              lambda: "Authorization: Bearer " + r(30),
              lambda: "private key: 0x" + r(64, "0123456789abcdef"),
              lambda: "-----BEGIN RSA PRIVATE KEY-----\n" + r(64) + "\n" + r(40),
              lambda: "-----begin private key----- " + r(30) + " " + r(30),
              lambda: "bearer", lambda: "authorization", lambda: r(rng.randint(1, 30)),
              lambda: "[redacted:x]", lambda: "\n"]
    seps = [" ", "-", "_", "\n", "", ".", "/", " - "]
    bad = 0
    for _ in range(20000):
        x = "".join(rng.choice(pieces)() + rng.choice(seps) for _ in range(rng.randint(2, 7)))
        if rng.random() < 0.3:
            x = x.lower()
        m1 = R.mask(x)
        bad += m1 != R.mask(m1)
    assert bad == 0
