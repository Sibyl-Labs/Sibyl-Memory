"""Fix round 3 (2026-12-14): a background bootstrap refresh never locks a
concurrent evaluation out for the retry interval. The in-memory attempt time
used to land before the state file held the new token, so an evaluation in
that window read "attempted just now, no token" and answered
setup_incomplete (the langgraph sibling-credentials flake)."""
from __future__ import annotations

import threading

from sibyl_memory_client import _entitlement as E
from sibyl_memory_client.testing import write_credentials


def test_blocking_evaluation_during_a_background_store_waits_for_it(tmp_path):
    write_credentials(tmp_path)                    # legacy file, no entitlement yet
    gate = E.EntitlementGate(tmp_path / "credentials.json")
    entered, release = threading.Event(), threading.Event()
    real_store = gate._store.store

    def slow_store(st):
        if threading.current_thread().name == "sibyl-entitlement-refresh":
            entered.set()
            release.wait(5)
        return real_store(st)

    gate._store.store = slow_store
    first = gate.evaluate(allow_blocking=False)    # spawns the background refresh
    assert (first.state, first.code) == ("locked", "setup_incomplete")
    assert entered.wait(5)                         # the refresh holds its result, unstored

    out = {}
    t = threading.Thread(target=lambda: out.setdefault("d", gate.evaluate(allow_blocking=True)))
    t.start()
    t.join(0.3)
    release.set()
    t.join(10)
    assert out["d"].state == "fresh", out["d"]
