"""Free cap cutover, Hermes side (cap cutover spec 13.4; T49, T50): the daily
cap-change line reaches Hermes through the shared ProcessNotices engine (the
adapter's log/prefetch line), once a day, and `sibyl reminders cap off`
(``cap_notice: false``) silences it. The window date is injected."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from sibyl_memory_client import tiers as T
from sibyl_memory_client._capcheck import CapGate, TierCache, TierCacheEntry, aggregate_db_size
from sibyl_memory_client.lifecycle import state as ST
from sibyl_memory_client.testing import install_entitled_home
from sibyl_memory_hermes._hermes_plugin.adapter import SibylAdapter

MIB = 1024 * 1024
WINDOW = 5_242_880
STOP = "Stop this notice: sibyl reminders cap off"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path, entitled_test_home, test_signer):
    # An EXISTING account's token: the api signs the window cap for it (wireCap).
    install_entitled_home(entitled_test_home.parent, test_signer, cap=WINDOW)
    from sibyl_memory_client import _entitlement
    monkeypatch.setattr(_entitlement, "http_refresh", test_signer.refresh_fn(cap=WINDOW))
    monkeypatch.setenv("SIBYL_MEMORY_TELEMETRY", "0")
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", time.time() + 20 * 86400)
    from sibyl_memory_client import _capcheck
    monkeypatch.setattr(_capcheck, "_default_check_write_fn",
                        lambda url, payload, timeout=4.0: {"ok": True, "tier": "free", "cap_bytes": WINDOW,
                                                            "cap_basis": "content"})
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)


def _over_window(a: SibylAdapter) -> None:
    c = a._lifecycle_client()
    real = c._cap_gate
    db = Path(c.storage.db_path)
    c._cap_gate = CapGate(account_id=None, session_token=None, db_size_fn=lambda: 0,
                          cap_bytes=10 ** 9, cache=TierCache(db.parent / "seed.json"))
    i = 0
    while aggregate_db_size(db) < int(1.6 * MIB):
        c.set_entity("bulk", f"e{i}", {"text": "lorem ipsum dolor sit amet " * 3600})
        i += 1
    c._cap_gate = real
    real._cache.store(TierCacheEntry(account_id=real.account_id, tier="free",
                                     checked_at=time.time(), cap_bytes=WINDOW,
                                     cap_basis="content"))


def test_t49_t50_hermes_line_once_a_day_and_opt_out(entitled_test_home, tmp_path):
    a = SibylAdapter()
    a.initialize("cap-sess", hermes_home=str(tmp_path / "hh"))
    _over_window(a)
    line = a._lifecycle_line()
    assert line and line.startswith("Sibyl Memory: you hold ") and line.endswith(STOP)
    assert STOP not in (a._lifecycle_line() or "")                          # once a day
    tid = a._lifecycle_client().get_tenant()
    ST.LifecycleState().update(lambda st: ST.tenant(st, tid).__setitem__(
        "cap_change_shown_at", time.time() - 2 * 86400))
    ST.LifecycleState().update(lambda st: st.__setitem__("cap_notice", False))
    assert STOP not in (a._lifecycle_line() or "")                          # opted out
    ST.LifecycleState().update(lambda st: st.__setitem__("cap_notice", True))
    assert (a._lifecycle_line() or "").endswith(STOP)                        # back on
