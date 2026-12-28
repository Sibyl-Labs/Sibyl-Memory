"""Integrity check, backup, restore and index repair for a local store (W7, R4 2026-12-08).

Nothing here touches the network. Every plugin-made copy of a store lives in
that store's own folder, ``<store dir>/backups/store-<file name>/``, so two
stores in one directory never see each other's backups. Backups are written with SQLite's online backup API from
a dedicated read-only source connection, checked, then renamed into place.

Restore never copies a backup file's schema. It stages a fresh store with this
client's own schema, reloads only the plugin's base tables from the backup into
it (the staging store's triggers rebuild every index and the usage counter),
checks it, and copies the staging file INTO the live file through the backup
API, so every process holding the store open sees one atomic change. A failed
write leaves a healthy store as it was; only a genuinely damaged live file is
moved aside. The same reload repairs a damaged search index (``repair_indexes``).

The only automatic backup is one snapshot before the schema 7 upgrade
(``pre_upgrade_snapshot``).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._fsio import ensure_private_dir, fsync_path
from .exceptions import StorageError, StoreCorruptError, ValidationError

_log = logging.getLogger(__name__)

# The client's own schema version (schema.sql). A backup from a newer client is
# refused: this client cannot know what it would lose by migrating it.
CLIENT_SCHEMA_VERSION = 7

# The plugin's own data. Restore reloads these and nothing else: views,
# triggers, virtual tables and unknown tables in a backup are never read.
BASE_TABLES = ("entities", "entity_relations", "state_documents", "journal_events",
               "revenue_events", "error_events", "reference_documents", "archived_entities",
               "flagged_actors", "skill_proposals", "learning_runs", "tenant_adoptions",
               "memory_links")

_FTS_TABLES = ("entities_fts", "state_documents_fts", "reference_documents_fts",
               "journal_events_fts", "search_shadow")
_COUNT_TABLES = {"entity": "entities", "state": "state_documents",
                 "reference": "reference_documents", "journal": "journal_events",
                 "archived": "archived_entities", "link": "memory_links"}
_BACKUP_RE = re.compile(r"^(\d{8}T\d{6}Z)(?:-\d+)?-(manual|pre-restore|pre-upgrade)\.db$")
_KEEP = {"pre-restore": 1, "pre-upgrade": 1}
_SQLITE_MAGIC = b"SQLite format 3\x00"
_BUSY_MS = 180000


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _ro_uri(path: Path) -> str:
    return "file:" + urllib.parse.quote(str(path)) + "?mode=ro"


def _store_dir_path(db_path: str | Path) -> Path:
    p = Path(db_path).expanduser().resolve()
    return p.parent / "backups" / f"store-{p.name}"


def store_backup_dir(db_path: str | Path) -> Path:
    """``<store dir>/backups/store-<file name>/``, created 0700 (a symlink is refused)."""
    return ensure_private_dir(_store_dir_path(db_path))


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(_ro_uri(path), uri=True, timeout=_BUSY_MS / 1000)
    conn.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")
    return conn


def _pragma_check(conn: sqlite3.Connection, full: bool) -> list[str]:
    pragma = "integrity_check" if full else "quick_check"
    return [str(r[0]) for r in conn.execute(f"PRAGMA {pragma}").fetchmany(20)]


def check_store(db_path: str | Path, *, full: bool = False) -> dict[str, Any]:
    """Check a store without modifying it.

    ``PRAGMA quick_check`` (or ``integrity_check`` when ``full``) on a read-only
    connection. With ``full`` the FTS5 ``integrity-check`` command also runs on
    the five search indexes (a read-write connection is needed for that
    command; it writes nothing): an index failure with a clean base check is
    reported as rebuildable (``index_ok`` False, ``ok`` stays True), not as
    damage. When the page check fails, ``damage`` says whether every base
    table still reads (``"index"``: only a search index is damaged, and
    ``rebuildable`` is True) or not (``"data"``). Never raises for a damaged or
    non-database file."""
    path = Path(db_path).expanduser()
    out: dict[str, Any] = {"ok": False, "messages": [], "page_count": None,
                           "freelist_count": None, "schema_version": None,
                           "user_version": None, "damage": None, "rebuildable": False}
    if not path.exists():
        out["messages"] = ["no store file"]
        return out
    out["damage"] = "data"
    try:
        conn = _open_ro(path)
    except sqlite3.Error:
        out["messages"] = ["file is not a readable SQLite database"]
        return out
    try:
        try:
            msgs = _pragma_check(conn, full)
        except sqlite3.DatabaseError as e:
            notdb = "not a database" in str(e).lower()
            out["messages"] = ["file is not a readable SQLite database" if notdb else str(e)]
            if not notdb:
                out["damage"] = _classify(path, out["messages"])
                out["rebuildable"] = out["damage"] == "index"
            return out
        out["ok"] = msgs == ["ok"]
        out["messages"] = msgs
        if out["ok"]:
            out["damage"] = None
        else:
            out["damage"] = _classify(path, msgs)
            out["rebuildable"] = out["damage"] == "index"
        for key, sql in (("page_count", "PRAGMA page_count"),
                         ("freelist_count", "PRAGMA freelist_count"),
                         ("user_version", "PRAGMA user_version"),
                         ("schema_version",
                          "SELECT MAX(version) FROM sibyl_memory_schema_version")):
            try:
                out[key] = conn.execute(sql).fetchone()[0]
            except (sqlite3.Error, TypeError):
                pass
    finally:
        conn.close()
    if full and out["ok"]:
        errors: list[str] = []
        try:
            rw = sqlite3.connect(str(path), timeout=_BUSY_MS / 1000, isolation_level=None)
        except sqlite3.Error:
            rw = None
        if rw is not None:
            try:
                rw.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")
                for t in _FTS_TABLES:
                    try:
                        if rw.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                      (t,)).fetchone() is None:
                            continue
                        rw.execute(f"INSERT INTO {t}({t}, rank) VALUES('integrity-check', 1)")
                    except sqlite3.Error:
                        errors.append(t)
            finally:
                rw.close()
        out["index_ok"] = not errors
        out["index_errors"] = errors
    return out


def _classify(path: Path, messages: list[str]) -> str:
    """``index`` when only derived objects are damaged (search indexes, the
    shadow, b-tree indexes), else ``data``. A base table counts as damaged when
    the check names its b-tree ("Tree N" is its root page, or "NULL value in
    <table>.<column>") or when reading it end to end fails."""
    text = "\n".join(messages)
    try:
        conn = _open_ro(path)
    except sqlite3.Error:
        return "data"
    try:
        roots = {int(r[1]): r[0] for r in conn.execute(
            "SELECT name, rootpage FROM sqlite_master WHERE type = 'table' AND rootpage > 0")}
        named = {roots.get(int(n)) for n in re.findall(r"\bTree (\d+)\b", text)}
        named |= set(re.findall(r"NULL value in (\w+)\.", text))
        if named & set(BASE_TABLES):
            return "data"
        for t in BASE_TABLES:
            if t in roots.values():
                for _ in conn.execute(f"SELECT * FROM {t}"):
                    pass
        return "index"
    except sqlite3.Error:
        return "data"
    finally:
        conn.close()


def _count_rows(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for label, table in _COUNT_TABLES.items():
        try:
            out[label] = int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        except sqlite3.Error:
            pass
    return out


def store_counts(db_path: str | Path) -> dict[str, int]:
    """Rows per tier in a store (read-only), for previews."""
    conn = _open_ro(Path(db_path))
    try:
        return _count_rows(conn)
    finally:
        conn.close()


def list_backups(db_path: str | Path) -> list[dict[str, Any]]:
    """This store's backups, ``[{"path", "bytes", "mtime", "label"}]`` newest first."""
    d = _store_dir_path(db_path)
    if not d.is_dir() or d.is_symlink():
        return []
    out = []
    for p in d.iterdir():
        m = _BACKUP_RE.match(p.name)
        if m is None or p.is_symlink() or not p.is_file():
            continue
        st = p.stat()
        out.append({"path": str(p), "bytes": st.st_size, "mtime": st.st_mtime,
                    "label": m.group(2)})
    out.sort(key=lambda r: (r["mtime"], r["path"]), reverse=True)
    return out


def _prune(db_path: Path, label: str, keep: int) -> list[str]:
    removed = []
    for row in [b for b in list_backups(db_path) if b["label"] == label][keep:]:
        try:
            os.unlink(row["path"])
            removed.append(row["path"])
        except OSError:
            pass
    return removed


def _unique_dest(d: Path, label: str) -> Path:
    stamp = _utc_stamp()
    dest = d / f"{stamp}-{label}.db"
    n = 1
    while dest.exists() or Path(str(dest) + ".partial").exists():
        n += 1
        dest = d / f"{stamp}-{n}-{label}.db"
    return dest


def _copy_with_backup_api(src_path: Path, dest: Path) -> None:
    """``src -> dest`` through ``Connection.backup`` from a dedicated read-only
    source connection; ``dest`` must already exist (created 0600)."""
    src = _open_ro(src_path)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            # The copy is a standalone file: no WAL beside it.
            dst.execute("PRAGMA journal_mode = DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def _db_path_of(storage: Any) -> Path:
    """``storage`` is a ``Storage`` or a path to the store file."""
    if isinstance(storage, (str, Path)):
        return Path(storage).expanduser()
    return Path(storage.db_path)


def _write_copy(db_path: Path, label: str) -> Path:
    """Backup-API copy of ``db_path`` into its backup folder: ``.partial``
    created O_EXCL 0600, ``quick_check``, renamed into place."""
    dest = _unique_dest(store_backup_dir(db_path), label)
    partial = Path(str(dest) + ".partial")
    try:
        os.close(os.open(str(partial), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError as e:
        raise StorageError(f"Could not create the backup file: {type(e).__name__}",
                           recovery="Check disk space and permissions on the backup folder.") from e
    try:
        _copy_with_backup_api(db_path, partial)
        conn = sqlite3.connect(_ro_uri(partial), uri=True)
        try:
            if _pragma_check(conn, False) != ["ok"]:
                raise sqlite3.DatabaseError("the copy fails its integrity check")
        finally:
            conn.close()
        fsync_path(partial)
        os.replace(partial, dest)
        fsync_path(dest.parent)
    except (sqlite3.Error, OSError) as e:
        try:
            partial.unlink()
        except OSError:
            pass
        raise StorageError(f"Backup failed: {type(e).__name__}",
                           recovery="Check disk space and retry. The store was not changed.") from e
    return dest


def backup_store(storage: Any, *, keep: int = 5, label: str = "manual") -> dict[str, Any]:
    """Copy the live store into its backup folder as ``<UTC>-<label>.db``.

    ``manual`` backups keep the newest ``keep`` (1 or more); ``pre-restore``
    and ``pre-upgrade`` keep 1. A store that fails ``quick_check`` is not
    backed up (StoreCorruptError: run ``sibyl memory check``). Returns
    ``{path, bytes, label, removed}``."""
    if int(keep) < 1:
        raise ValidationError("--keep must be 1 or more")
    db_path = _db_path_of(storage)
    if not check_store(db_path)["ok"]:
        raise StoreCorruptError("The memory database fails its integrity check; it was not backed up.")
    dest = _write_copy(db_path, label)
    removed = _prune(db_path, label, int(keep) if label == "manual" else _KEEP.get(label, 1))
    return {"path": str(dest), "bytes": dest.stat().st_size, "label": label, "removed": removed}


def pre_upgrade_snapshot(db_path: str | Path) -> str | None:
    """R7: one backup immediately before the schema 7 upgrade. Never raises:
    a failure is logged and the open continues."""
    try:
        db = Path(db_path).expanduser().resolve()
        if not db.is_file():
            return None
        conn = _open_ro(db)
        try:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entities'"
                            ).fetchone() is None:
                return None
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 7:
                return None
        finally:
            conn.close()
        mtime = db.stat().st_mtime
        if any(b["label"] == "pre-upgrade" and b["mtime"] >= mtime for b in list_backups(db)):
            return None
        wal = Path(str(db) + "-wal")
        size = db.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
        if shutil.disk_usage(db.parent).free < 2 * size:
            _log.warning("pre-upgrade backup skipped: free disk below twice the store size")
            return None
        dest = _write_copy(db, "pre-upgrade")
        _prune(db, "pre-upgrade", 1)
        return str(dest)
    except Exception as e:  # never block or fail an open
        _log.warning("pre-upgrade backup skipped: %s", type(e).__name__)
        return None


def _validate_source(src: Path, *, check: bool = True) -> None:
    if src.is_symlink():
        raise StorageError("Refusing to restore from a symlink.",
                           recovery="Point at the backup file itself.")
    if not src.is_file():
        raise StorageError("The backup file does not exist or is not a regular file.",
                           recovery="Run `sibyl memory backups` to list the backups.")
    other = "Choose another backup (`sibyl memory backups`)."
    try:
        conn = _open_ro(src)
        try:
            if check and _pragma_check(conn, False) != ["ok"]:
                raise StorageError("The backup file fails its integrity check.", recovery=other)
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            ver = (conn.execute("SELECT MAX(version) FROM sibyl_memory_schema_version").fetchone()[0]
                   if "sibyl_memory_schema_version" in names else None)
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise StorageError("The backup is not a readable SQLite database.", recovery=other) from e
    if "entities" not in names:
        raise StorageError("The file is not a Sibyl Memory store.",
                           recovery="Choose a backup made by `sibyl memory backup`.")
    if "memory_links" not in names:
        raise StorageError(
            "The backup was made by an older Sibyl Memory (before schema 6).",
            recovery=f"Open that file once with `sibyl --db {src} memory check` to upgrade it, "
                     "then restore it.")
    if ver is not None and int(ver) > CLIENT_SCHEMA_VERSION:
        raise StorageError(
            f"The backup was made by a newer Sibyl Memory (schema {ver}); this client "
            f"reads up to schema {CLIENT_SCHEMA_VERSION}.",
            recovery="Upgrade Sibyl Memory (`sibyl update`), then restore again.")


def _attached_readonly(conn: sqlite3.Connection, schema: str) -> bool:
    """True when the attached ``schema`` was opened read-only (``mode=ro`` held).
    The probe write runs inside a transaction that is always rolled back, so a
    source that did open writable is still left untouched."""
    conn.execute("BEGIN")
    try:
        conn.execute(f"CREATE TABLE {schema}._sibyl_ro_probe(x)")
    except sqlite3.OperationalError as e:
        return "readonly" in str(e).lower()
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    return False


def _stage(src: Path, staging: Path) -> dict[str, int]:
    """A fresh store with this client's schema, holding ``src``'s base tables
    (rowids kept). Its own triggers build every index and the usage counter."""
    from .storage import Storage
    Storage(staging, tighten_parent=False).close()
    # uri=True on the connection is what makes ATTACH read the ``file:...?mode=ro``
    # name as a URI: on a build without SQLITE_USE_URI a plain connection would
    # take it as a literal file name (and create it). The staging file is
    # opened through a URI too, so its own name is never misread.
    conn = sqlite3.connect("file:" + urllib.parse.quote(str(staging)), uri=True,
                           isolation_level=None)
    try:
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.execute("ATTACH ? AS src", (_ro_uri(src),))
        if not _attached_readonly(conn, "src"):
            raise StorageError("The backup could not be opened read-only. Nothing was changed.")
        conn.execute("BEGIN IMMEDIATE")
        want: dict[str, int] = {}
        for t in BASE_TABLES:
            if conn.execute("SELECT 1 FROM src.sqlite_master WHERE type='table' AND name=?",
                            (t,)).fetchone() is None:
                continue
            theirs = {r[1] for r in conn.execute(f"PRAGMA src.table_info({t})")}
            cols = ", ".join(r[1] for r in conn.execute(f"PRAGMA main.table_info({t})")
                             if r[1] in theirs)
            conn.execute(f"INSERT INTO main.{t} (rowid, {cols}) SELECT rowid, {cols} FROM src.{t}")
            want[t] = conn.execute(f"SELECT count(*) FROM src.{t}").fetchone()[0]
        conn.execute("COMMIT")
        conn.execute("DETACH src")
        if _pragma_check(conn, False) != ["ok"] or any(
                conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] != n
                for t, n in want.items()):
            raise StorageError("The restored copy did not verify. Nothing was changed.")
        conn.execute("PRAGMA journal_mode = DELETE")
    finally:
        conn.close()
    return want


def _move_damaged(db_path: Path) -> Path:
    d = store_backup_dir(db_path) / f"damaged-{_utc_stamp()}"
    n = 1
    while d.exists():
        n += 1
        d = d.with_name(f"damaged-{_utc_stamp()}-{n}")
    return ensure_private_dir(d)


def _copy_damaged_bytes(db_path: Path) -> str:
    d = _move_damaged(db_path)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists() and not p.is_symlink():
            shutil.copyfile(p, d / p.name)
            os.chmod(d / p.name, 0o600)
    return str(d)


def _copy_into(src: sqlite3.Connection, dest: sqlite3.Connection) -> None:
    """The in-place install: one atomic change for every process holding the
    store open (a separate function so a test can make it fail)."""
    src.backup(dest)


def _install(staging: Path, db_path: Path, damaged_dir: str | None) -> tuple[bool, str | None]:
    """Copy ``staging`` into the live file. Returns (replaced_file, damaged_dir)."""
    from .storage import _is_corruption
    src = _open_ro(staging)
    try:
        try:
            dest = sqlite3.connect(str(db_path), timeout=_BUSY_MS / 1000)
            try:
                dest.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")
                _copy_into(src, dest)
                dest.execute("PRAGMA journal_mode = WAL")
            finally:
                dest.close()
            return False, damaged_dir
        except sqlite3.Error as e:
            if not _is_corruption(e):
                raise StorageError(
                    f"Restore could not write the store ({type(e).__name__}). "
                    "The store was not changed.",
                    recovery="Free disk space or close other programs, then retry. "
                             f"Safety copy: {damaged_dir or '-'}") from e
        d = Path(damaged_dir) if damaged_dir else _move_damaged(db_path)
        moved = []
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists() and not p.is_symlink():
                os.replace(p, d / (p.name + ("" if damaged_dir is None else ".live")))
                moved.append((p, d / (p.name + ("" if damaged_dir is None else ".live"))))
        try:
            os.close(os.open(str(db_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            fresh = sqlite3.connect(str(db_path))
            try:
                src.backup(fresh)
                fresh.execute("PRAGMA journal_mode = WAL")
            finally:
                fresh.close()
        except (sqlite3.Error, OSError) as e:
            for orig, now in moved:
                os.replace(now, orig)
            raise StorageError(f"Restore could not write the store ({type(e).__name__}).",
                               recovery="Free disk space, then retry.") from e
        return True, str(d)
    finally:
        src.close()


def restore_store(storage: Any, src: str | Path, *, _source_checked: bool = True,
                  _safety: str | None = None) -> dict[str, Any]:
    """Replace the live store's content with a backup's base tables.

    1. Validate ``src`` (regular file, not a symlink, ``quick_check`` ok, a
       Sibyl Memory store of schema 6 or later, not newer than this client).
    2. Free disk >= twice the backup plus the live store, else nothing changes.
    3. Stage a fresh store with this client's schema and reload the base tables
       into it; verify. Any failure: the staging file is deleted, nothing changed.
    4. Safety copy of the live store (``pre-restore``), or its bytes into
       ``damaged-<UTC>/`` when it fails ``quick_check``.
    5. Copy the staging store INTO the live file (backup API). Only a damaged
       live file is moved aside and recreated (``replaced_file``); any other
       write error leaves the live store as it was and raises.
    """
    src_path = Path(src).expanduser()
    db_path = _db_path_of(storage)
    live = None if isinstance(storage, (str, Path)) else storage
    try:
        same = src_path.resolve() == db_path.resolve()
    except OSError:
        same = False
    if same:
        raise StorageError("Cannot restore a store from itself.",
                           recovery="Choose a backup file (`sibyl memory backups`).")
    _validate_source(src_path, check=_source_checked)
    live_bytes = sum(Path(str(db_path) + s).stat().st_size for s in ("", "-wal")
                     if Path(str(db_path) + s).exists())
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if shutil.disk_usage(db_path.parent).free < 2 * src_path.stat().st_size + live_bytes:
        raise StorageError("Not enough free disk space to restore safely. Nothing was changed.",
                           recovery="Free disk space, then retry.")
    staging = store_backup_dir(db_path) / f"staging-{_utc_stamp()}-{os.getpid()}.db"
    try:
        try:
            counts = _stage(src_path, staging)
        except sqlite3.Error as e:
            raise StorageError(f"The backup could not be reloaded ({type(e).__name__}). "
                               "Nothing was changed.",
                               recovery="Choose another backup (`sibyl memory backups`).") from e
        safety, damaged_dir = _safety, _safety
        if safety is None and db_path.exists():
            if check_store(db_path)["ok"]:
                safety = backup_store(db_path, label="pre-restore")["path"]
            else:
                safety = damaged_dir = _copy_damaged_bytes(db_path)
        if live is not None:
            live.close()
        replaced, d = _install(staging, db_path, damaged_dir)
        if replaced and safety is None:
            safety = d
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.unlink(str(staging) + suffix)
            except OSError:
                pass
    from .storage import Storage
    if live is not None:
        live._corrupt = False
        live._ensure_schema()
        live._tighten_db_file_perms()
        live.close()
    else:
        Storage(db_path).close()
    return {"restored_from": str(src_path), "safety_backup": safety, "replaced_file": replaced,
            "counts": store_counts(db_path), "check": check_store(db_path), "tables": counts}


def repair_indexes(db_path: str | Path) -> dict[str, Any]:
    """R8: the one repair for a damaged search index. Tries the in-place
    rebuild; when page damage stops it and every base table still reads, the
    damaged file is kept and the base tables are reloaded into a fresh store
    (the restore path). Damaged data raises StoreCorruptError."""
    from .storage import Storage, _is_corruption
    db = Path(db_path).expanduser()
    try:
        st = Storage(db)
        try:
            st.rebuild_indexes()
        finally:
            st.close()
        if check_store(db)["ok"]:
            return {"method": "in-place"}
    except (StoreCorruptError, sqlite3.Error) as e:
        if isinstance(e, sqlite3.Error) and not _is_corruption(e):
            raise
    if check_store(db)["damage"] != "index":
        raise StoreCorruptError()
    d = _copy_damaged_bytes(db)
    restore_store(db, Path(d) / db.name, _source_checked=False, _safety=d)
    return {"method": "reloaded", "damaged_copy": d}
