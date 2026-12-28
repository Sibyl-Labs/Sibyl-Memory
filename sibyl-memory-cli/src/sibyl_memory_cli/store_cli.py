"""`sibyl memory check | backup | backups | restore | compact | purge` (W7, R4 2026-12-08;
purge: cap cutover O1, 2026-12-14).

Store maintenance on the Storage level: no account, no network. The DB path is
resolved exactly as ``cmd_memory`` does (``--db``, then ``SIBYL_MEMORY_DB``,
then the default ``~/.sibyl-memory/memory.db``; the root parser already folds
the first two into ``args.db``).

Every stop ends with the handoff block (``_handoff.handoff``); ``--json``
documents carry ``next`` and ``human_action`` instead. Every command in a
handoff keeps the user's ``--db`` (``_sib``).
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from pathlib import Path
from typing import Any

from . import _aesthetic as a
from . import _handoff as _h

STORE_COMMANDS = ("check", "backup", "backups", "restore", "compact", "purge")


def _fmt_bytes(n: Any) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "-"
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} bytes" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _utc(ts: float | None) -> str:
    if ts is None:
        return "never"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def _sib(db_path: Path, rest: str) -> str:
    """``sibyl <rest>``, with ``--db <path>`` when the store is not the default."""
    from .cli import DEFAULT_DB_PATH
    try:
        default = Path(db_path).expanduser().resolve() == DEFAULT_DB_PATH.resolve()
    except OSError:
        default = False
    return "sibyl " + rest if default else f"sibyl --db {shlex.quote(str(db_path))} {rest}"


def last_backup(db_path: Path) -> dict | None:
    from sibyl_memory_client import list_backups
    try:
        rows = list_backups(db_path)
    except Exception:
        return None
    return rows[0] if rows else None


def _content_bytes(db_path: Path) -> int | None:
    import sqlite3
    import urllib.parse
    try:
        conn = sqlite3.connect("file:" + urllib.parse.quote(str(db_path)) + "?mode=ro",
                               uri=True, timeout=2.0)
    except sqlite3.Error:
        return None
    try:
        from sibyl_memory_client.usage import read_usage
        return read_usage(conn)
    except Exception:
        return None
    finally:
        conn.close()


def archived_summary(db_path: Path, tenant: str, category: str | None = None,
                     name: str | None = None) -> tuple[int, int] | None:
    """(forgotten rows, their metered bytes) for ``tenant``, read-only; one
    memory when ``category`` and ``name`` are given. None when the store or
    its archive table cannot be read. The byte figure is the same expression
    the usage counter uses, so it is exactly what purging frees from the cap
    (links of the purged memories aside)."""
    import sqlite3
    import urllib.parse
    try:
        conn = sqlite3.connect("file:" + urllib.parse.quote(str(db_path)) + "?mode=ro",
                               uri=True, timeout=2.0)
    except sqlite3.Error:
        return None
    try:
        from sibyl_memory_client.usage import size_expr
        sql = (f"SELECT COUNT(*), COALESCE(SUM({size_expr('archived_entities')}), 0) "
               "FROM archived_entities WHERE tenant_id = ?")
        params: list[Any] = [tenant]
        if category is not None:
            sql += " AND category = ? AND name = ?"
            params += [category, name]
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0), int(row[1] or 0)
    except Exception:
        return None
    finally:
        conn.close()


def _cred_tenant(args: argparse.Namespace) -> str:
    """The tenant ``sibyl memory`` reads: tenant_id, then account_id, then the
    default tenant, from the credentials file (as cmd_memory resolves it)."""
    from sibyl_memory_client import DEFAULT_TENANT
    from .cli import DEFAULT_CRED_PATH, read_credentials
    cred = Path(getattr(args, "credentials", None) or DEFAULT_CRED_PATH).expanduser()
    try:
        creds = read_credentials(cred) or {}
    except Exception:
        creds = {}
    return creds.get("tenant_id") or creds.get("account_id") or DEFAULT_TENANT


def forgotten_row(n: int, nbytes: int) -> str:
    """``42 memories · 380.4 KB of your cap · sibyl memory purge frees it``."""
    what = "1 memory" if n == 1 else f"{n} memories"
    return f"{what} \u00b7 {_fmt_bytes(nbytes)} of your cap \u00b7 sibyl memory purge frees it"


def _disk_bytes(db_path: Path) -> int:
    total = 0
    for p in (db_path, db_path.with_name(db_path.name + "-wal")):
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


def _emit_json(payload: dict, nxt: str, human: str | None = None) -> None:
    _h.json_handoff(payload, nxt, human)
    print(json.dumps(payload, indent=2, default=str))


def _confirm(question: str, *, yes: bool, as_json: bool, retry_cmd: str, human: str) -> bool | None:
    """True to go ahead, None when refused (the refusal is already printed and
    handed off). ``--yes`` is required when stdin is not a terminal."""
    if yes:
        return True
    if as_json or not sys.stdin.isatty():
        if as_json:
            _emit_json({"ok": False, "error": "confirmation required"}, retry_cmd, human)
        else:
            print(a.dim("  Not a terminal: re-run with --yes to go ahead."))
            _h.handoff(retry_cmd, human=human)
        return None
    answer = input(f"  {question} [y/N] ").strip().lower()
    if answer in ("y", "yes"):
        return True
    print(a.dim("  Nothing changed."))
    _h.handoff("done")
    return None


def dispatch(args: argparse.Namespace, db_path: Path) -> int:
    op = getattr(args, "mem_cmd", None)
    cmds = {"check": cmd_check, "backup": cmd_backup, "backups": cmd_backups,
            "restore": cmd_restore, "compact": cmd_compact, "purge": cmd_purge}
    if op not in cmds:
        print(a.warn_line("Usage: sibyl memory {check|backup|backups|restore|compact|purge} ..."))
        _h.handoff(_sib(db_path, "memory check"))
        return 1
    try:
        return cmds[op](args, db_path)
    except Exception as e:  # a typed client error, or anything else: never a traceback
        msg = str(e).splitlines()[0] if str(e) else type(e).__name__
        rec = getattr(e, "recovery", None)
        if getattr(args, "json", False):
            _emit_json({"ok": False, "error": msg, "recovery": rec}, _sib(db_path, "memory check"))
        else:
            print(a.warn_line(msg))
            if rec:
                print(a.dim(f"  {rec}"))
            _h.handoff(_sib(db_path, "memory check"))
        return 1


def _no_store(args: argparse.Namespace, db_path: Path) -> int:
    if getattr(args, "json", False):
        _emit_json({"ok": False, "error": f"no memory store at {db_path}"}, "sibyl status")
    else:
        print(a.warn_line(f"No memory store at {db_path}."))
        print(a.dim("  Run `sibyl status` to see every store on this machine."))
        _h.handoff("sibyl status")
    return 1


INDEX_DAMAGED = "Check: a search index is damaged. Your stored memories are intact."
DATA_DAMAGED = "Check: the database file is damaged."


def damage_line(res: dict) -> str:
    return INDEX_DAMAGED if res.get("damage") == "index" else DATA_DAMAGED


def cmd_check(args: argparse.Namespace, db_path: Path) -> int:
    from sibyl_memory_client import check_store, repair_indexes
    as_json = bool(getattr(args, "json", False))
    if not db_path.exists():
        return _no_store(args, db_path)
    repaired = None
    if getattr(args, "rebuild_index", False):
        repaired = repair_indexes(db_path)
    res = check_store(db_path, full=bool(getattr(args, "full", False)))
    lb = last_backup(db_path)
    damaged = not res.get("ok")
    index_bad = res.get("index_ok") is False or res.get("damage") == "index"
    human = None
    later: tuple = ()
    if index_bad:
        nxt = _sib(db_path, "memory check --rebuild-index")
    elif damaged:
        nxt = _sib(db_path, "memory restore --latest" if lb else "memory check --full")
        if not lb:
            human = ("the memory database is damaged and there is no backup; keep the file and "
                     "contact Sibyl Labs support before changing anything")
    else:
        nxt = "done"
        later = (_sib(db_path, "memory backup"),) if lb is None else ()
    payload = {"ok": not damaged, "db_path": str(db_path), "file_bytes": _disk_bytes(db_path),
               "content_bytes": _content_bytes(db_path), "last_backup": lb, "check": res,
               "index_rebuilt": repaired is not None, "repair": repaired}
    if as_json:
        _emit_json(payload, nxt, human)
        return 1 if damaged else 0
    print()
    print(a.eyebrow("memory store"))
    print(a.kv("path", str(db_path)))
    print(a.kv("file size", _fmt_bytes(payload["file_bytes"])))
    content = payload["content_bytes"]
    print(a.kv("stored content", _fmt_bytes(content) if content is not None else "not counted yet"))
    arch = archived_summary(db_path, _cred_tenant(args))
    if arch and arch[0]:
        print(a.kv("forgotten", forgotten_row(*arch)))
    print(a.kv("last backup", _utc(lb["mtime"]) if lb else "never"))
    if repaired is not None:
        print(a.success_line("Search indexes rebuilt from your stored memories."))
    if damaged:
        print(a.err_line(damage_line(res)))
        if res.get("damage") != "index":
            for m in (res.get("messages") or [])[:5]:
                print(a.dim(f"  {m}"))
            print(a.dim("  `sibyl memory restore --latest` restores the newest backup; the damaged"
                        if lb else "  There is no backup of this store. Keep the file as it is."))
            if lb:
                print(a.dim("  file is kept beside it."))
        _h.handoff(nxt, human=human)
        return 1
    if index_bad:
        print(a.warn_line("Check: the stored memories are intact; a search index needs a rebuild ("
                          + ", ".join(res.get("index_errors") or []) + ")."))
    else:
        print(a.success_line("Check: ok."))
    _h.handoff(nxt, human=human, later=later)
    return 0


def cmd_backup(args: argparse.Namespace, db_path: Path) -> int:
    from sibyl_memory_client import backup_store
    if not db_path.exists():
        return _no_store(args, db_path)
    res = backup_store(db_path, keep=int(getattr(args, "keep", None) or 5))
    if getattr(args, "json", False):
        _emit_json({"ok": True, **res}, "done")
        return 0
    print()
    print(a.success_line("Backup written."))
    print(a.kv("path", res["path"]))
    print(a.kv("size", _fmt_bytes(res["bytes"])))
    if res.get("removed"):
        print(a.dim(f"  Removed {len(res['removed'])} older backup(s):"))
        for r in res["removed"]:
            print(a.dim(f"    {r}"))
    _h.handoff("done")
    return 0


def cmd_backups(args: argparse.Namespace, db_path: Path) -> int:
    from sibyl_memory_client import list_backups
    rows = list_backups(db_path)
    if getattr(args, "json", False):
        _emit_json({"ok": True, "backups": rows}, "done" if rows else _sib(db_path, "memory backup"))
        return 0
    print()
    if not rows:
        print(a.dim("(no backups yet)"))
        _h.handoff(_sib(db_path, "memory backup"))
        return 0
    print(a.eyebrow(f"backups ({len(rows)}, newest first)"))
    for r in rows:
        print(a.kv(_utc(r["mtime"]), f"{r['label']}  {_fmt_bytes(r['bytes'])}  {r['path']}",
                   label_width=22))
    _h.handoff("done")
    return 0


def cmd_restore(args: argparse.Namespace, db_path: Path) -> int:
    from sibyl_memory_client import list_backups, restore_store
    from sibyl_memory_client.backup import store_counts
    as_json = bool(getattr(args, "json", False))
    if getattr(args, "latest", False):
        # Never the pre-restore safety copy (restorable by explicit path).
        rows = [r for r in list_backups(db_path) if r["label"] in ("manual", "pre-upgrade")]
        if not rows:
            human = "there is no backup of this memory store; tell me how you want to proceed"
            if as_json:
                _emit_json({"ok": False, "error": "no backup to restore"},
                           _sib(db_path, "memory check --full"), human)
            else:
                print(a.warn_line("There is no backup of this memory store."))
                _h.handoff(_sib(db_path, "memory check --full"), human=human)
            return 1
        src = Path(rows[0]["path"])
    elif getattr(args, "file", None):
        src = Path(args.file).expanduser()
    else:
        print(a.warn_line("Name a backup file, or pass --latest."))
        _h.handoff(_sib(db_path, "memory backups"))
        return 1
    try:
        counts = store_counts(src)
    except Exception:
        counts = {}
    if not as_json:
        print()
        print(a.eyebrow("restore"))
        print(a.kv("from", str(src)))
        print(a.kv("into", str(db_path)))
        print(a.kv("rows", ", ".join(f"{k} {v}" for k, v in counts.items()) or "-"))
        print(a.dim("  A safety copy of the current store is made first (label pre-restore)."))
        print(a.dim("  Memories written since that backup will be replaced."))
    which = "--latest" if getattr(args, "latest", False) else shlex.quote(str(src))
    ok = _confirm("Restore this backup?", yes=bool(getattr(args, "yes", False)), as_json=as_json,
                  retry_cmd=_sib(db_path, f"memory restore {which} --yes"),
                  human="restoring replaces the current memory store with the backup (a safety "
                        "copy is kept); confirm you want that before I run it")
    if ok is None:
        return 1
    res = restore_store(db_path, src)
    human = ("restart every agent and MCP server that uses this memory store"
             if res.get("replaced_file") else None)
    good = bool(res["check"].get("ok"))
    nxt = "done" if good else _sib(db_path, "memory check --full")
    if as_json:
        _emit_json({"ok": good, **res}, nxt, human)
        return 0 if good else 1
    print(a.success_line("Restored."))
    print(a.kv("safety copy", str(res.get("safety_backup") or "-")))
    print(a.kv("rows", ", ".join(f"{k} {v}" for k, v in (res.get("counts") or {}).items())))
    print(a.kv("check", "ok" if good else "FAILED"))
    _h.handoff(nxt, human=human)
    return 0 if good else 1


def cmd_compact(args: argparse.Namespace, db_path: Path) -> int:
    from sibyl_memory_client.storage import Storage
    as_json = bool(getattr(args, "json", False))
    if not db_path.exists():
        return _no_store(args, db_path)
    if not as_json:
        print()
        print(a.eyebrow("compact"))
        print(a.kv("store", str(db_path)))
        print(a.kv("file size", _fmt_bytes(_disk_bytes(db_path))))
        print(a.dim("  Reclaims free space, rewrites the search indexes from your memories and"))
        print(a.dim("  truncates the write-ahead log, so deleted memories leave no trace in the"))
        print(a.dim("  store's files. Other agents using this store wait while it runs."))
    ok = _confirm("Compact the store now?", yes=bool(getattr(args, "yes", False)), as_json=as_json,
                  retry_cmd=_sib(db_path, "memory compact --yes"),
                  human="compacting briefly locks the memory store for every agent using it; "
                        "confirm now is a good time")
    if ok is None:
        return 1
    st = Storage(db_path)
    try:
        res = st.compact()
    finally:
        st.close()
    scrubbed = res.get("indexes_scrubbed") or {}
    clean = bool(res.get("wal_truncated")) and all(scrubbed.values())
    # Not clean: another process held the store open (the WAL could not be
    # truncated) or an index rewrite failed. Compacting again when the other
    # agents are idle finishes the job.
    nxt = "done" if clean else _sib(db_path, "memory compact --yes")
    human = (None if clean else "another agent held the memory store open, so deleted text may "
             "still be in its write-ahead log; close other agents, then run compact again")
    if as_json:
        _emit_json({"ok": clean, **res}, nxt, human)
        return 0 if clean else 1
    print(a.success_line("Compacted.") if clean else a.warn_line("Compacted, not fully."))
    print(a.kv("before", _fmt_bytes(res["before_bytes"])))
    print(a.kv("after", _fmt_bytes(res["after_bytes"])))
    print(a.kv("stored content", _fmt_bytes(res["content_bytes"])))
    print(a.kv("search indexes", "rewritten" if all(scrubbed.values()) else "NOT all rewritten"))
    print(a.kv("write-ahead log", "truncated" if res.get("wal_truncated")
               else "NOT truncated (another process has the store open)"))
    _h.handoff(nxt, human=human)
    return 0 if clean else 1


PURGE_HUMAN = ("purging permanently deletes forgotten memories and briefly locks the memory store "
               "for every agent using it; this cannot be undone, so it is your call")
COMPACT_NOT_CLEAN = ("another agent held the memory store open, so deleted text may still be in "
                     "its write-ahead log; close other agents, then run compact again")


def _purge_tier_paid(args: argparse.Namespace) -> bool:
    """True when this computer's verified (or saved) tier is paid. Local only."""
    try:
        from sibyl_memory_client.tiers import is_paid
        from . import _account_gate as _gate
        from .cli import DEFAULT_CRED_PATH, read_credentials
        cred = Path(getattr(args, "credentials", None) or DEFAULT_CRED_PATH).expanduser()
        creds = read_credentials(cred) or {}
        return is_paid(_gate.display_tier(_gate.status_info(cred, refresh=False), creds.get("tier")))
    except Exception:
        return False


def cmd_purge(args: argparse.Namespace, db_path: Path) -> int:
    """Permanently delete forgotten (archived) memories, then compact (O1).
    Terminal only: touches ``archived_entities`` (and the links of purged
    memories) and nothing else; one confirmation covers the delete and the
    compact. No backup is taken first: it would keep the text being erased."""
    from sibyl_memory_client import MemoryClient
    from sibyl_memory_client._capcheck import aggregate_db_size
    from sibyl_memory_client.storage import Storage
    from sibyl_memory_client.testing import NullEntitlementGate
    from sibyl_memory_client.tiers import free_cap_label
    as_json = bool(getattr(args, "json", False))
    category, name = getattr(args, "category", None), getattr(args, "name", None)
    if (category is None) != (name is None):
        msg = "Usage: sibyl memory purge [<category> <name>] [--yes]"
        if as_json:
            _emit_json({"ok": False, "error": msg}, _sib(db_path, "memory purge --yes"), None)
        else:
            print(a.warn_line(msg))
            _h.handoff(_sib(db_path, "memory check"))
        return 1
    if not db_path.exists():
        return _no_store(args, db_path)
    one = category is not None
    key = f"{category}/{name}" if one else None
    tenant = _cred_tenant(args)
    summary = archived_summary(db_path, tenant, category, name)
    if summary is None:
        # Not counted read-only (a store an older client never migrated, or a
        # damaged file): open it below and let the client answer.
        summary = (-1, 0)
    n_rows, n_bytes = summary
    if n_rows == 0:
        text = (f"No forgotten memory named {key}. Nothing was deleted." if one
                else "Nothing to purge. No forgotten memories in this store.")
        if as_json:
            _emit_json({"ok": True, "rows": 0, "bytes_freed": 0, "message": text}, "done")
        else:
            print()
            print(a.dim(text) if one else text)
            _h.handoff("done")
        return 0
    retry = _sib(db_path, f"memory purge {shlex.quote(category)} {shlex.quote(name)} --yes" if one
                 else "memory purge --yes")
    if not as_json:
        print()
        print(a.eyebrow("purge"))
        print(a.kv("store", str(db_path)))
        if n_rows > 0:
            copies = "1 copy" if n_rows == 1 else f"{n_rows} copies"
            what = (f"{key} \u00b7 {copies} \u00b7 {_fmt_bytes(n_bytes)} of your cap" if one else
                    f"{'1 memory' if n_rows == 1 else f'{n_rows} memories'} \u00b7 "
                    f"{_fmt_bytes(n_bytes)} of your cap")
            print(a.kv("forgotten", what))
        lead = (f"  Permanently deletes the forgotten copies of {key}, then compacts the store so the"
                if one else
                "  Permanently deletes every forgotten (archived) memory, then compacts the store so the")
        print(a.dim(lead))
        print(a.dim("  text leaves the files. Active memories are not touched. This cannot be undone. Backups"))
        print(a.dim("  made earlier still hold these memories. Other agents using this store wait while it runs."))
    question = (f"Permanently delete the forgotten copies of {key}?" if one else
                f"Permanently delete {'1 forgotten memory' if n_rows == 1 else f'{n_rows} forgotten memories'}?"
                if n_rows > 0 else "Permanently delete every forgotten memory?")
    ok = _confirm(question, yes=bool(getattr(args, "yes", False)), as_json=as_json,
                  retry_cmd=retry, human=PURGE_HUMAN)
    if ok is None:
        return 1
    used_before = aggregate_db_size(db_path)
    file_before = _disk_bytes(db_path)
    client = MemoryClient.local(path=db_path, tenant_id=tenant, entitlement_gate=NullEntitlementGate())
    try:
        res = client.purge_archived(category, name)
    finally:
        try:
            client.storage.close()
        except Exception:
            pass
    if res["rows"] == 0:
        text = (f"No forgotten memory named {key}. Nothing was deleted." if one
                else "Nothing to purge. No forgotten memories in this store.")
        if as_json:
            _emit_json({"ok": True, "rows": 0, "bytes_freed": 0, "message": text}, "done")
        else:
            print(text)
            _h.handoff("done")
        return 0
    st = Storage(db_path)
    try:
        comp = st.compact()
    finally:
        st.close()
    scrubbed = comp.get("indexes_scrubbed") or {}
    clean = bool(comp.get("wal_truncated")) and all(scrubbed.values())
    used_after = aggregate_db_size(db_path)
    nxt = "done" if clean else _sib(db_path, "memory compact --yes")
    human = None if clean else COMPACT_NOT_CLEAN
    if as_json:
        _emit_json({"ok": clean, "rows": res["rows"], "bytes_freed": res["bytes_freed"],
                    "content_bytes": comp.get("content_bytes"), "memory_used_bytes": used_after,
                    "before_bytes": comp.get("before_bytes"), "after_bytes": comp.get("after_bytes"),
                    "wal_truncated": comp.get("wal_truncated"), "indexes_scrubbed": scrubbed},
                   nxt, human)
        return 0 if clean else 1
    def _mbs(n: int) -> str:
        return f"{n / (1024 * 1024):.2f} MB" if n >= 100 * 1024 else _fmt_bytes(n)
    print(a.success_line("Purged.") if clean else a.warn_line("Purged, not fully erased."))
    print(a.kv("deleted", f"{res['rows']} forgotten {'memory' if res['rows'] == 1 else 'memories'}"))
    print(a.kv("cap room freed", _fmt_bytes(res["bytes_freed"])))
    if _purge_tier_paid(args):
        print(a.kv("memory used", f"{_mbs(used_after)} \u00b7 no cap"))
    else:
        print(a.kv("memory used", f"{_mbs(used_after)} of {free_cap_label()} "
                                  f"(was {_mbs(used_before)})"))
    print(a.kv("file size", f"{_fmt_bytes(comp.get('after_bytes', 0))}, was "
                            f"{_fmt_bytes(comp.get('before_bytes', file_before))}"))
    _h.handoff(nxt, human=human)
    return 0 if clean else 1


def _keep(v: str) -> int:
    try:
        n = int(v)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError("--keep must be 1 or more")
    return n


def add_parsers(mem_sub: Any, func: Any) -> None:
    """Register the store commands under ``sibyl memory``."""
    p = mem_sub.add_parser("check", help="Check the memory database for damage (read-only)")
    p.add_argument("--full", action="store_true",
                   help="Full integrity check plus a check of every search index (slower)")
    p.add_argument("--rebuild-index", action="store_true",
                   help="Rebuild every search index from your stored memories first")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(func=func)
    p = mem_sub.add_parser("backup", help="Write a consistent copy of the memory store "
                                          "(<store dir>/backups/store-<name>/)")
    p.add_argument("--keep", type=_keep, default=5,
                   help="Manual backups to keep (1 or more, default 5)")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(func=func)
    p = mem_sub.add_parser("backups", help="List backups of the memory store, newest first")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(func=func)
    p = mem_sub.add_parser("restore", help="Restore the memory store from a backup "
                                           "(a safety copy is made first)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("file", nargs="?", default=None, help="Backup file to restore")
    g.add_argument("--latest", action="store_true", help="Restore the newest backup")
    p.add_argument("--yes", "-y", action="store_true", help="Do not ask (required when not a terminal)")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(func=func)
    compact_help = ("Reclaim free space, rewrite the search indexes and truncate the write-ahead log. "
                    "To erase a memory for good: delete it, then compact. Forgetting archives a memory; "
                    "sibyl memory purge deletes forgotten ones and compacts for you.")
    p = mem_sub.add_parser("compact", help=compact_help, description=compact_help)
    p.add_argument("--yes", "-y", action="store_true", help="Do not ask (required when not a terminal)")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(func=func)
    purge_help = ("Permanently delete forgotten (archived) memories to free space, then compact. "
                  "Active memories are never touched. Terminal only.")
    p = mem_sub.add_parser("purge", help=purge_help, description=purge_help)
    p.add_argument("category", nargs="?", default=None,
                   help="Purge only the forgotten copies of this one memory")
    p.add_argument("name", nargs="?", default=None,
                   help="Purge only the forgotten copies of this one memory")
    p.add_argument("--yes", "-y", action="store_true", help="Do not ask (required when not a terminal)")
    p.add_argument("--json", action="store_true", help="Machine-readable output")
    p.set_defaults(func=func)
