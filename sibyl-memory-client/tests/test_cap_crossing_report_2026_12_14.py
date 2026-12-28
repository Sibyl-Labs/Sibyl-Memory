"""Fix round 3 (2026-12-14), spec 13.2: with a fresh cached grace-window cap,
the free content-basis write that takes stored content past the final cap
(1,572,864 bytes) calls /check-write once, so the server learns the size on
the crossing. Writes before and after it stay local."""
from __future__ import annotations

import time

import pytest

from sibyl_memory_client import tiers as T
from sibyl_memory_client._capcheck import CapGate, TierCache, TierCacheEntry

FINAL = 1_572_864
WINDOW = 5_242_880
ACCT = "acct-crossing"
ANSWER = {"ok": True, "tier": "free", "cap_bytes": WINDOW, "cap_basis": "content"}


@pytest.fixture(autouse=True)
def window(monkeypatch):
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", time.time() + 20 * 86400)


class Server:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, url, payload, timeout=4.0):
        self.calls.append(dict(payload))
        return dict(ANSWER)


def _gate(tmp_path, size, server, *, basis="content", account=ACCT):
    cache = TierCache(tmp_path / "tc.json")
    cache.store(TierCacheEntry(account_id=account, tier="free", checked_at=time.time(),
                               cap_bytes=WINDOW, last_known_size=0, cap_basis=basis))
    return CapGate(account_id=account, session_token="s" if account else None,
                   db_size_fn=lambda: size["n"], local_tier_hint="free", cache=cache,
                   check_fn=server)


def test_the_crossing_write_reports_once_and_the_next_write_does_not(tmp_path):
    srv, size = Server(), {"n": FINAL - 5_000}
    g = _gate(tmp_path, size, srv)
    g.check(1_000)                                  # under, stays under: local
    assert srv.calls == []
    size["n"] = FINAL - 100
    g.check(200)                                    # the crossing write
    assert len(srv.calls) == 1
    assert srv.calls[0]["current_size_bytes"] == FINAL - 100
    assert srv.calls[0]["proposed_delta_bytes"] == 200
    size["n"] = FINAL + 100
    g.check(200)                                    # already above: local again
    assert len(srv.calls) == 1


def test_landing_exactly_on_the_final_cap_is_not_a_crossing(tmp_path):
    srv, size = Server(), {"n": FINAL - 200}
    _gate(tmp_path, size, srv).check(200)
    assert srv.calls == []


def test_no_report_before_activation(tmp_path):
    # (A "file"-basis answer is held to the final cap, so its crossing write
    # is an over-cap write and takes the existing server path.)
    srv, size = Server(), {"n": FINAL - 100}
    _gate(tmp_path, size, srv, account=None).check(200)
    assert srv.calls == []
