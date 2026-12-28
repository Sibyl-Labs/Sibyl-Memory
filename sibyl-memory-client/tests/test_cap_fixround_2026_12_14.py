"""Cap cutover fix round (2026-12-14): the unsigned tier cache, the clock, and
forgetting at the cap.

The window is injected exactly as in test_cap_cutover_2026_12_14 (D 20 days
ahead); nothing here reads the wall clock against the baked date.
"""
from __future__ import annotations

import json
import time

import pytest

from sibyl_memory_client import tiers as T
from sibyl_memory_client._capcheck import CapGate, TierCache, TierCacheEntry
from sibyl_memory_client.exceptions import CapExceededError, TierVerificationError

MIB = 1024 * 1024
FINAL = 1_572_864
WINDOW = 5_242_880
ACCT = "acct-fixround"
DAY = 86400


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", time.time() + 20 * DAY)


class Server:
    def __init__(self, answer=None):
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, url, payload, timeout=4.0):
        self.calls.append(dict(payload))
        if self.answer is None:
            raise TierVerificationError("offline")
        return dict(self.answer)


NEW = {"ok": False, "tier": "free", "cap_bytes": FINAL, "cap_basis": "content"}
EXISTING = {"ok": True, "tier": "free", "cap_bytes": WINDOW, "cap_basis": "content"}


def _gate(tmp_path, size, server, *, signed_cap=None, now_fn=None, name="tc.json"):
    return CapGate(account_id=ACCT, session_token="s", db_size_fn=lambda: size,
                   local_tier_hint="free", cache=TierCache(tmp_path / name), check_fn=server,
                   entitlement_tier_fn=lambda: "free",
                   entitlement_cap_fn=(lambda: signed_cap) if signed_cap is not None else None,
                   entitlement_now_fn=now_fn)


def _write_cache(tmp_path, name="tc.json", **fields):
    entry = {"account_id": ACCT, "tier": "free", "checked_at": time.time(),
             "cap_bytes": WINDOW, "last_known_size": 0, "grace_seconds": 604800,
             "server_expires_at": None, "cache_token": None}
    entry.update(fields)
    (tmp_path / name).write_text(json.dumps(entry))


def _refused(g, delta=100_000) -> bool:
    try:
        g.check(delta)
    except CapExceededError:
        return True
    return False


def _local_refused(g, total) -> bool:
    try:
        g.check_total_local(total)
    except CapExceededError:
        return True
    return False


# ----------------------------------------------------------------------
# Item 3: a tier cache grants the window only on a content answer
# ----------------------------------------------------------------------

@pytest.mark.parametrize("fields", [
    {},                                              # an old (0.10.0) client's answer: no basis
    {"cap_basis": "file"},                           # an old client's answer after the api change
    {"cap_basis": "content", "cap_bytes": 10 ** 12},  # hand-forged, signed token says 1.5 MB
    {"cap_basis": "content", "checked_at": time.time() + 10 ** 8},  # stamped in the future
    {"checked_at": time.time() + 10 ** 8, "cap_bytes": 10 ** 12},   # cache_forge_window.py
])
def test_shared_or_forged_cache_never_grants_the_window_to_a_new_account(tmp_path, window, fields):
    size = int(4.9 * MIB)
    _write_cache(tmp_path, **fields)
    srv = Server(NEW)
    g = _gate(tmp_path, size, srv, signed_cap=FINAL)
    assert _refused(g)
    assert _local_refused(_gate(tmp_path, size, srv, signed_cap=FINAL), size)
    assert g.cap_change_due() is None


def test_old_cache_costs_one_server_reask_then_the_honest_window_holds(tmp_path, window):
    """An EXISTING account with a pre-field cache: one /check-write, then the
    content answer is cached and later writes are local again, up to 5 MiB."""
    size = int(4.9 * MIB)
    _write_cache(tmp_path)                           # no cap_basis
    srv = Server(EXISTING)
    g = _gate(tmp_path, size, srv, signed_cap=WINDOW)
    g.check(100_000)
    assert len(srv.calls) == 1
    assert TierCache(tmp_path / "tc.json").load().cap_basis == "content"
    g.check(100_000)
    assert len(srv.calls) == 1
    g.check_total_local(5 * MIB)
    assert _local_refused(g, WINDOW + 1)
    assert g.cap_change_due() == size


def test_honest_existing_account_gets_5_mib_with_or_without_a_token_cap(tmp_path, window):
    for signed in (None, WINDOW):
        srv = Server(EXISTING)
        g = _gate(tmp_path, int(4.9 * MIB), srv, signed_cap=signed, name=f"h-{signed}.json")
        g.check(100_000)
        assert g.current_cap() == WINDOW


def test_a_future_stamp_alone_is_ignored(tmp_path, window):
    """Even a content entry from the right account is not trusted when stamped
    past the allowed skew: the next capped write asks the server."""
    _write_cache(tmp_path, cap_basis="content", checked_at=time.time() + 3600)
    srv = Server(NEW)
    g = _gate(tmp_path, int(1.6 * MIB), srv)
    assert _refused(g) and len(srv.calls) == 1


# ----------------------------------------------------------------------
# Item 4: one clock, the entitlement gate's rollback-proof server_now
# ----------------------------------------------------------------------

def test_server_now_survives_a_clock_moved_back(tmp_path, test_signer):
    """The persisted high-water mark keeps server_now where it was after the
    local clock is set back 30 days; the old iat floor fell back to issue time."""
    from sibyl_memory_client._entitlement import EntitlementGate
    from sibyl_memory_client.testing import write_credentials, write_entitlement
    d = tmp_path / "sm"
    real = time.time()
    write_credentials(d)
    write_entitlement(d, test_signer.mint(now=real - 2 * DAY), received_at=real - 2 * DAY,
                      skew=0.0, hwm=real)
    trusted = test_signer.trusted
    g = EntitlementGate(d / "credentials.json", now_fn=lambda: real - 30 * DAY,
                        trusted_keys=trusted, allow_refresh=False)
    assert g.server_now is not None and g.server_now >= real - 1
    assert not hasattr(g, "iat")                   # the separate iat floor is gone


def test_cap_clock_and_cache_age_follow_server_now(tmp_path, monkeypatch):
    """Local clock 30 days back: the window is judged on server_now (closed),
    and a cache 10 days old by server_now is not fresh."""
    d = time.time() + 5 * DAY
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", d)
    server_now = d + DAY
    local = server_now - 30 * DAY
    monkeypatch.setattr(time, "time", lambda: local)
    _write_cache(tmp_path, cap_basis="content", checked_at=server_now - 10 * DAY)
    srv = Server(EXISTING)
    g = _gate(tmp_path, int(1.6 * MIB), srv, now_fn=lambda: server_now)
    assert g._enforced_cap() == FINAL
    assert not g._fresh(TierCache(tmp_path / "tc.json").load())
    assert _refused(g)                         # past D: 1.5 MB, after asking the server
    assert len(srv.calls) == 1
    assert TierCache(tmp_path / "tc.json").load().checked_at == pytest.approx(server_now)


# ----------------------------------------------------------------------
# Item 5: archiving is metered growth (len(reason) - len(status))
# ----------------------------------------------------------------------

def _capped_client(tmp_path, cap=40_000):
    from sibyl_memory_client import MemoryClient
    from sibyl_memory_client.testing import NullEntitlementGate
    c = MemoryClient.local(tmp_path / "a.db", entitlement_gate=NullEntitlementGate())
    c._cap_gate = CapGate(account_id=None, session_token=None, cap_bytes=cap,
                          db_size_fn=lambda: c._primary_bytes() or 0,
                          cache=TierCache(tmp_path / "a-tc.json"))
    return c


def _fill(c):
    """Write until refused, then pin the cap to the content held: exactly at
    the cap, no slack left for any growth."""
    n = 0
    while True:
        try:
            c.set_entity("n", f"e{n}", {"t": "x"}, status="active")
        except CapExceededError:
            c._cap_gate._cap = c._primary_bytes()
            return n
        n += 1


def test_arch_exploit_is_blocked_at_the_cap(tmp_path):
    """contract F2 (arch.py): archiving every entity with a 500-char reason
    grew content past the cap through MCP memory_forget."""
    c = _capped_client(tmp_path)
    n = _fill(c)
    before = c._primary_bytes()
    with pytest.raises(CapExceededError):
        c.archive_entity("n", "e0", reason="r" * 500)
    assert c._primary_bytes() == before
    assert c.get_entity("n", "e0")                 # still active: nothing moved
    for i in range(n):                             # the whole exploit loop
        try:
            c.archive_entity("n", f"e{i}", reason="r" * 500)
        except CapExceededError:
            pass
    assert c._primary_bytes() <= before


def test_forgetting_at_the_cap_without_growth_still_works(tmp_path):
    c = _capped_client(tmp_path)
    _fill(c)
    before = c._primary_bytes()
    c.archive_entity("n", "e0")                    # no reason
    c.archive_entity("n", "e1", reason="")         # empty reason
    c.archive_entity("n", "e2", reason="old")      # shorter than the status: shrinks
    assert c._primary_bytes() <= before
    # far over the cap (a lapsed plan): forgetting without growth still works
    c._cap_gate._cap = 1000
    c.archive_entity("n", "e3", reason="stale")
    with pytest.raises(CapExceededError):
        c.archive_entity("n", "e4", reason="a reason longer than the status")


def test_reason_is_cut_to_200_characters_not_refused(tmp_path):
    c = _capped_client(tmp_path, cap=10 ** 9)
    c.set_entity("n", "long", {"t": "x"})
    c.archive_entity("n", "long", reason="y" * 5000)
    with c.storage.connection() as conn:
        (stored,) = conn.execute("SELECT archive_reason FROM archived_entities").fetchone()
    assert stored == "y" * 200
    with pytest.raises(Exception) as ei:
        c.archive_entity("n", "missing", reason="z" * 300)
    assert type(ei.value).__name__ == "NotFoundError"


# ----------------------------------------------------------------------
# Item 6: only pending skill proposals are metered
# ----------------------------------------------------------------------

def test_reviewed_proposals_stop_counting(tmp_path):
    from sibyl_memory_client import MemoryClient
    from sibyl_memory_client import usage as U
    from sibyl_memory_client.testing import NullEntitlementGate
    c = MemoryClient.local(tmp_path / "p.db", entitlement_gate=NullEntitlementGate())
    tid = c._tenant_id
    with c.storage.transaction() as conn:
        base = U.read_usage(conn)
        for i in range(3):
            conn.execute(
                "INSERT INTO skill_proposals (id, tenant_id, pattern_kind, proposed_slug, "
                "proposed_title, proposed_body, evidence, confidence, summarizer) "
                "VALUES (?, ?, 'repeated_action', ?, 't', ?, '[]', 0.5, 'local-deterministic')",
                (f"p{i}", tid, f"s{i}", "b" * 4000))
        pending = U.read_usage(conn)
        assert pending - base > 12_000
        conn.execute("UPDATE skill_proposals SET status = 'rejected' WHERE id = 'p0'")
        conn.execute("UPDATE skill_proposals SET status = 'superseded' WHERE id = 'p1'")
        conn.execute("UPDATE skill_proposals SET status = 'accepted' WHERE id = 'p2'")
        assert U.read_usage(conn) == base == U.count_content_bytes(conn)
    # a store counted under version 1 (non-pending rows charged) recounts on open
    c.storage.close()
    import sqlite3
    con = sqlite3.connect(str(tmp_path / "p.db"))
    con.execute("UPDATE sibyl_memory_usage SET version = 1, content_bytes = content_bytes + 99999")
    con.commit()
    con.close()
    c = MemoryClient.local(tmp_path / "p.db", entitlement_gate=NullEntitlementGate())
    with c.storage.connection() as conn:
        assert U.read_usage(conn) == U.count_content_bytes(conn) == base


# ----------------------------------------------------------------------
# Item 9: copy
# ----------------------------------------------------------------------

def test_over_the_window_ceiling_the_copy_says_held_now(window):
    from sibyl_memory_client.lifecycle import reminders as R
    date = T.free_cap_effective_date()
    under = R.cap_change_text(int(2.1 * MIB))
    assert "after that, new writes are held" in under and "held now" not in under
    for used in (int(5.2 * MIB), int(48.7 * MIB), int(9999.9 * MIB)):
        line = R.cap_change_text(used)
        assert "new writes are held now" in line and "after that" not in line
        assert date in line and line.endswith("Stop this notice: sibyl reminders cap off")
        assert len(line) <= 240
        row = R.cap_change_status(used)
        assert row.startswith("writes held now (over 5 MB)") and date in row
    assert not R.cap_change_status(WINDOW).startswith("writes held now")   # at, not over


def test_daily_line_while_offline_on_a_7_to_14_day_cache(tmp_path, window):
    """Offline writes are allowed on a 7-14 day old window answer (the 14-day
    rule), so the notice for the same state still shows."""
    _write_cache(tmp_path, cap_basis="content", checked_at=time.time() - 10 * DAY)
    g = _gate(tmp_path, int(2 * MIB), Server(None))
    g.check(1000)                                   # allowed offline (cached, 10 days)
    assert g.cap_change_due() == int(2 * MIB)
    _write_cache(tmp_path, cap_basis="content", checked_at=time.time() - 15 * DAY)
    assert g.cap_change_due() is None               # past 14 days: no window on record
