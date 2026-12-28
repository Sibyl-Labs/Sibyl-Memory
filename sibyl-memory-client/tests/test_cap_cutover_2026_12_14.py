"""Free cap cutover, client side (spec CAP-CUTOVER-SPEC 2026-12-13/14, sections
5.1, 13 and 14; operator rulings D3, R1, R5, O1).

The grace window is a date baked into the release (tiers.FREE_CAP_EFFECTIVE_AT,
"D"). No test here reads the wall clock against it: ``window`` puts D 20 days
in the future, ``closed`` puts it in the past (conftest's default). The cases
are the spec's T-numbers.
"""
from __future__ import annotations

import calendar
import sqlite3
import re
import time
from pathlib import Path

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client import tiers as T
from sibyl_memory_client._capcheck import (
    CapGate,
    TierCache,
    TierCacheEntry,
    aggregate_db_size,
)
from sibyl_memory_client.exceptions import CapExceededError, TierVerificationError
from sibyl_memory_client.lifecycle import reminders as R
from sibyl_memory_client.lifecycle import state as ST
from sibyl_memory_client.testing import NullEntitlementGate

MIB = 1024 * 1024
FINAL = 1_572_864
WINDOW = 5_242_880
ACCT = "acct-cutover"
DAY = 86400


@pytest.fixture
def window(monkeypatch):
    """D is 20 days away: the grace window is open."""
    d = time.time() + 20 * DAY
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", d)
    return d


@pytest.fixture
def closed(monkeypatch):
    """D was yesterday: the final cap applies."""
    d = time.time() - DAY
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", d)
    return d


class Server:
    """A /check-write stand-in. ``answer`` None = unreachable."""

    def __init__(self, answer=None):
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, url, payload, timeout=4.0):
        self.calls.append(dict(payload))
        if self.answer is None:
            raise TierVerificationError("offline")
        return dict(self.answer)


def _gate(tmp_path, size, server, *, cache_entry=None, server_now=None, ent_tier=None,
          name="tc.json"):
    cache = TierCache(tmp_path / name)
    if cache_entry is not None:
        cache.store(cache_entry)
    sz = size if callable(size) else (lambda: size)
    return CapGate(account_id=ACCT, session_token="s", db_size_fn=sz, local_tier_hint="free",
                   cache=cache, check_fn=server,
                   entitlement_now_fn=(lambda: server_now) if server_now is not None else None,
                   entitlement_tier_fn=(lambda: ent_tier) if ent_tier is not None else None)


def _cached(cap, *, age=0.0, acct=ACCT, basis="content"):
    return TierCacheEntry(account_id=acct, tier="free", checked_at=time.time() - age,
                          cap_bytes=cap, last_known_size=0, cap_basis=basis)


# account created before N (content-metering client: cap_basis "content")
EXISTING = {"ok": True, "tier": "free", "cap_bytes": WINDOW, "cap_basis": "content"}
NEW_OVER = {"ok": False, "tier": "free", "cap_bytes": FINAL,     # account created at/after N
            "cap_basis": "content", "upgrade_url": "https://sibyllabs.org/pro"}


# ----------------------------------------------------------------------
# T34. The constants
# ----------------------------------------------------------------------

def _baked() -> dict:
    """The literals as written in tiers.py (read from source: the conftest pins
    the module attribute, and reloading the module would break identity checks
    elsewhere in the suite)."""
    import ast
    src = Path(T.__file__).read_text(encoding="utf-8")
    out = {}
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in ("FREE_CAP_EFFECTIVE_AT", "FREE_CAP_WINDOW_BYTES"):
            out[node.targets[0].id] = ast.literal_eval(node.value)
    return out


def _date(epoch: int) -> str:
    t = time.gmtime(epoch)
    return f"{time.strftime('%B', t)} {t.tm_mday}, {t.tm_year}"


def _gate_module():
    """scripts/release_gate_cap_dates.py, the publish-day gate (repo top level)."""
    import importlib.util
    path = Path(__file__).resolve().parents[2] / "scripts" / "release_gate_cap_dates.py"
    spec = importlib.util.spec_from_file_location("release_gate_cap_dates", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_t34_constants_are_structural(monkeypatch):
    """D is one int literal in the client, 00:00:00 UTC, and until publish day
    the unmistakable sentinel (2100-01-01). The real value is checked against
    the api and the account app by the release gate, not pinned here."""
    G = _gate_module()
    baked = _baked()
    d = baked["FREE_CAP_EFFECTIVE_AT"]
    assert isinstance(d, int) and d % DAY == 0                                # 00:00:00 UTC
    assert d == T.FREE_CAP_EFFECTIVE_AT_SENTINEL == G.SENTINEL or 2026 <= time.gmtime(d).tm_year < 2099
    assert G.plugin_effective_at() == [d]                                     # one definition
    assert baked["FREE_CAP_WINDOW_BYTES"] == WINDOW
    assert T.SOFT_CAPS[T.FREE] == FINAL
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", d)
    assert T.free_cap_effective_date() == G.in_words(d) == _date(d)


def test_t34_docs_name_the_date_as_the_token_or_the_baked_date():
    """Every README and CHANGELOG sentence that names D (all eleven, the six
    CHANGELOG mentions included) is present and says either the unresolved
    token (sentinel in tiers.py) or exactly the baked date."""
    G = _gate_module()
    d = _baked()["FREE_CAP_EFFECTIVE_AT"]
    want = G.TOKEN if d == G.SENTINEL else G.in_words(d)
    rows = G.doc_dates()
    assert len(rows) == 11 and sum(1 for r, _a, _f in rows if r.endswith("CHANGELOG.md")) == 6
    for rel, anchor, found in rows:
        assert found == [want], (rel, anchor, found)


def _gate_tree(tmp_path, G, publish_day, *, d_override=None):
    """A copy of what the gate reads (tiers.py + every doc file) with the dates
    filled in for ``publish_day``, plus an api and an account app."""
    import shutil
    n, d = G.instants(publish_day)
    root = tmp_path / "plugin"
    src = Path(__file__).resolve().parents[2]
    for rel in {G.TIERS_PY.as_posix()} | {r for r, _a, _c in G.DOC_ANCHORS}:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src / rel, root / rel)
    tp = root / G.TIERS_PY
    # The source carries either the sentinel (before publish day) or the released D;
    # normalize whichever it is, in tiers.py and in the docs that name it in words.
    src_text = tp.read_text()
    cur = re.search(r"^FREE_CAP_EFFECTIVE_AT = ([\d_]+)", src_text, re.M)
    cur_epoch = int(cur.group(1).replace("_", ""))
    tp.write_text(src_text[:cur.start(1)] + str(d_override or d) + src_text[cur.end(1):])
    cur_words = None if cur_epoch == G.SENTINEL else G.in_words(cur_epoch)
    for rel in {r for r, _a, _c in G.DOC_ANCHORS}:
        p = root / rel
        t = p.read_text().replace(G.TOKEN, G.in_words(d))
        if cur_words:
            t = t.replace(cur_words, G.in_words(d))
        p.write_text(t)
    iso = lambda e: time.strftime("%Y-%m-%d", time.gmtime(e))
    api = tmp_path / "api" / G.API_TIERS
    api.parent.mkdir(parents=True)
    api.write_text(f"// const FREE_CAP_NOTICE_AT = Date.parse('YYYY-MM-DDT00:00:00Z');\n"
                   f"const FREE_CAP_NOTICE_AT = Date.parse('{iso(n)}T00:00:00Z'); // N\n"
                   f"const FREE_CAP_EFFECTIVE_AT = Date.parse('{iso(d)}T00:00:00Z'); // D\n")
    acc = tmp_path / "account" / G.ACCOUNT_PLAN
    acc.parent.mkdir(parents=True)
    acc.write_text(f'export const FREE_CAP_NOTICE_AT = Date.parse("{iso(n)}T00:00:00Z");\n'
                   f'export const FREE_CAP_EFFECTIVE_AT = Date.parse("{iso(d)}T00:00:00Z");\n')
    return root, tmp_path / "api", tmp_path / "account"


def test_t34_release_gate_passes_only_when_everything_names_s_plus_31(tmp_path, capsys):
    G = _gate_module()
    day = "2026-12-16"
    root, api, acc = _gate_tree(tmp_path, G, day)
    argv = ["--publish-day", day, "--api-dir", str(api), "--account-dir", str(acc),
            "--plugin-dir", str(root)]
    assert G.main(argv) == 0
    assert "January 16, 2027" in capsys.readouterr().out
    # the real source tree names a different D (sentinel before publish, the released D after) -> fails
    assert G.main(argv[:6]) == 1
    # each kind of drift fails on its own
    n, d = G.instants(day)
    for mutate in (
        lambda: (acc / G.ACCOUNT_PLAN).write_text((acc / G.ACCOUNT_PLAN).read_text().replace(
            "2027-01-16", "2027-01-15")),
        lambda: (api / G.API_TIERS).write_text((api / G.API_TIERS).read_text().replace(
            "2026-12-17", "2026-12-16")),
        lambda: (root / "sibyl-memory-langgraph/CHANGELOG.md").write_text(
            (root / "sibyl-memory-langgraph/CHANGELOG.md").read_text().replace(
                "January 16, 2027", "January 15, 2027")),
        lambda: (root / "sibyl-memory-cli/CHANGELOG.md").write_text(
            (root / "sibyl-memory-cli/CHANGELOG.md").read_text() + "\nSee " + G.TOKEN + ".\n"),
        lambda: (root / G.TIERS_PY).write_text((root / G.TIERS_PY).read_text().replace(
            f"FREE_CAP_EFFECTIVE_AT = {d}", f"FREE_CAP_EFFECTIVE_AT = {G.SENTINEL}")),
    ):
        root, api, acc = _gate_tree(tmp_path / f"m{id(mutate)}", G, day)
        argv = ["--publish-day", day, "--api-dir", str(api), "--account-dir", str(acc),
                "--plugin-dir", str(root)]
        mutate()
        assert G.main(argv) == 1


def test_free_cap_at_switches_exactly_at_d(window):
    d = T.FREE_CAP_EFFECTIVE_AT
    assert T.free_cap_at(d - 0.001) == WINDOW
    assert T.free_cap_at(d) == FINAL
    assert T.cap_label(WINDOW) == "5 MB" and T.cap_label(FINAL) == T.free_cap_label()


# ----------------------------------------------------------------------
# T21, T22, T27, T28: the clamp honors the window on the server's word only
# ----------------------------------------------------------------------

def test_t21_existing_account_over_final_cap_is_allowed_and_warned_once(tmp_path, window):
    size = int(1.6 * MIB)
    srv = Server(EXISTING)
    g = _gate(tmp_path, size, srv)
    g.check(100)                                   # allowed
    assert len(srv.calls) == 1                     # the crossing write asks the server
    g.check(100)                                   # later writes: from the cache
    assert len(srv.calls) == 1
    st: dict = ST.default_state()
    now = time.time()
    used = g.cap_change_due(now)
    assert used == size
    first = R.cap_change_line(st, "t", now, used_bytes=used)
    assert first and first.endswith("Stop this notice: sibyl reminders cap off")
    assert R.cap_change_line(st, "t", now + 3600, used_bytes=used) is None       # same day
    assert R.cap_change_line(st, "t", now + DAY, used_bytes=used)                # next day


def test_t22_window_ceiling_is_5_mb_and_the_refusal_names_it(tmp_path, window):
    size = int(5.1 * MIB)
    for answer in ({"ok": False, "tier": "free", "cap_bytes": WINDOW, "cap_basis": "content"},
                   EXISTING):
        g = _gate(tmp_path, size, Server(answer), name=f"t22-{answer['ok']}.json")
        with pytest.raises(CapExceededError) as ei:
            g.check(100)
        assert ei.value.cap == WINDOW
        msg = str(ei.value)
        assert "the Free plan stores up to 5 MB" in msg and "up to 1.5 MB" not in msg
        assert "Nothing was deleted" in msg


def test_t27_crossing_write_reports_its_size_and_carries_the_line(tmp_path, window):
    size = [int(1.4 * MIB)]
    srv = Server(EXISTING)
    g = _gate(tmp_path, lambda: size[0], srv)
    g.check(200 * 1024)                            # 1.4 MiB + 200 KB crosses 1.5 MiB
    assert len(srv.calls) == 1
    assert srv.calls[0]["current_size_bytes"] == int(1.4 * MIB)
    size[0] += 200 * 1024
    st = ST.default_state()
    assert R.cap_change_line(st, "t", time.time(), used_bytes=g.cap_change_due())


def test_t28_under_final_cap_no_call_no_line_before_and_after_d(tmp_path, monkeypatch):
    for d in (time.time() + 20 * DAY, time.time() - DAY):
        monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", d)
        srv = Server(EXISTING)
        g = _gate(tmp_path, FINAL - 10_000, srv, name=f"t28-{int(d)}.json")
        g.check(1000)
        assert srv.calls == []
        assert g.cap_change_due() is None


def test_t29_paid_never_line_never_refused(tmp_path, monkeypatch):
    for d in (time.time() + 20 * DAY, time.time() - DAY):
        monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", d)
        srv = Server({"ok": True, "tier": "pro", "cap_bytes": None})
        g = _gate(tmp_path, 50 * MIB, srv, ent_tier="pro", name=f"t29-{int(d)}.json")
        g.check(10_000)
        g.check(10_000)
        assert g.cap_change_due() is None


# ----------------------------------------------------------------------
# T23, T26, T47: after D, and new accounts
# ----------------------------------------------------------------------

def test_t23_after_d_cached_window_answer_is_clamped_and_refused(tmp_path, closed):
    size = int(1.6 * MIB)
    srv = Server({"ok": False, "tier": "free", "cap_bytes": FINAL})
    g = _gate(tmp_path, size, srv, cache_entry=_cached(WINDOW, age=3 * DAY))
    with pytest.raises(CapExceededError) as ei:
        g.check(100)
    assert ei.value.cap == FINAL
    assert str(ei.value).startswith("Your memory holds 1.6 MB and the Free plan stores up to 1.5 MB.")
    assert "sibyl memory purge" in str(ei.value) and "sibyl upgrade" in str(ei.value)
    assert g.cap_change_due() is None              # no nag after D


def test_t26_backdated_clock_is_overruled_by_the_entitlement_server_clock(tmp_path, monkeypatch):
    """Local clock before D, but the entitlement gate's rollback-proof server
    clock (EntitlementGate.server_now) is past D: closed. The gate side is
    test_cap_fixround_2026_12_14::test_server_now_survives_a_clock_moved_back."""
    d = time.time() + 20 * DAY
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", d)
    size = int(1.6 * MIB)
    g = _gate(tmp_path, size, Server(EXISTING), server_now=d + 3600)
    with pytest.raises(CapExceededError) as ei:
        g.check(100)
    assert ei.value.cap == FINAL
    assert g.cap_change_due() is None


def test_t47_new_account_is_held_at_final_cap_and_never_warned(tmp_path, window):
    size = int(1.6 * MIB)
    srv = Server(NEW_OVER)
    g = _gate(tmp_path, size, srv)
    with pytest.raises(CapExceededError) as ei:
        g.check(100)
    assert "stores up to 1.5 MB" in str(ei.value)
    assert TierCache(tmp_path / "tc.json").load().cap_bytes == FINAL
    assert g.cap_change_due() is None              # never the line
    srv.answer = None                              # later, offline: refused from the cache
    with pytest.raises(CapExceededError):
        g.check(100)


def test_window_never_raises_a_cap_the_server_did_not_grant(tmp_path, window):
    """A cached Free cap of 1,572,864 stays 1,572,864 inside the window."""
    g = _gate(tmp_path, int(1.55 * MIB), Server(None), cache_entry=_cached(FINAL))
    with pytest.raises(CapExceededError):
        g.check(100)
    assert g.current_cap() == FINAL


def test_custom_cap_is_not_windowed(tmp_path, window):
    cache = TierCache(tmp_path / "c.json")
    g = CapGate(account_id=ACCT, session_token="s", db_size_fn=lambda: 900_000,
                cache=cache, check_fn=Server(EXISTING), cap_bytes=800_000)
    with pytest.raises(CapExceededError):
        g.check(10)


# ----------------------------------------------------------------------
# T24, T24a, T25, T48: offline
# ----------------------------------------------------------------------

def test_t24_offline_existing_account_with_recent_cache_is_allowed(tmp_path, window):
    g = _gate(tmp_path, int(1.6 * MIB), Server(None), cache_entry=_cached(WINDOW, age=3 * DAY))
    g.check(100)


def test_t24a_offline_no_cache_refused_at_final_cap_then_allowed_online(tmp_path, window):
    srv = Server(None)
    g = _gate(tmp_path, int(1.6 * MIB), srv)
    with pytest.raises(CapExceededError) as ei:
        g.check(100)
    assert ei.value.cap == FINAL and "can't be reached" in str(ei.value)
    srv.answer = EXISTING                          # online again: the server's word
    g.check(100)


def test_t25_offline_after_d_no_cache_refused(tmp_path, closed):
    g = _gate(tmp_path, int(1.6 * MIB), Server(None))
    with pytest.raises(CapExceededError) as ei:
        g.check(100)
    assert ei.value.cap == FINAL and "Reconnect" in str(ei.value)


def test_t48_new_account_offline_at_first_crossing_is_refused(tmp_path, window):
    g = _gate(tmp_path, int(1.6 * MIB), Server(None))
    with pytest.raises(CapExceededError):
        g.check(100)


# ----------------------------------------------------------------------
# Builder check 4: the in-transaction recheck honors the same 14 days
# ----------------------------------------------------------------------

def test_recheck_honors_the_14_day_offline_rule(tmp_path, window):
    size = int(1.6 * MIB)
    g = _gate(tmp_path, size, Server(None), cache_entry=_cached(WINDOW, age=10 * DAY))
    g.check(100)                                   # offline branch: 10-day cache honored
    g.check_total_local(size + 100)                # the recheck agrees (was: 7 days only)
    g2 = _gate(tmp_path, size, Server(None), cache_entry=_cached(WINDOW, age=15 * DAY),
               name="old.json")
    with pytest.raises(CapExceededError):
        g2.check_total_local(size + 100)


def test_recheck_never_honors_a_cache_past_its_server_expiry(tmp_path, window):
    e = _cached(WINDOW, age=DAY)
    e.server_expires_at = time.time() - 60
    g = _gate(tmp_path, int(1.6 * MIB), Server(None), cache_entry=e)
    with pytest.raises(CapExceededError):
        g.check_total_local(int(1.6 * MIB))


# ----------------------------------------------------------------------
# T30, T49: the line ignores reminders:false and quiet; its shape
# ----------------------------------------------------------------------

def test_t30_line_ignores_reminders_off_and_quiet(window):
    st = ST.default_state()
    st["reminders"], st["quiet"] = False, True
    assert R.cap_change_line(st, "t", time.time(), used_bytes=int(1.6 * MIB))
    t = ST.tenant(st, "t")
    t["writes_since_save"] = 40
    assert R.save_reminder(st, "t", time.time(), pro=False) is None       # still silent


def test_t49_line_text_length_and_figures(window, monkeypatch):
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", calendar.timegm((2027, 9, 19, 0, 0, 0)))  # long month
    used = int(2.2 * MIB)
    line = R.cap_change_text(used)
    assert len(line) <= 240, len(line)
    # Two decimals, the account app's own figures (formatBytes / freeAmount).
    assert line == ("Sibyl Memory: you hold 2.20 MB. From September 19, 2027 Free stores up to 1.5 MB; "
                    "after that, new writes are held until you free 0.70 MB or upgrade. Nothing is "
                    "deleted. Details: sibyl status. Stop this notice: sibyl reminders cap off")
    for used in (FINAL + 1, int(1.55 * MIB), int(4.99 * MIB), 9_999 * MIB):
        assert len(R.cap_change_text(used)) <= 240
    assert "free 0.01 MB" in R.cap_change_text(FINAL + 1)                # never "free 0.00 MB"
    # The integrated-test case: app said "Free 0.51 MB", the plugin "0.6 MB".
    assert "free 0.51 MB" in R.cap_change_text(2 * MIB + 700)
    assert "\u2014" not in line and "\u2013" not in line


def test_opt_out_survives_the_state_file_round_trip(tmp_path, window):
    store = ST.LifecycleState(tmp_path)
    store.update(lambda st: st.__setitem__("cap_notice", False))
    st = store.load()
    assert st["cap_notice"] is False
    assert R.cap_change_line(st, "t", time.time(), used_bytes=2 * MIB) is None
    store.update(lambda st: R.cap_change_line(st.__setitem__("cap_notice", True) or st, "t",
                                              time.time(), used_bytes=2 * MIB))
    assert isinstance(store.load()["tenants"]["t"]["cap_change_shown_at"], float)


def test_line_is_none_after_d_and_under_cap(closed):
    st = ST.default_state()
    assert R.cap_change_line(st, "t", time.time(), used_bytes=2 * MIB) is None
    assert R.cap_change_pending(st, "t", time.time()) is False


# ----------------------------------------------------------------------
# T11, T39: an over-cap store keeps working, nothing deleted
# ----------------------------------------------------------------------

def _fill(c: MemoryClient, target: int) -> None:
    i = 0
    while aggregate_db_size(c.storage.db_path) < target:
        c.set_entity("bulk", f"e{i:04d}", {"text": f"{i} " + "lorem ipsum dolor sit amet " * 3600})
        i += 1


def _over_cap_client(tmp_path: Path, answer: dict, target: int = int(1.6 * MIB)) -> tuple:
    db = tmp_path / "memory.db"
    c = MemoryClient.local(db, entitlement_gate=NullEntitlementGate())
    c._cap_gate = CapGate(account_id=None, session_token=None, db_size_fn=lambda: 0,
                          cap_bytes=10 ** 9, cache=TierCache(tmp_path / "fill.json"))
    _fill(c, target)
    c.set_entity("people", "ada", {"note": "short-lived " * 200})
    c.set_state("focus", {"now": "x" * 4000})
    c.set_reference("doc/a", "reference body " * 300)
    srv = Server(answer)
    c._cap_gate = CapGate(account_id=ACCT, session_token="s",
                          db_size_fn=lambda: aggregate_db_size(db, primary_bytes=c._primary_bytes()),
                          local_tier_hint="free", cache=TierCache(tmp_path / "tc.json"), check_fn=srv)
    return c, db, srv


def _counts(db: Path) -> dict:
    con = sqlite3.connect(str(db))
    try:
        return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("entities", "state_documents", "reference_documents", "journal_events",
                          "archived_entities")}
    finally:
        con.close()


def test_t11_over_cap_store_reads_deletes_shrinks_backs_up_and_compacts(tmp_path, closed):
    from sibyl_memory_client import backup_store, restore_store
    c, db, srv = _over_cap_client(tmp_path, {"ok": False, "tier": "free", "cap_bytes": FINAL})
    before = _counts(db)
    with pytest.raises(CapExceededError) as ei:
        c.set_entity("people", "new", {"note": "one more"})
    assert str(ei.value).startswith("Your memory holds ") and "stores up to 1.5 MB" in str(ei.value)
    assert _counts(db) == before                                         # nothing written, nothing lost
    assert c.get_entity("people", "ada")
    assert c.search("lorem", limit=5)
    assert c.list_entities(category="bulk", limit=3)
    calls = len(srv.calls)
    c.set_entity("people", "ada", {"note": "shorter"})                   # shrinking update
    c.set_state("focus", {"now": "y"})
    c.set_reference("doc/a", "short")
    c.set_entity("people", "ada", {"note": "shortez"})                   # equal size: allowed
    assert len(srv.calls) == calls                                       # no server call for those
    with pytest.raises(CapExceededError):
        c.set_entity("people", "ada", {"note": "grows " * 400})          # growing update: refused
    assert c.delete_entity("bulk", "e0000")
    bk = backup_store(c.storage)
    c.storage.compact()
    c.storage.close()
    res = restore_store(db, bk["path"])
    assert res["check"]["ok"]


def test_t39_purge_enough_then_write_with_no_network(tmp_path, closed):
    c, db, srv = _over_cap_client(tmp_path, {"ok": False, "tier": "free", "cap_bytes": FINAL})
    with pytest.raises(CapExceededError):
        c.set_entity("people", "new", {"note": "one more"})
    for i in range(12):
        c.archive_entity("bulk", f"e{i:04d}")
    # Archiving frees nothing; purging does.
    with pytest.raises(CapExceededError):
        c.set_entity("people", "new", {"note": "one more"})
    res = c.purge_archived()
    assert res["rows"] == 12 and res["bytes_freed"] > 12 * 90_000
    calls = len(srv.calls)
    c.set_entity("people", "new", {"note": "one more"})
    assert len(srv.calls) == calls                                       # under the cap: local


# ----------------------------------------------------------------------
# T35, T36, T41 (client part): purge_archived
# ----------------------------------------------------------------------

def _plain(tmp_path: Path) -> MemoryClient:
    return MemoryClient.local(tmp_path / "p.db", entitlement_gate=NullEntitlementGate())


def test_t35_purge_deletes_only_archived_rows_and_frees_their_metered_size(tmp_path):
    from sibyl_memory_client.usage import read_usage, size_expr
    c = _plain(tmp_path)
    for i in range(3):
        c.set_entity("keep", f"a{i}", {"v": "active " * 50})
    for i in range(4):
        c.set_entity("gone", f"z{i}", {"v": "forgotten " * 80})
        c.archive_entity("gone", f"z{i}", reason="old")
    c.write_event(acted={"kind": "note"})
    with c.storage.connection() as conn:
        archived = conn.execute(
            f"SELECT SUM({size_expr('archived_entities')}) FROM archived_entities").fetchone()[0]
        counter = read_usage(conn)
    res = c.purge_archived()
    assert res == {"rows": 4, "bytes_freed": archived}
    with c.storage.connection() as conn:
        assert read_usage(conn) == counter - archived
        assert conn.execute("SELECT COUNT(*) FROM archived_entities").fetchone()[0] == 0
    assert len(c.list_entities(category="keep")) == 3
    assert c.read_events(limit=5)
    assert c.purge_archived() == {"rows": 0, "bytes_freed": 0}


def test_t36_purge_one_memory_keeps_the_active_namesake_and_its_links(tmp_path):
    from sibyl_memory_client.client import entity_ref
    c = _plain(tmp_path)
    c.set_entity("org", "acme", {"v": 1})
    c.set_entity("people", "bob", {"v": 1})
    c.set_entity("people", "ada", {"v": 1})
    c.link(entity_ref("people", "ada"), entity_ref("org", "acme"), "works_at")   # about ada v1
    c.archive_entity("people", "ada")
    c.set_entity("people", "ada", {"v": 2})
    c.archive_entity("people", "ada")
    c.set_entity("people", "ada", {"v": 3})                                      # ACTIVE
    c.link(entity_ref("people", "ada"), entity_ref("people", "bob"), "knows")    # about ada v3
    c.archive_entity("people", "bob")
    res = c.purge_archived("people", "ada")
    assert res["rows"] == 2
    assert c.get_entity("people", "ada")["body"] == {"v": 3}
    edges = c.neighbors(entity_ref("people", "ada"), direction="out")["edges"]
    # Spec 14.2: with an active namesake, purge leaves every link alone, the
    # one written about the forgotten v1 included ("Active memories are not
    # touched"). That edge still reads as stale against the active row.
    assert {e["relation"] for e in edges} == {"knows", "works_at"}
    assert {e["relation"]: bool(e.get("stale")) for e in edges} == {"knows": False, "works_at": True}
    with c.storage.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_links").fetchone()[0] == 2
    with c.storage.connection() as conn:
        left = conn.execute("SELECT name FROM archived_entities").fetchall()
    assert [r[0] for r in left] == ["bob"]                                       # another memory untouched


def test_purge_without_active_namesake_removes_its_links(tmp_path):
    from sibyl_memory_client.client import entity_ref
    c = _plain(tmp_path)
    c.set_entity("org", "acme", {"v": 1})
    c.set_entity("people", "cy", {"v": 1})
    c.link(entity_ref("people", "cy"), entity_ref("org", "acme"), "works_at")
    c.link(entity_ref("org", "acme"), entity_ref("people", "cy"), "employs")
    c.archive_entity("people", "cy")
    assert c.neighbors(entity_ref("org", "acme"), direction="both")["edges"]     # kept by archive
    c.purge_archived()
    assert c.neighbors(entity_ref("org", "acme"), direction="both")["edges"] == []


def test_purge_is_tenant_scoped_and_validates_arguments(tmp_path):
    from sibyl_memory_client.exceptions import ValidationError
    c = _plain(tmp_path)
    c.set_entity("n", "a", {"v": 1})
    c.archive_entity("n", "a")
    other = MemoryClient.local(tmp_path / "p.db", tenant_id="other", entitlement_gate=NullEntitlementGate())
    other.set_entity("n", "a", {"v": 1})
    other.archive_entity("n", "a")
    assert c.purge_archived()["rows"] == 1
    with other.storage.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM archived_entities").fetchone()[0] == 1
    with pytest.raises(ValidationError):
        c.purge_archived("n")


def test_t41_purged_text_leaves_the_file_the_wal_and_every_index(tmp_path):
    secret = "QUOKKA-PURGE-7781"
    c = _plain(tmp_path)
    for i in range(30):
        c.set_entity("keep", f"k{i}", {"v": f"ordinary text {i}"})
    c.set_entity("gone", "x", {"v": f"{secret} words about the purged memory"})
    c.archive_entity("gone", "x", reason=f"reason {secret}")
    c.purge_archived()
    res = c.storage.compact()
    c.storage.close()
    assert res["wal_truncated"] and all(res["indexes_scrubbed"].values())
    db = tmp_path / "p.db"
    for p in (db, Path(str(db) + "-wal")):
        if p.exists():
            assert secret.encode() not in p.read_bytes(), p
    con = sqlite3.connect(str(db))
    try:
        fts = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE '%fts5%'")]
        assert fts
        for t in fts:
            hits = con.execute(f"SELECT COUNT(*) FROM {t} WHERE {t} MATCH ?",
                               ('"quokka"',)).fetchone()[0] if "shadow" not in t else 0
            assert hits == 0, t
    finally:
        con.close()
