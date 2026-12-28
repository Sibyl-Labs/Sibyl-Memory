"""Free cap cutover, CLI side (cap cutover spec 13.4 and 14; rulings R5, O1).

`sibyl reminders cap off|on`, the daily cap-change line on every surface that
shares the lifecycle throttle (Claude Code hook, MCP and Hermes notices, a CLI
write), the unthrottled `sibyl status` rows and its one zero-delta
/check-write, and `sibyl memory purge`. The window date is injected (the
conftest pins it in the past; ``window`` moves it 20 days ahead); nothing here
depends on the wall clock against the baked date.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client import _capcheck
from sibyl_memory_client import tiers as T
from sibyl_memory_client._capcheck import CapGate, TierCache, TierCacheEntry
from sibyl_memory_client.lifecycle import state as ST
from sibyl_memory_client.lifecycle.notices import ProcessNotices
from sibyl_memory_client.testing import NullEntitlementGate, install_entitled_home
from sibyl_memory_cli import cli
from sibyl_memory_cli import hooks as H

from conftest import assert_convention

MIB = 1024 * 1024
FINAL = 1_572_864
WINDOW = 5_242_880
DAY = 86400
STOP = "Stop this notice: sibyl reminders cap off"


@pytest.fixture
def sm() -> Path:
    return Path.home() / ".sibyl-memory"


@pytest.fixture
def window(monkeypatch, entitled_home, test_signer):
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", time.time() + 20 * DAY)
    # An EXISTING account's token: the api signs the window cap for it (wireCap).
    install_entitled_home(entitled_home.parent, test_signer, cap=WINDOW)
    from sibyl_memory_client import _entitlement
    monkeypatch.setattr(_entitlement, "http_refresh", test_signer.refresh_fn(cap=WINDOW))


@pytest.fixture
def closed(monkeypatch):
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", time.time() - DAY)


@pytest.fixture
def server(monkeypatch):
    """/check-write (client transport and the CLI's own http_request) and
    /access. ``state["answer"]`` is the /check-write answer."""
    state = {"answer": {"ok": True, "tier": "free", "cap_bytes": WINDOW, "cap_basis": "content"},
             "checks": [], "paths": []}

    def check_write(url, payload, timeout=4.0):
        state["checks"].append(dict(payload))
        return dict(state["answer"])
    monkeypatch.setattr(_capcheck, "_default_check_write_fn", check_write)

    def http(method, path, *, body=None, timeout=15.0, headers=None):
        state["paths"].append(path)
        if path == "/api/plugin/check-write":
            return check_write(path, body or {})
        if path == "/api/plugin/access":
            return {"ok": True, "tier": "free", "source": "free", "cap_bytes": WINDOW}
        raise cli.HttpError(0, {}, "offline")
    monkeypatch.setattr(cli, "http_request", http)
    monkeypatch.setenv("SIBYL_MEMORY_TELEMETRY", "0")
    monkeypatch.setenv("NO_COLOR", "1")
    return state


def _creds(sm: Path) -> dict:
    return json.loads((sm / "credentials.json").read_text())


def _tenant(sm: Path) -> str:
    c = _creds(sm)
    return c.get("tenant_id") or c["account_id"]


def _acct(sm: Path) -> list[str]:
    return ["--credentials", str(sm / "credentials.json"), "--db", str(sm / "memory.db"),
            "--tier-cache", str(sm / "tier_cache.json")]


def _seed(sm: Path, target: int = int(1.6 * MIB), archived: int = 0) -> int:
    """A store of ``target`` content bytes for this account, written past any cap."""
    c = MemoryClient.local(sm / "memory.db", tenant_id=_tenant(sm), entitlement_gate=NullEntitlementGate())
    c._cap_gate = CapGate(account_id=None, session_token=None, db_size_fn=lambda: 0, cap_bytes=10 ** 9,
                          cache=TierCache(sm / "seed_cache.json"))
    i = 0
    from sibyl_memory_client._capcheck import aggregate_db_size
    while aggregate_db_size(sm / "memory.db") < target:
        c.set_entity("bulk", f"e{i:04d}", {"text": "lorem ipsum dolor sit amet " * 3600})
        i += 1
    for j in range(archived):
        c.set_entity("gone", f"z{j}", {"text": f"forgotten {j} " * 300})
        c.archive_entity("gone", f"z{j}")
    c.storage.close()
    return aggregate_db_size(sm / "memory.db")


def _window_cache(sm: Path, cap: int = WINDOW) -> None:
    """What /check-write leaves for an EXISTING account in the window."""
    TierCache(sm / "tier_cache.json").store(TierCacheEntry(
        account_id=_creds(sm)["account_id"], tier="free", checked_at=time.time(), cap_bytes=cap,
        cap_basis="content"))


def _start_hook(home: Path, now: float) -> str:
    out = H.run_hook("session-start", json.dumps({"session_id": f"s{now}", "cwd": str(home)}),
                     home=home, now=now)
    if not out:
        return ""
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def _client(sm: Path) -> MemoryClient:
    return MemoryClient.local(str(sm / "memory.db"), tenant_id=_tenant(sm),
                              credentials_path=sm / "credentials.json")


# ----------------------------------------------------------------------
# T49, T50, T53: the line, the opt-out, the opt-in, on every surface
# ----------------------------------------------------------------------

def test_t49_hook_carries_the_line_once_a_day(sm, window, server):
    used = _seed(sm)
    _window_cache(sm)
    home = Path.home()
    now = time.time()
    first = _start_hook(home, now)
    assert first.startswith(f"Sibyl Memory: you hold {used / MIB:.2f} MB.") and first.endswith(STOP)
    assert len(first) <= 240
    assert STOP not in _start_hook(home, now + 60)                       # same day: once
    assert STOP in _start_hook(home, now + DAY + 1)                      # next day


def test_t30_hook_line_ignores_reminders_off_and_quiet(sm, window, server, capsys):
    _seed(sm)
    _window_cache(sm)
    assert cli.main(["reminders", "off"]) == 0
    ST.LifecycleState(Path.home()).update(lambda st: st.__setitem__("quiet", True))
    capsys.readouterr()
    assert STOP in _start_hook(Path.home(), time.time())


def test_t50_t53_opt_out_silences_every_surface_and_opt_in_restores(sm, window, server, capsys):
    _seed(sm)
    _window_cache(sm)
    home = Path.home()
    assert cli.main(["reminders", "cap", "off"]) == 0
    out = capsys.readouterr().out
    assert ("Cap-change notice is off on this computer. sibyl status still shows it. "
            "Turn it back on: sibyl reminders cap on") in out
    assert ST.LifecycleState(home).load()["cap_notice"] is False
    assert json.loads((home / ".sibyl-memory" / "lifecycle.json").read_text())["cap_notice"] is False
    tomorrow = time.time() + DAY + 1
    # Claude Code hook
    assert STOP not in _start_hook(home, tomorrow)
    # MCP and Hermes (the shared ProcessNotices engine both call)
    c = _client(sm)
    for harness in ("mcp", "hermes"):
        line = ProcessNotices(harness).next_notice(c, home=home, cwd=home, now=tomorrow)
        assert not line or STOP not in line
    # A CLI write
    assert cli.main(_acct(sm) + ["save", "--fact", "the cutover fact one"]) == 0
    assert STOP not in capsys.readouterr().err
    # T53: back on
    assert cli.main(["reminders", "cap", "on"]) == 0
    assert "Cap-change notice is on." in capsys.readouterr().out
    assert cli.main(["reminders"]) == 0
    out = capsys.readouterr().out
    assert "cap-change notice" in out and out.split("cap-change notice")[1].split()[0] == "on"
    assert STOP in _start_hook(home, tomorrow + DAY + 1)


def test_cli_write_carries_the_line_on_stderr_once_a_day(sm, window, server, capsys):
    _seed(sm)
    _window_cache(sm)
    assert cli.main(_acct(sm) + ["save", "--fact", "a fact for the stderr line"]) == 0
    cap = capsys.readouterr()
    assert STOP not in cap.out
    assert cap.err.strip().endswith(STOP)
    assert cli.main(_acct(sm) + ["save", "--fact", "a second fact the same day"]) == 0
    assert STOP not in capsys.readouterr().err                           # shared throttle
    # The MCP engine shares the same 24 hours: nothing again today.
    line = ProcessNotices("mcp").next_notice(_client(sm), home=Path.home(), cwd=Path.home())
    assert not line or STOP not in line


def test_a_command_that_wrote_nothing_carries_no_line(sm, window, server, capsys):
    _seed(sm)
    _window_cache(sm)
    assert cli.main(_acct(sm) + ["save", "--fact", "x fact", "--preview"]) == 0
    assert STOP not in capsys.readouterr().err


def test_new_account_never_gets_the_line(sm, window, server, capsys):
    """R1: the server never granted a window cap (cache 1.5 MB, and status's
    own zero-delta check gets the new-account answer)."""
    _seed(sm)
    _window_cache(sm, cap=FINAL)
    server["answer"] = {"ok": False, "tier": "free", "cap_bytes": FINAL}
    assert STOP not in _start_hook(Path.home(), time.time())
    rc = cli.main(_acct(sm) + ["status"])
    assert rc == 0 and "Cap change" not in capsys.readouterr().out


# ----------------------------------------------------------------------
# T51, T52 and the status rows
# ----------------------------------------------------------------------

def test_t51_status_row_is_unthrottled_and_ignores_the_opt_out(sm, window, server, capsys):
    used = _seed(sm, archived=3)
    _window_cache(sm)
    cli.main(["reminders", "cap", "off"])
    capsys.readouterr()
    for _ in range(2):
        server["checks"].clear()
        assert cli.main(_acct(sm) + ["status"]) == 0
        out = capsys.readouterr().out
        row = next(ln for ln in out.splitlines() if ln.strip().startswith("Cap change"))
        assert (f"1.5 MB from {T.free_cap_effective_date()} · you hold "
                f"{used / MIB:.2f} MB · free") in row and row.endswith("or upgrade")
        assert "Memory used" in out and "% of 1.5 MB free cap" in out and "DB size" not in out
        assert "forgotten" in out and "3 memories" in out and "sibyl memory purge frees it" in out
        # One zero-delta /check-write per status run, reporting the content size.
        assert len(server["checks"]) == 1
        assert server["checks"][0]["proposed_delta_bytes"] == 0
        assert server["checks"][0]["current_size_bytes"] == used


def test_status_sends_no_check_write_for_paid_or_signed_out(sm, server):
    _seed(sm, target=200_000)
    creds = _creds(sm)
    db, tc, cred = sm / "memory.db", sm / "tier_cache.json", sm / "credentials.json"
    cli._status_report_size(db, tc, creds, "pro", cred)
    cli._status_report_size(db, tc, {k: v for k, v in creds.items() if k != "session_token"}, "free", cred)
    cli._status_report_size(sm / "missing.db", tc, creds, "free", cred)
    assert server["checks"] == []
    cli._status_report_size(db, tc, creds, "free", cred)
    assert len(server["checks"]) == 1


def test_t52_after_d_opt_out_set_write_is_refused_with_the_full_message(sm, closed, server, capsys):
    used = _seed(sm)
    cli.main(["reminders", "cap", "off"])
    server["answer"] = {"ok": False, "tier": "free", "cap_bytes": FINAL}
    capsys.readouterr()
    rc = cli.main(_acct(sm) + ["save", "--fact", "one more fact after the date"])
    out = capsys.readouterr().out
    assert rc != 0
    assert f"Your memory holds {used / MIB:.1f} MB and the Free plan stores up to 1.5 MB." in out
    assert "Nothing was deleted" in out and "sibyl memory purge" in out


# ----------------------------------------------------------------------
# T35 to T38: sibyl memory purge
# ----------------------------------------------------------------------

def _store(tmp_path: Path, archived: int = 4, ada: bool = False) -> Path:
    db = tmp_path / "purge" / "memory.db"
    c = MemoryClient.local(path=db, entitlement_gate=NullEntitlementGate())
    for i in range(3):
        c.set_entity("keep", f"k{i}", {"text": "active words " * 40})
    for i in range(archived):
        c.set_entity("gone", f"z{i}", {"text": f"PURGETOKEN{i} " + "old words " * 60})
        c.archive_entity("gone", f"z{i}")
    if ada:
        for v in (1, 2):
            c.set_entity("people", "ada", {"v": v})
            c.archive_entity("people", "ada")
        c.set_entity("people", "ada", {"v": 3})
    c.storage.close()
    return db


def _memory(capsys, db: Path, *argv: str) -> tuple[int, str, str]:
    rc = cli.main(["--db", str(db), "memory", *argv])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def _rows(db: Path, table: str) -> int:
    con = sqlite3.connect(str(db))
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def test_t35_purge_all(tmp_path, capsys, monkeypatch):
    db = _store(tmp_path)
    from sibyl_memory_client.storage import Storage
    ran = []
    real = Storage.compact
    monkeypatch.setattr(Storage, "compact", lambda self: ran.append(1) or real(self))
    rc, out, err = _memory(capsys, db, "purge", "--yes")
    assert rc == 0, out
    assert "Purged." in out and "4 forgotten memories" in out and "cap room freed" in out
    assert "memory used" in out and "file size" in out and ", was " in out
    assert ran == [1]
    assert _rows(db, "archived_entities") == 0 and _rows(db, "entities") == 3
    assert b"PURGETOKEN" not in db.read_bytes()
    h = assert_convention(out, err)
    assert h["next"] == "done"


def test_t35_purge_json(tmp_path, capsys):
    db = _store(tmp_path, archived=2)
    rc, out, _ = _memory(capsys, db, "purge", "--yes", "--json")
    doc = json.loads(out)
    assert rc == 0 and doc["ok"] and doc["rows"] == 2 and doc["bytes_freed"] > 0
    assert {"before_bytes", "after_bytes", "content_bytes", "wal_truncated", "indexes_scrubbed",
            "next", "human_action"} <= set(doc)


def test_t36_purge_one_memory_keeps_the_active_one(tmp_path, capsys):
    db = _store(tmp_path, archived=1, ada=True)
    rc, out, err = _memory(capsys, db, "purge", "people", "ada", "--yes")
    assert rc == 0 and "2 forgotten memories" in out
    con = sqlite3.connect(str(db))
    try:
        assert json.loads(con.execute("SELECT body FROM entities WHERE name='ada'").fetchone()[0]) == {"v": 3}
        assert [r[0] for r in con.execute("SELECT name FROM archived_entities")] == ["z0"]
    finally:
        con.close()
    rc, out, _ = _memory(capsys, db, "purge", "people", "nobody", "--yes")
    assert rc == 0 and "No forgotten memory named people/nobody. Nothing was deleted." in out


def test_t37_nothing_to_purge(tmp_path, capsys, monkeypatch):
    db = _store(tmp_path, archived=0)
    from sibyl_memory_client.storage import Storage
    monkeypatch.setattr(Storage, "compact", lambda self: pytest.fail("compact ran"))
    rc, out, err = _memory(capsys, db, "purge")
    assert rc == 0 and "Nothing to purge. No forgotten memories in this store." in out
    assert assert_convention(out, err)["next"] == "done"


def test_t38_not_a_terminal_without_yes_deletes_nothing(tmp_path, capsys):
    db = _store(tmp_path)
    rc, out, err = _memory(capsys, db, "purge")
    assert rc == 1 and _rows(db, "archived_entities") == 4
    assert "Permanently deletes every forgotten (archived) memory" in out
    assert "4 memories" in out and "of your cap" in out
    h = assert_convention(out, err)
    assert h["next"].endswith("memory purge --yes")
    assert h["human"].startswith("purging permanently deletes forgotten memories")


def test_purge_usage_error_and_no_store(tmp_path, capsys):
    db = _store(tmp_path)
    rc, out, _ = _memory(capsys, db, "purge", "people")
    assert rc == 1 and "Usage: sibyl memory purge [<category> <name>] [--yes]" in out
    rc, out, _ = _memory(capsys, tmp_path / "none.db", "purge", "--yes")
    assert rc == 1 and "No memory store at" in out


def test_check_shows_the_forgotten_row(tmp_path, capsys):
    db = _store(tmp_path, archived=2)
    rc, out, _ = _memory(capsys, db, "check")
    assert rc == 0 and "2 memories" in out and "sibyl memory purge frees it" in out


def test_help_strings(capsys):
    with pytest.raises(SystemExit):
        cli.main(["memory", "purge", "--help"])
    out = capsys.readouterr().out
    assert "Permanently delete forgotten (archived) memories to free space, then compact." in out
    with pytest.raises(SystemExit):
        cli.main(["memory", "compact", "--help"])
    assert "sibyl memory purge deletes forgotten ones" in capsys.readouterr().out
