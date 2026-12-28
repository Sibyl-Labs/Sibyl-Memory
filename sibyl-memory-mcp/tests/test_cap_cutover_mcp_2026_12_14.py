"""Free cap cutover, MCP side (cap cutover spec 13.4 and 14; T40, T49, T50).

The daily cap-change line rides the existing ``notice`` key after the account
notice; ``sibyl reminders cap off`` (``cap_notice: false``) silences it; the
tool list stays at 15 with no purge tool and ``memory_forget`` still archives.
The window date is injected, never read from the wall clock.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from mcp.types import CallToolRequest

import sibyl_memory_mcp.server as server
from sibyl_memory_client import MemoryClient
from sibyl_memory_client import client as client_mod
from sibyl_memory_client import tiers as T
from sibyl_memory_client._capcheck import CapGate, TierCache, TierCacheEntry, aggregate_db_size
from sibyl_memory_client.lifecycle import notices as N
from sibyl_memory_client.lifecycle import state as ST
from sibyl_memory_client.testing import NullEntitlementGate, install_entitled_home

MIB = 1024 * 1024
WINDOW = 5_242_880
STOP = "Stop this notice: sibyl reminders cap off"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path, entitled_test_home, test_signer):
    client_mod._NOTICE_SHOWN.clear()
    # An EXISTING account's token: the api signs the window cap for it (wireCap).
    install_entitled_home(entitled_test_home.parent, test_signer, cap=WINDOW)
    from sibyl_memory_client import _entitlement
    monkeypatch.setattr(_entitlement, "http_refresh", test_signer.refresh_fn(cap=WINDOW))
    monkeypatch.setenv("SIBYL_MEMORY_TELEMETRY", "0")
    monkeypatch.setattr(server, "_LIFECYCLE", N.ProcessNotices("mcp"))
    monkeypatch.setattr(server, "_HOST_CACHE", {})
    monkeypatch.setattr(T, "FREE_CAP_EFFECTIVE_AT", time.time() + 20 * 86400)
    from sibyl_memory_client import _capcheck
    monkeypatch.setattr(_capcheck, "_default_check_write_fn",
                        lambda url, payload, timeout=4.0: {"ok": True, "tier": "free", "cap_bytes": WINDOW,
                                                            "cap_basis": "content"})
    cwd = tmp_path / "work"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    yield
    client_mod._NOTICE_SHOWN.clear()


def _call(handler, name, args):
    res = asyncio.run(handler(CallToolRequest(method="tools/call",
                                              params={"name": name, "arguments": args})))
    root = res.root
    return root.isError, (root.content[0].text if root.content else "")


def _over_window_store(home: Path) -> None:
    """An EXISTING account over 1.5 MB in the window: 1.6 MB stored, and the
    server's window answer in the tier cache."""
    creds = json.loads((home / "credentials.json").read_text())
    tid = creds.get("tenant_id") or creds["account_id"]
    db = home / "memory.db"
    c = MemoryClient.local(db, tenant_id=tid, entitlement_gate=NullEntitlementGate())
    c._cap_gate = CapGate(account_id=None, session_token=None, db_size_fn=lambda: 0,
                          cap_bytes=10 ** 9, cache=TierCache(home / "seed.json"))
    i = 0
    while aggregate_db_size(db) < int(1.6 * MIB):
        c.set_entity("bulk", f"e{i}", {"text": "lorem ipsum dolor sit amet " * 3600})
        i += 1
    c.storage.close()
    TierCache(home / "tier_cache.json").store(TierCacheEntry(
        account_id=creds["account_id"], tier="free", checked_at=time.time(), cap_bytes=WINDOW,
        cap_basis="content"))


def test_t40_tool_list_is_15_with_no_purge_and_forget_still_archives(entitled_test_home):
    tools = asyncio.run(server.build_server().list_tools())
    names = {t.name for t in tools}
    assert len(tools) == 15 and not any("purge" in n for n in names)
    handler = server.build_server()._mcp_server.request_handlers[CallToolRequest]
    _call(handler, "memory_remember", {"category": "people", "name": "ada", "body": {"v": 1}})
    err, text = _call(handler, "memory_forget", {"category": "people", "name": "ada"})
    assert not err and json.loads(text)["archived"] == {"category": "people", "name": "ada"}


def test_t49_t50_the_line_rides_the_notice_key_once_a_day_and_the_opt_out_stops_it(entitled_test_home):
    _over_window_store(entitled_test_home)
    handler = server.build_server()._mcp_server.request_handlers[CallToolRequest]
    err, text = _call(handler, "memory_recall", {"category": "bulk", "name": "e0"})
    assert not err
    notice = json.loads(text).get("notice", "")
    assert notice.startswith("Sibyl Memory: you hold ") and notice.endswith(STOP) and len(notice) <= 240
    err, text = _call(handler, "memory_recall", {"category": "bulk", "name": "e1"})
    assert STOP not in json.loads(text).get("notice", "")                     # once a day
    # Next day, opted out: nothing.
    ST.LifecycleState().update(lambda st: st.__setitem__("cap_notice", False))
    ST.LifecycleState().update(
        lambda st: ST.tenant(st, next(iter(st["tenants"]))).__setitem__("cap_change_shown_at", time.time() - 2 * 86400))
    server._LIFECYCLE = N.ProcessNotices("mcp")
    err, text = _call(handler, "memory_recall", {"category": "bulk", "name": "e2"})
    assert STOP not in json.loads(text).get("notice", "")
    # Back on: the line returns.
    ST.LifecycleState().update(lambda st: st.__setitem__("cap_notice", True))
    err, text = _call(handler, "memory_recall", {"category": "bulk", "name": "e3"})
    assert json.loads(text).get("notice", "").endswith(STOP)


def test_cap_exceeded_recovery_points_at_the_terminal_purge():
    from mcp.server.fastmcp.exceptions import ToolError
    from sibyl_memory_client.exceptions import CapExceededError
    with pytest.raises(ToolError) as ei:
        server._err(CapExceededError("over", current_size=2, cap=1))
    rec = json.loads(str(ei.value))["recovery"]
    assert rec == ("Run `sibyl upgrade` to lift the 1.5 MB free-tier cap. Deleting frees room. "
                   "Forgotten memories still count until the user runs `sibyl memory purge` in a "
                   "terminal; this server cannot purge.")
