"""Fix round 3 (2026-12-14): SDK cap checks follow SIBYL_API_BASE, the same
base the CLI and the sign-in use. Production stays the default, and the
session bearer never goes to a base outside *.sibyllabs.org / loopback."""
from __future__ import annotations

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client._capcheck import (
    DEFAULT_CHECK_WRITE_URL, CapGate, resolve_check_write_url)
from sibyl_memory_client.testing import NullEntitlementGate

PROD = "https://api.sibyllabs.org/api/plugin/check-write"


@pytest.mark.parametrize("base, want", [
    (None, PROD),
    ("", PROD),
    ("http://127.0.0.1:8787", "http://127.0.0.1:8787/api/plugin/check-write"),
    ("http://localhost:3000/", "http://localhost:3000/api/plugin/check-write"),
    ("https://staging.sibyllabs.org", "https://staging.sibyllabs.org/api/plugin/check-write"),
    ("https://evil.example", PROD),           # bearer never leaves Sibyl hosts
    ("http://api.sibyllabs.org", PROD),       # plain http to a remote host: refused
])
def test_resolve_check_write_url(monkeypatch, base, want):
    if base is None:
        monkeypatch.delenv("SIBYL_API_BASE", raising=False)
    else:
        monkeypatch.setenv("SIBYL_API_BASE", base)
    assert DEFAULT_CHECK_WRITE_URL == PROD
    assert resolve_check_write_url() == want


def test_sdk_writes_follow_the_base(monkeypatch, tmp_path):
    monkeypatch.setenv("SIBYL_API_BASE", "http://127.0.0.1:8787")
    c = MemoryClient.local(tmp_path / "m.db", entitlement_gate=NullEntitlementGate(),
                           telemetry=False)
    try:
        assert c._cap_gate._check_url == "http://127.0.0.1:8787/api/plugin/check-write"
    finally:
        c.storage.close()


def test_explicit_check_url_still_wins(monkeypatch):
    monkeypatch.setenv("SIBYL_API_BASE", "http://127.0.0.1:8787")
    g = CapGate(account_id=None, session_token=None, db_size_fn=lambda: 0,
                check_url="http://127.0.0.1:1/x")
    assert g._check_url == "http://127.0.0.1:1/x"
