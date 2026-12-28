"""Shared R1/R4 test data (2026-12-08): synthetic credential samples and a
"legacy store" that holds them verbatim in every place a value can live.

Imported by the client tests directly and by the mcp, hermes and cli read
masking tests by path. Every secret is a synthetic string built here.
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

HEX = "cd" * 31 + "9f"
SAMPLES = {
    "anthropic": "sk-ant-" "api03-Qw7Qw7Qw7Zebra_Corn-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-abcdEFGH",
    "openai-proj": "sk-proj-" "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH",
    "openai": "sk-" + "aB3" * 12,
    "aws": "AKIA" + "Q7ZX3MPLW9RT2KV4",
    "github": "ghp_" "aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789",
    "github-pat": "github_pat_" "11ABCDEFG0aBcDeFgHiJkL_mNoPqRsTuVwXyZ0123456789abcdefghijklmnopqrstuv",
    "gitlab": "glpat-" "AbCdEfGhIjKlMnOpQrSt",
    "npm": "npm_" + "aB3d" * 9,
    "hf": "hf_" + "aBcDeFgHiJkLmNoPq" * 2,
    "slack": "xoxb-" "123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx",
    "stripe": "sk_live_" + "aB3d" * 6,
    "whsec": "whsec_" + "aB3d" * 8,
    "google": "AIza" "SyBx7Kq2" + "aB3d_-fG" * 3 + "abc",
    "jwt": ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
    "bearer": "Authorization: Bearer tk9tk9tk9AbCdEfGhIjKlMnOpQrStUv",
    "evm": "private key: 0x" + HEX,
    "evm-env": "PRIVATE_KEY_COLD=0x" + HEX,
    "evm-prose": "the deployer private key is 0x" + HEX,
    "ed25519": "solana secret key: " + "ab" * 64,
    "pem": ("-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7Qw7Qw7Qw7abcdefghijklmnopqrstuvwxyz"
            "0123456789+/AB\nCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/==\n"
            "-----END RSA PRIVATE KEY-----"),
    "pem-enc": ("-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,"
                "ABCDEF\n\nMIIEpAIBAAKCAQEA7Qw7Qw7Qw7abcdefghijklmnopqrstuvwxyz0123456789+/AB\n"
                "-----END RSA PRIVATE KEY-----"),
    "pem-esc": ("KEY=\"-----BEGIN PRIVATE KEY-----\\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIB"
                "AQC7\\nabcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP\\n-----END PRIVATE "
                "KEY-----\\n\""),
}


def core(s: str) -> str:
    """16 alphanumeric characters from the middle of a secret, lowercased."""
    body = re.sub(r"[^A-Za-z0-9]", "", s)
    return body[len(body) // 2 - 8: len(body) // 2 + 8].lower()


CORES = {k: core(v) for k, v in SAMPLES.items()}


def fold(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower())


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _strings(k, out)
            _strings(v, out)
    elif isinstance(obj, (list, tuple, set)):
        for v in obj:
            _strings(v, out)
    elif hasattr(obj, "__dict__") or hasattr(obj, "__dataclass_fields__"):
        _strings({k: getattr(obj, k) for k in getattr(obj, "__dataclass_fields__", {}) or
                  vars(obj)}, out)
    elif obj is not None:
        out.append(str(obj))


def leaks(output: Any) -> list[str]:
    """The sample names whose middle window survives anywhere in ``output``."""
    parts: list[str] = []
    _strings(output, parts)
    flat = re.sub(r"[^a-z0-9]", "", " ".join(parts).lower())
    return [k for k, c in CORES.items() if c in flat]


def assert_no_secret(output: Any) -> None:
    bad = leaks(output)
    assert not bad, f"secret material leaked for: {bad}"


def build_legacy_store(db: Path, tenant: str) -> dict[str, Any]:
    """Every sample, verbatim, in every place a value can live. Written with
    raw SQL and an unmasked client (writes never change a value since R3)."""
    from sibyl_memory_client import MemoryClient
    from sibyl_memory_client.client import entity_ref, reference_ref
    from sibyl_memory_client.testing import NullEntitlementGate
    c = MemoryClient.local(db, tenant_id=tenant, entitlement_gate=NullEntitlementGate(),
                           mask_reads=False, telemetry=False)
    events = []
    for i, (kind, s) in enumerate(SAMPLES.items()):
        c.set_entity("notes", f"body-{i}", {"text": f"deploy note {i}: {s} end"})
        c.set_entity("names", slug("fact " + s)[:200], {"n": i})
        c.set_entity("status", f"st-{i}", {"n": i})
        c.set_state(f"cfg-{i}", {"value": s, "private_key": "0x" + HEX})
        c.set_reference(f"doc/{i}", f"Runbook {i}\n{s}\nend of runbook",
                        metadata={"title": f"title {s}"[:300]})
        c.set_reference("doc/k/" + slug(s)[:120], "keyed document")
        events.append(c.write_event(evaluated={"u": s}, acted={"a": s}, forward={"f": s},
                                    extra={"x": s}))
        c.link(entity_ref("notes", f"body-{i}"), reference_ref(f"doc/{i}"), "source_of",
               metadata={"note": s})
        c.set_entity("arch", f"a-{i}", {"t": s})
        c.archive_entity("arch", f"a-{i}", reason="old")
    c.link(entity_ref("notes", "body-0"), reference_ref("doc/1"), slug(SAMPLES["aws"]))
    c.storage.close()
    con = sqlite3.connect(str(db))
    try:
        for i, (kind, s) in enumerate(SAMPLES.items()):
            con.execute("UPDATE entities SET status = ? WHERE tenant_id = ? AND category = "
                        "'status' AND name = ?", (f"state {s}", tenant, f"st-{i}"))
            con.execute(
                "INSERT INTO skill_proposals (id, tenant_id, pattern_kind, proposed_slug, "
                "proposed_title, proposed_body, evidence, confidence, summarizer) "
                "VALUES (?, ?, 'repeated_action', ?, ?, ?, ?, 0.9, 'local-deterministic')",
                (uuid.uuid4().hex, tenant, f"deploy-skill-{i}", f"deploy {s}",
                 f"# Deploy\nuse {s}\n", json.dumps([{"snippet": s}])))
        con.commit()
    finally:
        con.close()
    return {"events": events}
