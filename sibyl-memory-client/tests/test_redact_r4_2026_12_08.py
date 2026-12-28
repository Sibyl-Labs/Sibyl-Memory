"""R4 (2026-12-08): the redactor. Every sample is masked in its original,
embedded, lowercased, folded and slug forms; the exact pass catches each in
original form; unterminated PEM keeps the rest of the text; false positives
stay untouched; labeled dict keys are handled structurally; every rule is
linear on 1 MiB adversarial input; masking is idempotent."""
from __future__ import annotations

import re
import time

import pytest

from sibyl_memory_client.redact import mask, mask_counts, mask_text, redact_text, redact_value
from legacy_fixture import CORES, HEX, SAMPLES, fold, slug


def _stripped(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


@pytest.mark.parametrize("name", list(SAMPLES))
def test_every_form_is_masked(name):
    s = SAMPLES[name]
    for form, t in (("orig", s),
                    ("embedded", "note: " + s + " and then some more ordinary words follow here."),
                    ("lower", s.lower()), ("fold", fold("see " + s + " ok")),
                    ("slug", slug("fact " + s))):
        out, counts = mask_text(t)
        assert counts, (name, form)
        assert CORES[name] not in _stripped(out), (name, form, out[:120])
    emb = "before " + s + " AFTER-TEXT-KEPT"
    out, _ = mask_text(emb)
    assert out.startswith("before ") and "AFTER-TEXT-KEPT" in out


@pytest.mark.parametrize("name", list(SAMPLES))
def test_exact_pass_catches_original(name):
    out, counts = redact_text(SAMPLES[name])
    assert counts and CORES[name] not in _stripped(out)


def test_unterminated_pem_keeps_the_rest():
    doc = ("PEM files start with -----BEGIN PRIVATE KEY----- and end with an END line.\n\n"
           "## Runbook\n" + "important step\n" * 2000)
    out, counts = mask_text(doc)
    assert len(doc) == 30087 and counts == {"private-key": 1}
    assert len(out) == len(doc) - len("-----BEGIN PRIVATE KEY-----") + len("[redacted:private-key]")
    assert out.count("important step") == 2000
    trunc = ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAA"
             "AAABAAABlwAAAAdzc2gtcn\nNhAAAAAwEAAQAAAYEAr\n\nMeeting notes: we agreed to ship on "
             "Friday.\n" + "note line\n" * 300)
    out, _ = mask_text(trunc)
    assert "Meeting notes" in out and "b3Blbn" not in out and out.count("note line") == 300


def test_unterminated_block_with_armor_headers_loses_its_body():
    """A cut-off encrypted PEM or PGP block (no END line) has header lines
    between the marker and the key body; the body must still go."""
    body = "jsB9QULutW4ZpsILbbqWm6d32JV0Z7gm8eaforTIT8FEnTuofO2SGh31WTLR4Esh"
    enc = ("title -----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,"
           "ABCDEF\n\n" + body + "\n" + body[::-1] + "\n\nNotes: rotate it on Friday.")
    pgp = ("-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\nComment: work key\n\n"
           + body + "\n" + body[::-1] + "\n\nNotes: rotate it on Friday.")
    for text, fn in ((enc, mask_text), (pgp, mask_text), (enc, redact_text), (pgp, redact_text)):
        out, counts = fn(text)
        assert counts == {"private-key": 1}
        assert body[:20] not in out and body[::-1][:20] not in out
        assert out.endswith("Notes: rotate it on Friday.")
    # prose after a bare marker is kept: only the known armor headers are consumed
    prose = "-----BEGIN RSA PRIVATE KEY-----\nNote: this is how such a file starts, nothing more."
    assert mask_text(prose)[0] == "[redacted:private-key]\nNote: this is how such a file starts, nothing more."


FP = ["xoxo-love-you-forever-and-ever", "0x" + HEX, "tx hash " + "ab" * 32,
      "commit 3f2a9c1d4b5e6f7a8b9c0d1e2f3a4b5c6d7e8f90", "550e8400-e29b-41d4-a716-446655440000",
      "sk-learn is a library", "Bearer of bad news", "the key idea is simple",
      "asia pacific region and akia", "npm install left-pad", "hf transformers",
      "Asia is large. Asiatic cultures 1234 are diverse.", "the public key is 0x" + HEX,
      "eyJ is how JWTs start", "begin the private key rotation runbook now and end it soon",
      "private key rotation happens monthly for all 0x addresses",
      "risk management  task 12345678901234567890123456789012 ok",
      "set PRIVATE_KEY from doppler; never store it",
      "wallet 0x4069ef1afC8A9b2a29117A3740fCAB2912499fBe is cold"]


@pytest.mark.parametrize("text", FP)
def test_false_positives_untouched(text):
    assert mask_text(text) == (text, {})


def test_structural_labels():
    tk = "Bearer tk9tk9tk9AbCdEfGhIjKlMnOpQrStUv"
    v = {"private_key": "0x" + HEX, "env": {"PRIVATE_KEY_COLD": HEX, "n": 1},
         "list": {"private_key": ["0x" + HEX, {"cold": "0x" + HEX}]},
         "headers": {"Authorization": tk}, "tx": "0x" + HEX, "note": "fine"}
    m, counts = mask_counts(v)
    assert counts == {"evm-key": 4, "bearer": 1}
    assert m["tx"] == "0x" + HEX and m["note"] == "fine" and m["env"]["n"] == 1
    import json
    assert json.dumps(m).count(HEX) == 1 and "tk9tk9" not in json.dumps(m)
    assert redact_value(v)[1] == counts


@pytest.mark.parametrize("name", list(SAMPLES))
def test_idempotent(name):
    once = mask({"a": SAMPLES[name], "b": [SAMPLES[name].lower()]})
    assert mask(once) == once


MIB = 1 << 20


def _rep(frag: str) -> str:
    return (frag * (MIB // len(frag) + 1))[:MIB]


ADV = {
    "jwt-dash": lambda: _rep("eyJ" + "a" * 10 + "-"),
    "jwt-dot": lambda: _rep("eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "-"),
    "jwt-space": lambda: _rep(" eyJ" + "a" * 2100),
    "jwt-2seg": lambda: _rep(" eyJ" + "a" * 20 + ".eyJ" + "b" * 9000),
    "pem-begin": lambda: _rep("-----BEGIN PRIVATE KEY-----"),
    "pem-body": lambda: "-----BEGIN PRIVATE KEY-----\n" + _rep("A" * 64 + "\n"),
    "pem-b64": lambda: "-----BEGIN PRIVATE KEY-----" + "A" * MIB,
    "auth-space": lambda: "authorization:" + " " * MIB,
    "auth-rep": lambda: _rep("authorization: "),
    "auth-q": lambda: _rep("Authorization\"'` : \"'` "),
    "bearer": lambda: _rep("authorization: bearer "),
    "key-rep": lambda: _rep("private_key "),
    "key-w": lambda: _rep("private key" + "a" * 30 + " "),
    "key-hex": lambda: _rep("secret key " + "ab" * 31 + " "),
    "sk": lambda: _rep("sk-"),
    "sk-long": lambda: "sk-" + "a" * MIB,
    "skant": lambda: _rep("sk-ant-" + "a" * 19 + " "),
    "gh": lambda: _rep("ghp_" + "a" * 35 + " "),
    "xox": lambda: _rep("xoxb-12345-"),
    "aiza": lambda: _rep("AIza" + "a" * 34 + " "),
    "akia": lambda: _rep("AKIA" + "A" * 15 + " "),
    "hex": lambda: "ab" * (MIB // 2),
    "prose": lambda: _rep("The quick brown fox jumps over the lazy dog near Asia; the key idea "
                          "is a secret plan. "),
    "canon-eyj": lambda: _rep("eyja eyj "),
    "canon-eyj2": lambda: _rep("eyjaaaaaaaaa b c d e f "),
    "canon-begin": lambda: _rep("begin private key "),
    "canon-begin2": lambda: _rep("begin private key " + "abcd " * 300),
    "canon-begin3": lambda: _rep("begin private key " + "ab " * 11 + "c" * 24 + " "),
    "canon-sk": lambda: _rep("sk ant a "),
    "canon-auth": lambda: _rep("authorization bearer "),
    "canon-key": lambda: _rep("private key a b c "),
    "canon-key2": lambda: _rep("private key" + " abcdef0123456789" * 3 + " zz "),
    "spaces": lambda: " " * MIB,
    "dashes": lambda: "-" * MIB,
    "newlines": lambda: "\n" * MIB,
}


@pytest.mark.parametrize("name", list(ADV))
def test_adversarial_mib_is_linear(name):
    text = ADV[name]()
    assert len(text) >= MIB
    t0 = time.perf_counter()
    mask_text(text)
    assert time.perf_counter() - t0 < 2.0, name
