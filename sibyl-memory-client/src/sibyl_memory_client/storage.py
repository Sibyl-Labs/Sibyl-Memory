"""SQLite storage layer for sibyl-memory-client.

Opens a per-tenant local SQLite database, applies the canonical schema, and
exposes a connection helper plus low-level row IO. Thread-local connection
pool keeps things simple for v1; we revisit if/when concurrent agent
workloads emerge.

Design notes:
- WAL mode for concurrent reads + single writer (default for v1, matches
  the local-first single-agent workload).
- foreign_keys = ON enforced at connection time.
- Schema applied on first open; idempotent via CREATE IF NOT EXISTS.
- ISO 8601 UTC timestamps everywhere (`strftime('%Y-%m-%dT%H:%M:%fZ','now')`).
- All JSON validated at write time via sqlite json_valid() CHECK constraints.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from .exceptions import SchemaError, ShadowHealedError, StorageError, StoreCorruptError

_log = logging.getLogger("sibyl_memory_client.storage")

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# Real #3 (0.4.19): crash-atomic FTS-rebuild marker, stored in PRAGMA
# user_version. It cannot live as a row in ``sibyl_memory_schema_version``:
# schema.sql unconditionally INSERTs versions 1/2/3 there via INSERT OR IGNORE
# BEFORE _migrate_if_needed runs, so a "version-3 row absent" signal is
# impossible. And ``count(*)`` on an external-content FTS5 table delegates to
# its content table (never diverges from the base count), while the FTS5
# 'integrity-check' command does not flag an index that has merely been emptied.
# PRAGMA user_version is a DB-header integer schema.sql never touches, it is
# transactional (rolls back with a failed rebuild), and reading it is O(1):
#   0                     -> FTS never verified/rebuilt under this client
#   _FTS_REBUILD_MARKER   -> the FTS index was (re)built AND its txn committed
#   _SHADOW_MARKER        -> the v0.5.0 folded-trigram search shadow (shadow.py)
#                            was created + backfilled AND its txn committed
_FTS_REBUILD_MARKER = 3

# v0.5.0 multi-language search (spec §5): schema v3 -> v4 adds the standalone
# folded-trigram ``search_shadow`` table + its maintenance triggers (shadow.py),
# stamped in PRAGMA user_version by the SAME crash-atomic machinery as the FTS
# rebuild marker. Marker >= _SHADOW_MARKER (and the shadow table present) is the
# fast-path signal that v4 is fully applied.
#
# v0.8.0 stage 2 (2026-08-30): the shadow's stored rendering changed from
# fold_sql to normalize_sql, so every existing store must drop, recreate and
# re-backfill its shadow on the next open or it would keep serving the old
# rendering. The value now lives in shadow.py, NEXT TO the rendering it stamps,
# because the migration here is not the only writer of that rendering:
# shadow._heal rewrites it on the portability path and must stamp the same
# marker (adversarial review 2026-08-30, finding 3). Marker 4 is the fold-only
# rendering shipped as 0.7.0; marker 6 is NORMALIZER_VERSION 1.
from .shadow import SHADOW_MARKER as _SHADOW_MARKER
from .shadow import assert_sqlite_supported as _assert_sqlite_supported

# Ordinary lock wait, and the widened one that covers a schema apply plus a
# shadow re-backfill on a large store (review finding 4).
_BUSY_TIMEOUT_MS = 5000
# W6: at most one write-path shadow heal per Storage per this many seconds.
_SHADOW_HEAL_INTERVAL_S = 60.0
_MIGRATION_BUSY_TIMEOUT_MS = 180000

# v0.4.0 (2026-05-18, external-test RED finding): the SQLite DB holds every entity
# body, not just credentials. docs.sibyllabs.org/memory/install claims 0600
# but sqlite3.connect inherits the process umask (typically yields 0644).
# Tighten with explicit chmod after the schema apply guarantees the file
# exists. Idempotent: safe to call every time. Also tightens WAL + SHM
# sidecar files if they exist after the first transaction.
_DB_FILE_MODE = 0o600
_DB_SIDECAR_SUFFIXES = ("-wal", "-shm")


def _utc_now_iso() -> str:
    """Return current UTC time in ISO 8601 millisecond-precision format.

    Matches the 3-digit precision of SQLite's ``strftime('%f')`` so that
    timestamps produced by Python and by SQL DEFAULTs sort identically in
    lexicographic comparisons.  Prior versions emitted 6-digit microseconds
    which broke cross-tier ``ORDER BY ts`` merges ('Z' > '3' at position 24).
    Fixed in 0.4.3."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def new_id() -> str:
    """Generate a fresh UUID v4 string for primary keys."""
    return str(uuid4())


def dumps(payload: Any) -> str:
    """Canonical JSON serialization for body / payload fields.
    sort_keys=False (preserve insertion order: matters for downstream diff).
    separators tight to keep DB rows compact."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def loads(blob: str | None) -> Any:
    """Inverse of dumps(). Returns None for None input (matches nullable
    JSONB column semantics).

    CORE-7 (2026-06-25 pre-launch audit): a corrupted stored row (truncated
    blob, partial write, manual DB edit) previously raised a raw
    ``json.JSONDecodeError`` out of the public read API (get_entity, search,
    read_events, ...). That is an undeclared exception type that crashes
    callers expecting only the typed SibylMemoryError hierarchy. Now a malformed
    blob raises a typed StorageError with the offending prefix elided (no
    content leak), chained to the original decode error for debugging."""
    if blob is None:
        return None
    try:
        return json.loads(blob)
    except (json.JSONDecodeError, ValueError) as e:
        raise StorageError(
            "A stored memory row contains malformed JSON and could not be "
            "decoded.",
            recovery=(
                "The row was likely corrupted by a partial write or a manual "
                "edit. Run the memory linter to locate invalid-json rows, then "
                "repair or delete the offending row."
            ),
        ) from e


def db_size_bytes(db_path: str | Path) -> int:
    """Return the size the free-tier cap charges for one store.

    W5 (panel review 2026-12-07): the cap measures STORED CONTENT BYTES, read
    from the trigger-maintained ``sibyl_memory_usage`` counter (usage.py), so
    derived indexes (porter FTS, the trigram shadow, its map) and free pages are
    never charged and deleting or forgetting frees room at once. When the usage
    row exists and reads 0, this returns 0.

    A store not yet opened by 0.11.0 has no counter. F1 (cap cutover review
    2026-12-13): it is measured by the same content figure, recounted read-only
    (``usage.count_content_bytes``, one aggregate per metered table, read
    through the WAL), never by its file or page size: a sibling 0.10.0 store
    (a second Hermes profile, the SDK default store) must not add file-scale
    bytes to a content-scale total. The store is opened read-only and is not
    migrated or written. A SQLite file with none of the plugin's tables is
    measured by its LIVE pages, ``(page_count - freelist_count) * page_size``
    (CAP-1: ``page_count`` includes committed pages still in the WAL). When
    the file cannot be read at all (locked DB, non-SQLite file) the main +
    -wal + -shm file-byte sum is returned, which never UNDER-counts.
    """
    main = Path(db_path)
    if main.exists():
        for uri in (True, False):
            try:
                if uri:
                    import urllib.parse
                    conn = sqlite3.connect("file:" + urllib.parse.quote(str(main)) + "?mode=ro",
                                           uri=True, timeout=1.0)
                else:
                    conn = sqlite3.connect(str(main), timeout=1.0)
                try:
                    from .usage import METERED, count_content_bytes, read_usage
                    content = read_usage(conn)
                    if content is not None:
                        return content
                    names = {r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    if names & set(METERED):
                        return count_content_bytes(conn)
                    live = _live_page_bytes(conn)
                    if live > 0:
                        return live
                    break
                finally:
                    conn.close()
            except (sqlite3.Error, TypeError, IndexError, OSError):
                continue  # read-only open refused: one plain open, then the file sum
    total = 0
    for path in (main, main.with_name(main.name + "-wal"),
                 main.with_name(main.name + "-shm")):
        try:
            if path.exists():
                total += path.stat().st_size
        except OSError:
            pass
    return total


def _live_page_bytes(conn: sqlite3.Connection) -> int:
    """``(page_count - freelist_count) * page_size``; 0 on any failure."""
    try:
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        return max(0, page_count - free) * page_size
    except (sqlite3.Error, TypeError, IndexError, ValueError):
        return 0


def _is_corruption(e: BaseException) -> bool:
    """True for SQLITE_CORRUPT / SQLITE_NOTADB (W7, 2026-12-07).

    ``sqlite_errorcode`` exists on Python 3.11+ only; below that the message is
    matched. Only the exact SQLite phrasings count: SQLite also says "malformed
    JSON" and "malformed MATCH expression", which are not file damage."""
    if not isinstance(e, sqlite3.Error):
        return False
    code = getattr(e, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) in (11, 26)
    msg = str(e).strip().lower()
    return (msg.startswith("database disk image is malformed")
            or msg.startswith("file is not a database"))


def _is_plugin_home(parent: Path) -> bool:
    """True when ``parent`` is, or is inside, a directory the plugin owns.

    The plugin homes are ``~/.sibyl-memory`` and ``<HERMES_HOME or ~/.hermes>/
    sibyl``. Resolved paths are compared; any ``OSError`` means False (the safe
    direction: a directory we cannot classify is left alone)."""
    try:
        p = Path(parent).resolve()
        home = Path.home()
        hermes_home = Path(os.environ.get("HERMES_HOME") or (home / ".hermes")).expanduser()
        roots = (home / ".sibyl-memory", hermes_home / "sibyl")
        for root in roots:
            r = root.resolve()
            if p == r or r in p.parents:
                return True
    except (OSError, RuntimeError, ValueError):
        return False
    return False


def _tighten_dir(d: Path) -> None:
    """chmod ``d`` to 0700, best effort, and never a directory another uid owns."""
    if not hasattr(os, "chmod"):
        return
    try:
        if hasattr(os, "getuid") and os.stat(d).st_uid != os.getuid():
            return
        os.chmod(d, 0o700)
    except OSError:
        pass


class Storage:
    """SQLite connection wrapper with schema bootstrap + transaction helpers."""

    def __init__(self, db_path: str | Path, *, tighten_parent: bool | None = None):
        raw = Path(db_path).expanduser()
        # SEC-12: reject a symlinked or hardlinked database file before opening.
        # Path.resolve() follows symlinks, and Path.is_symlink() is False for
        # hardlinks, so without this guard a symlinked path or a hardlinked
        # memory.db (st_nlink > 1) could redirect one profile's writes into
        # another profile's database at the SQLite layer (WAL checkpoints into
        # the shared inode on close). We check the final path component AS GIVEN
        # (pre-resolve) so a symlinked *parent* dir — a legitimate containerized
        # / relocated-home setup — is NOT rejected; only the db file itself.
        if raw.is_symlink():
            raise StorageError(
                "Refusing to open a symlinked database file.",
                recovery="Remove the symlink at the database path and point at a real file.",
            )
        if raw.exists():
            try:
                if raw.stat().st_nlink > 1:
                    raise StorageError(
                        "Refusing to open a hardlinked database file (shared inode).",
                        recovery="Use a database file that is not hardlinked to another file.",
                    )
            except OSError:
                pass
        self.db_path = raw.resolve()
        # Hardening #10: reject a symlinked or hardlinked WAL/SHM sidecar BEFORE
        # opening. WAL/SHM are opened by SQLite at the resolved db path + suffix;
        # a planted ``memory.db-wal`` symlink would redirect the write-ahead log
        # (which carries committed rows) into an attacker-chosen file, and the
        # later perms-tightening chmod would retarget through it. Guard the
        # sidecars with the same is_symlink() / st_nlink checks as the main file.
        self._reject_symlinked_sidecars()
        parent = self.db_path.parent
        created = not parent.exists()
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Hardening #4b: ``mkdir(mode=0o700)`` is a no-op on an existing dir, so
        # the storage directory can persist at a loose (umask-derived) mode.
        # W11 (panel review 2026-12-07): the path is user-supplied (--db,
        # SIBYL_MEMORY_DB, MemoryClient.local(path), the LangGraph store), so the
        # tightening applies only to a directory the plugin owns: one this open
        # created, or the plugin home (~/.sibyl-memory, <HERMES_HOME>/sibyl).
        # A store placed in a user directory is protected by the 0600 file
        # modes (_tighten_db_file_perms), never by changing the user's directory.
        if tighten_parent is None:
            tighten = created or _is_plugin_home(parent)
        else:
            tighten = bool(tighten_parent)
        if tighten:
            _tighten_dir(parent)
        # Per-instance thread-local cache (avoids leaking connections across
        # Storage instances pointing at different files).
        self._tls = threading.local()
        # CORE-13 (2026-06-25 pre-launch audit): thread-local connections opened
        # by worker threads were never closed by close() (which only sees the
        # calling thread's TLS slot), leaking a file descriptor + WAL handle per
        # thread for the life of the process. Track every opened connection in a
        # registry guarded by a lock so close() can reap all of them.
        #
        # Real #2 (0.4.19): CORE-13 only reaped at shutdown, so a long-lived
        # Storage under Hermes (a fresh thread per turn) accumulated one open
        # connection PER dead thread → fd exhaustion (EMFILE) → silent write
        # loss mid-session. The registry now holds ``(weakref-to-owning-thread,
        # conn)`` and every new registration sweeps out connections whose owning
        # thread has exited, keeping the live-connection count bounded.
        self._conn_registry: list[tuple[weakref.ref, sqlite3.Connection]] = []
        self._registry_lock = threading.Lock()
        # W7: set when SQLite reports the file itself damaged; writes stop on
        # this Storage until a restore clears it (reads are still tried).
        self._corrupt = False
        self._last_shadow_heal: float | None = None
        # Bootstrap schema on first open (idempotent)
        self._ensure_schema()
        # v0.4.0 (external-test RED finding): tighten file permissions on the main DB
        # file + WAL + SHM sidecars after the schema apply has created them.
        # Default umask leaves 0644 (world-readable); we want 0600 since the
        # DB contains every entity body. Idempotent + tolerant of missing
        # sidecars (WAL/SHM only exist after first write).
        self._tighten_db_file_perms()

    def _reject_symlinked_sidecars(self) -> None:
        """Hardening #10: refuse to open when a WAL/SHM sidecar is a symlink or
        hardlink. SQLite opens ``<db>-wal`` / ``<db>-shm`` at fixed paths beside
        the main file; a planted symlink there would divert the write-ahead log
        (which holds committed rows before checkpoint) to another file, and the
        perms-tightening chmod could retarget through it. Mirrors the main-file
        guard in __init__."""
        for suffix in _DB_SIDECAR_SUFFIXES:
            sidecar = self.db_path.with_name(self.db_path.name + suffix)
            if sidecar.is_symlink():
                raise StorageError(
                    "Refusing to open: a database WAL/SHM sidecar is a symlink.",
                    recovery="Remove the symlinked -wal/-shm sidecar beside the database file and retry.",
                )
            if sidecar.exists():
                try:
                    if sidecar.stat().st_nlink > 1:
                        raise StorageError(
                            "Refusing to open: a database WAL/SHM sidecar is hardlinked (shared inode).",
                            recovery="Remove the hardlinked -wal/-shm sidecar beside the database file and retry.",
                        )
                except OSError:
                    pass

    def _register_and_sweep(self, conn: sqlite3.Connection) -> None:
        """Register ``conn`` for the calling thread and reap connections whose
        owning thread has exited (Real #2).

        Each registry entry is ``(weakref-to-owning-thread, conn)``. A thread's
        SQLite connection lives in that thread's ``threading.local`` slot, which
        is freed when the thread exits — after which the ONLY reference to the
        (still-open) connection is this registry. On every new registration we
        drop and close entries whose owning thread is gone (weakref dead) OR
        finished (``is_alive()`` False), keeping the live-connection count
        bounded even when a caller (Hermes) spawns a fresh thread per turn.
        Closing happens OUTSIDE the lock (conn.close() can block on checkpoint).
        """
        me = weakref.ref(threading.current_thread())
        dead: list[sqlite3.Connection] = []
        with self._registry_lock:
            live: list[tuple[weakref.ref, sqlite3.Connection]] = []
            for thread_ref, existing in self._conn_registry:
                owner = thread_ref()
                if owner is None or not owner.is_alive():
                    dead.append(existing)
                else:
                    live.append((thread_ref, existing))
            live.append((me, conn))
            self._conn_registry = live
        for old in dead:
            try:
                old.close()
            except sqlite3.Error:
                pass

    @staticmethod
    def _conn_is_usable(conn: sqlite3.Connection) -> bool:
        """Cheap liveness probe for a cached TLS connection (Real #2).

        A CLOSED sqlite3 connection raises ``ProgrammingError`` even on plain
        attribute access, so reading ``total_changes`` (no SQL issued)
        distinguishes a live handle from one that another thread's close()
        already shut. Returns False for a poisoned handle so connection() can
        transparently reopen."""
        try:
            conn.total_changes  # noqa: B018  (attribute read is the probe)
            return True
        except sqlite3.Error:
            return False

    def _connect(self) -> sqlite3.Connection:
        """Open a fresh connection. Callers should prefer connection() context
        manager for proper cleanup.

        SEC-3 hardening (v0.3.3): exception messages do not echo the absolute
        db path: the original exception is chained via `from e` for debugging,
        but the user-visible message stays generic."""
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                isolation_level=None,  # autocommit; we manage transactions explicitly
                check_same_thread=False,
                detect_types=0,
            )
        except sqlite3.Error as e:
            raise StorageError(
                f"Could not open the local SQLite database: {type(e).__name__}",
                recovery="Check disk space, file permissions, and that no other process holds an exclusive lock.",
            ) from e

        try:
            conn.execute("PRAGMA foreign_keys = ON")
            # W2 (2026-12-07): freed pages are zeroed, so deleted content
            # does not linger in free pages (the platform default varies).
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")  # safe with WAL, faster than FULL
            conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_MS)}")
        except sqlite3.Error as e:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            if _is_corruption(e):
                self._corrupt = True
                raise StoreCorruptError() from e
            raise StorageError(
                f"Could not open the local SQLite database: {type(e).__name__}",
                recovery="Check disk space, file permissions, and that no other process holds an exclusive lock.",
            ) from e
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Context manager that yields a per-instance, thread-local connection.
        Connection stays open across calls for performance; cleanup happens at
        Storage.close() or at process exit.

        SEC-3 hardening (v0.3.3): wraps sqlite3.Error in a sanitized
        StorageError without leaking db_path or query text."""
        conn = getattr(self._tls, "conn", None)
        if conn is not None and not self._conn_is_usable(conn):
            # Real #2: another thread's close() (or an external close) may have
            # already shut this thread's cached connection. A closed sqlite3
            # handle raises on any use, so drop the poisoned TLS slot and
            # transparently reopen. This is what makes close() safe to call from
            # ANY thread without breaking sibling threads' cached connections.
            conn = None
        if conn is None:
            conn = self._connect()
            self._tls.conn = conn
            # CORE-13 + Real #2: register so close() can reap connections opened
            # by other threads (TLS only exposes the calling thread's slot), and
            # sweep out any whose owning thread has already exited.
            self._register_and_sweep(conn)
        try:
            yield conn
        except sqlite3.Error as e:
            if _is_corruption(e):
                # W7: a damaged file gets a typed error naming the restore path,
                # and writes stop on this Storage until a restore.
                self._corrupt = True
                raise StoreCorruptError() from e
            raise StorageError(
                f"SQLite error: {type(e).__name__}",
                recovery="See exception cause for detail; consider checking schema version and disk health.",
            ) from e

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Atomic transaction. Rolls back on exception, commits on clean exit.

        CORE-14 (2026-06-25 pre-launch audit):
          - ``BEGIN IMMEDIATE`` is now inside the try so a failure to acquire the
            write lock (SQLITE_BUSY after busy_timeout) propagates cleanly
            instead of escaping the rollback-aware block.
          - The ROLLBACK is wrapped in its own try/except. Previously, if the
            ROLLBACK itself raised (e.g. the connection is already in an aborted
            state), that secondary error MASKED the real exception that caused
            the rollback. Now the rollback failure is chained as __context__ but
            the original error is always the one re-raised, so the caller sees
            the true cause.

        Hardening #14 (0.4.19): the COMMIT itself was unguarded. A COMMIT that
        fails (disk full, I/O error, SQLITE_FULL) left the PERSISTENT per-thread
        connection mid-transaction, so the NEXT write on that thread raised
        "cannot start a transaction within a transaction" — one transient write
        error poisoned the connection for the rest of the session. The COMMIT is
        now wrapped: on failure we attempt a guarded ROLLBACK to return the conn
        to autocommit (chained as __context__), then re-raise the original COMMIT
        error so the caller still sees the true failure.
        """
        if self._corrupt:
            # W7: no write lands on a file SQLite reported damaged.
            raise StoreCorruptError()
        with self.connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    # Do not mask the original error with a rollback failure.
                    pass
                self._heal_shadow_after_failure(conn, exc)
                raise
            else:
                try:
                    conn.execute("COMMIT")
                except Exception:
                    # Hardening #14: unpoison the persistent connection so a
                    # failed COMMIT does not brick every subsequent write on
                    # this thread. Re-raise the original COMMIT error.
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise

    def _heal_shadow_after_failure(self, conn: sqlite3.Connection, exc: BaseException) -> None:
        """W6 (2026-12-07): a write that failed because the search shadow cannot
        be constructed heals the shadow and asks the caller to retry.

        Runs only when the error (or its cause) is a ``sqlite3.Error`` of the
        healable class AND the shadow probe fails. The probe is the guard that
        keeps a genuinely damaged database ("database disk image is malformed"
        also matches a healable marker) from rebuilding the shadow on every
        failed write. At most one heal per 60 seconds per Storage. A successful
        heal raises ``ShadowHealedError`` (chained from the original error); the
        client retries the write once. Otherwise this returns and the caller
        re-raises the original error."""
        from . import shadow as _shadow
        err = exc if isinstance(exc, sqlite3.Error) else exc.__cause__
        if not isinstance(err, sqlite3.Error) or not _shadow._is_healable(err):
            return
        now = time.monotonic()
        last = getattr(self, "_last_shadow_heal", None)
        if last is not None and now - last < _SHADOW_HEAL_INTERVAL_S:
            return
        try:
            if _shadow.shadow_usable(conn):
                return
        except sqlite3.Error:
            return
        self._last_shadow_heal = now
        healed = False
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(_MIGRATION_BUSY_TIMEOUT_MS)}")
            healed = _shadow.heal(conn)
        except sqlite3.Error:
            healed = False
        finally:
            try:
                conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_MS)}")
            except sqlite3.Error:
                pass
        if healed:
            _log.warning("search shadow rebuilt after a failed write (%s)", type(err).__name__)
            raise ShadowHealedError(
                "The search index was rebuilt for this SQLite version; retry the write.",
                recovery="Retry the write. The client retries it once on its own.",
            ) from exc

    def _ensure_schema(self) -> None:
        """Apply the canonical schema. Idempotent: safe to call on every open.

        After applying the schema, runs any pending migrations. v2 to v3 (2026-05-18)
        is the only migration currently: it reshapes FTS5 tables from standalone
        (body duplicated) to external-content (body lives in base tables only).
        Migration runs once and is idempotent thereafter.

        The SQLite floor is checked FIRST, before the schema executescript and
        therefore before any migration write: below it the failure surfaces deep
        inside the v4 shadow migration as "error in tokenizer constructor", which
        names neither the minimum nor the found version. One number, enforced,
        living in shadow.py next to the tokenizer it is a floor for."""
        _assert_sqlite_supported()
        # R7: the one automatic backup, taken before the schema 7 upgrade only.
        from .backup import pre_upgrade_snapshot
        pre_upgrade_snapshot(self.db_path)
        if not _SCHEMA_PATH.exists():
            raise SchemaError(
                "Schema file missing from package install",
                recovery="The package install is corrupted. Reinstall sibyl-memory-client.",
            ) from None
        sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        with self.connection() as conn:
            # The open path is where a SECOND process WAITS (review finding 4,
            # reopened). The first opener after a marker bump holds BEGIN
            # IMMEDIATE for the whole shadow re-backfill, measured at 1.65 s for
            # 10k rows and 27 s for 100k. b0b6e31 widened busy_timeout inside
            # _migrate_if_needed, which is the lock HOLDER's connection and is
            # unreachable code for the waiter: it blocks here, in executescript,
            # and died at the 5 s connection default above roughly 25k rows.
            # Widen for the whole of schema-apply plus migration, which is
            # exactly the span a concurrent opener can be blocked for, then put
            # it back so the ordinary read path keeps failing fast.
            conn.execute(f"PRAGMA busy_timeout = {int(_MIGRATION_BUSY_TIMEOUT_MS)}")
            # v6 (spec tiered-retrieval 2.B): on a PRE-v6 store, create
            # memory_links and copy entity_relations into it in ONE transaction,
            # BEFORE the schema script (which would otherwise create the table
            # empty). The table's existence is then the crash-atomic "copied"
            # marker: a crash rolls back both, and the next open retries; a
            # completed copy never re-runs, so an unlinked migrated edge is not
            # resurrected. Runs under the widened busy timeout above.
            self._migrate_links_v6()
            try:
                conn.executescript(sql)
            except sqlite3.Error as e:
                if _is_corruption(e):
                    self._corrupt = True
                    raise StoreCorruptError() from e
                raise SchemaError(
                    f"Failed to apply schema: {e}",
                    # The floor is asserted above and stated in ONE place
                    # (shadow.SQLITE_MIN_VERSION). This message used to carry a
                    # second, different, unverified number ("3.38+ for
                    # json_valid"); json_valid is present at 3.34 in every build
                    # that compiles JSON1 in, which CPython's bundled sqlite3 and
                    # every distro build do, and it is unconditional from 3.38.
                    recovery="Check disk space and file permissions on the store, then retry.",
                ) from e
        # v6 identity columns (edge stamps, updated_at, adoption links_audit):
        # additive ALTERs + stamp backfill for stores created before they
        # shipped, in ONE transaction (crash-atomic; re-checked under the lock).
        self._migrate_links_identity()
        # W5 (2026-12-07): the stored-content counter the free cap reads.
        self._migrate_usage()
        # Run migrations that need imperative work beyond CREATE IF NOT EXISTS,
        # still under the widened timeout, then restore the default on every
        # connection this Storage holds.
        try:
            self._migrate_if_needed()
        finally:
            with self.connection() as conn:
                conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_MS)}")

    def _migrate_links_v6(self) -> None:
        from . import _links
        with self.connection() as conn:
            if not _links.needs_v6_migration(conn):
                return
        try:
            with self.transaction() as conn:
                if _links.needs_v6_migration(conn):   # re-check under the write lock
                    receipt = _links.apply_v6_migration(conn)
                    if isinstance(receipt, dict):
                        _log.info("memory_links (v6) migration receipt: %s",
                                  json.dumps(receipt, sort_keys=True))
        except StoreCorruptError:
            raise
        except (sqlite3.Error, StorageError) as e:
            raise SchemaError(
                f"memory_links (v6) migration failed: {type(e).__name__}",
                recovery="Nothing was changed (the migration is one transaction). Check disk "
                         "space and file permissions on the store, then retry.",
            ) from e

    def _migrate_links_identity(self) -> None:
        from . import _links
        with self.connection() as conn:
            if not _links.needs_identity_columns(conn):
                return
        try:
            with self.transaction() as conn:
                if _links.needs_identity_columns(conn):
                    n = _links.apply_identity_columns(conn)
                    _log.info("memory_links identity columns added; %d edge sides stamped", n)
        except StoreCorruptError:
            raise
        except (sqlite3.Error, StorageError) as e:
            raise SchemaError(
                f"memory_links identity-column migration failed: {type(e).__name__}",
                recovery="Nothing was changed (the migration is one transaction). Check disk "
                         "space and file permissions on the store, then retry.",
            ) from e

    def _migrate_usage(self) -> None:
        """Create the usage counter and its triggers, and count once (W5).

        Fast path: a cheap sqlite_master + one-row read, no write lock. A store
        without the counter (or with a trigger missing) is counted exactly in
        ONE transaction, re-checked under the write lock."""
        from .usage import ensure_usage, usage_current
        with self.connection() as conn:
            if usage_current(conn):
                return
        try:
            with self.transaction() as conn:
                if not usage_current(conn):
                    ensure_usage(conn)
        except StoreCorruptError:
            raise
        except (sqlite3.Error, StorageError) as e:
            raise SchemaError(
                f"usage counter migration failed: {type(e).__name__}",
                recovery="Nothing was changed (the migration is one transaction). Check disk "
                         "space and file permissions on the store, then retry.",
            ) from e

    def _migrate_if_needed(self) -> None:
        """Run any pending schema migrations + guarantee the FTS index is built.

        Two concerns:

        1. **v2 → v3 reshape.** Examine ``entities_fts``'s declared SQL via
           sqlite_master. If it was created in the v2 standalone shape
           (``entity_id UNINDEXED``) we drop and rebuild every FTS5 table as
           external-content (+ contentless journal).

        2. **Real #3 (0.4.19) — crash-atomic rebuild.** The old migration ran as
           three SEPARATELY-committed steps (drop / re-create / rebuild) with no
           marker. A crash after the DROP committed but before the rebuild
           committed left a v3-SHAPED but EMPTY index; the shape check then read
           it as "already migrated" and search returned nothing FOREVER. We now
           stamp the crash-atomic marker (``PRAGMA user_version`` =
           ``_FTS_REBUILD_MARKER``) in the SAME transaction as the rebuild, so
           the marker exists iff the rebuild committed. On open, a store in v3
           shape whose marker is unset — a crashed migration, OR a healthy DB
           first opened under 0.4.19 — is rebuilt from the intact base tables
           before use. (A rebuild of an already-correct index is idempotent, so
           the one-time rebuild on upgrade is safe; ``count(*)`` on external
           content can't detect the emptied case and neither can
           'integrity-check', which is why the marker is the sole signal.)

        3. **v3 → v4 (0.5.0) — folded-trigram search shadow.** Create the
           standalone ``search_shadow`` trigram table + its maintenance triggers
           and backfill all four tiers (shadow.py), then stamp
           ``_SHADOW_MARKER`` in the SAME transaction (same crash-atomic pattern
           as #2). The fast path returns only when the shape is v3, the marker is
           ``>= _SHADOW_MARKER``, AND the shadow table is present — so a dropped/
           corrupt shadow (or a rolled-back v4 migration) is rebuilt on the next
           open. The shadow is derived state: base-table data is never touched
           and it is always rebuildable.

        Safe to call repeatedly: once the marker is v4 and the shape is v3 and the
        shadow is present, this short-circuits with no scan and no rebuild.
        """
        with self.connection() as conn:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='entities_fts'"
            ).fetchone()
            if row is None:
                # entities_fts absent entirely. schema.sql (just applied) creates
                # it, so this is an unexpected state with nothing safe to rebuild.
                return
            sql = (row["sql"] or "").lower()
            needs_v3_shape = (
                "entity_id" in sql
                or "content='entities'" not in sql.replace(" ", "")
            )
            marker = self._fts_marker(conn)
            from .shadow import shadow_triggers_complete, shadow_usable
            # W6 (2026-12-07): present in sqlite_master is not enough; the
            # shadow must also be constructible by THIS SQLite, or every
            # base-table write fails in its triggers. An unusable shadow falls
            # through to apply_shadow_migration, which force-drops it and
            # recreates it with the locally supported tokenizer clause.
            shadow_ok = shadow_usable(conn)
            # F1 (Fable hardening 2026-08-06): the shadow TABLE existing is not
            # sufficient — the shadow is only kept consistent by its 10
            # maintenance triggers. An out-of-band trigger drop leaves the table
            # present but stale, so the fast path must ALSO require all 10
            # triggers (cheap sqlite_master count). On mismatch we fall through
            # to the idempotent apply_shadow_migration, which recreates every
            # trigger — the same self-heal the v3 FTS triggers get on each open.
            shadow_triggers_ok = shadow_triggers_complete(conn)
            # The marker is necessary but not sufficient evidence (adversarial
            # review 2026-08-30, finding 3): the rendering has a second writer
            # in shadow._heal, and a store healed by an OLD client keeps the NEW
            # marker over the OLD rendering. One O(1) sampled row closes that,
            # whoever wrote it and whatever the marker claims.
            from .shadow import rendering_is_current, shadow_format_current
            shadow_rendering_ok = rendering_is_current(conn)
            # W8+W9 (2026-12-07): the marker-7 storage shape (external content
            # over search_shadow_src, keyed by search_shadow_map). A store whose
            # shadow is still the standalone pre-7 table is rebuilt once.
            shadow_format_ok = shadow_format_current(conn)

        if (not needs_v3_shape and marker >= _SHADOW_MARKER
                and shadow_ok and shadow_triggers_ok and shadow_rendering_ok
                and shadow_format_ok):
            # v3 external-content shape, the index was rebuilt + committed under
            # this client, AND the v4 shadow is present WITH its full trigger set.
            # Fast path: O(1), no scan, no rebuild, no shadow count(*) probe
            # (spec §5).
            return

        try:
            if needs_v3_shape:
                # v2 → v3: drop standalone FTS5 + triggers, then re-create in
                # external-content shape via schema.sql (CREATE IF NOT EXISTS
                # picks up the dropped tables).
                with self.transaction() as conn:
                    conn.execute("DROP TRIGGER IF EXISTS entities_ai_fts")
                    conn.execute("DROP TRIGGER IF EXISTS entities_ad_fts")
                    conn.execute("DROP TRIGGER IF EXISTS entities_au_fts")
                    conn.execute("DROP TABLE IF EXISTS entities_fts")
                    conn.execute("DROP TRIGGER IF EXISTS reference_ai_fts")
                    conn.execute("DROP TRIGGER IF EXISTS reference_ad_fts")
                    conn.execute("DROP TRIGGER IF EXISTS reference_au_fts")
                    conn.execute("DROP TABLE IF EXISTS reference_documents_fts")
                sql_text = _SCHEMA_PATH.read_text(encoding="utf-8")
                with self.connection() as conn:
                    conn.executescript(sql_text)
            # Rebuild the FTS indexes from the (intact) base tables and stamp the
            # crash-atomic marker in ONE transaction. If we crash here, the whole
            # transaction — marker included — rolls back, and the next open
            # rebuilds again (the exact failure Real #3 fixes). Only run when the
            # v3 rebuild marker is not yet set (or we just reshaped); a healthy v3
            # DB upgrading to v4 must not needlessly re-rebuild its FTS indexes.
            if needs_v3_shape or marker < _FTS_REBUILD_MARKER:
                with self.transaction() as conn:
                    self._rebuild_fts_indexes(conn)
                    conn.execute(f"PRAGMA user_version = {int(_FTS_REBUILD_MARKER)}")
            # v3 → v4: create + backfill the folded-trigram search shadow and stamp
            # _SHADOW_MARKER in ONE transaction (crash-atomic, same as #2). Also
            # runs when marker is already >= 4 but the shadow table is missing OR
            # any of its 10 triggers were dropped out-of-band (F1) — the heal for
            # a dropped/corrupt shadow. apply_shadow_migration is idempotent
            # (CREATE IF NOT EXISTS + DELETE + backfill), so recreating triggers
            # and re-backfilling restores shadow↔base consistency.
            if (marker < _SHADOW_MARKER or not shadow_ok or not shadow_triggers_ok
                    or not shadow_rendering_ok or not shadow_format_ok):
                from .shadow import apply_shadow_migration
                with self.transaction() as conn:
                    # The re-backfill is O(rows) and holds the write lock for
                    # the whole of it. The busy timeout a concurrent opener needs
                    # is widened in _ensure_schema, on the connection that waits.
                    apply_shadow_migration(conn)
                    conn.execute(f"PRAGMA user_version = {int(_SHADOW_MARKER)}")
        except StoreCorruptError:
            raise
        except (sqlite3.Error, StorageError, SchemaError) as e:
            raise SchemaError(
                f"FTS5 index migration/rebuild failed: {type(e).__name__}",
                recovery="Run `sibyl memory check --rebuild-index`. Your stored memories are unaffected: both search indexes rebuild from the base tables.",
            ) from e

    def _rebuild_fts_indexes(self, conn: sqlite3.Connection) -> None:
        """Repopulate every FTS5 index from its base table. Idempotent.

        External-content tables (entities / state_documents / reference_
        documents) use the FTS5 ``'rebuild'`` command. journal_events_fts is a
        STANDALONE FTS5 table (4 JSON columns concatenated into one searchable
        payload, no single content column to rebuild against), so 'rebuild' /
        'delete-all' are unavailable — it is cleared with a plain ``DELETE`` then
        backfilled from journal_events. Clearing first keeps the backfill
        duplicate-free when this runs against an already-populated index (the
        rebuild-on-upgrade path)."""
        self._rebuild_porter_indexes(conn)
        # v0.5.0 (spec §5): the folded-trigram search shadow is derived state too,
        # so the existing heal/rebuild path covers it. rebuild_shadow is a no-op
        # when the shadow table is absent (e.g. a fresh DB whose shadow is created
        # by the later v4 migration step, so this v3 rebuild must not require it).
        from .shadow import rebuild_shadow
        rebuild_shadow(conn)

    @staticmethod
    def _rebuild_porter_indexes(conn: sqlite3.Connection) -> None:
        """The four porter-unicode61 indexes only (the part of the rebuild a
        VACUUM makes necessary: they key on implicit base-table rowids)."""
        conn.execute("INSERT INTO entities_fts(entities_fts) VALUES('rebuild')")
        conn.execute("INSERT INTO state_documents_fts(state_documents_fts) VALUES('rebuild')")
        conn.execute("INSERT INTO reference_documents_fts(reference_documents_fts) VALUES('rebuild')")
        conn.execute("DELETE FROM journal_events_fts")
        conn.execute(
            """
            INSERT INTO journal_events_fts(rowid, ts, payload, tenant_id, event_id)
            SELECT rowid, ts,
                   COALESCE(evaluated,'') || ' ' || COALESCE(acted,'') || ' ' ||
                   COALESCE(forward,'') || ' ' || COALESCE(extra,''),
                   tenant_id, id
              FROM journal_events
            """
        )

    @staticmethod
    def _fts_marker(conn: sqlite3.Connection) -> int:
        """Read the crash-atomic FTS-rebuild marker (PRAGMA user_version).
        Returns 0 (never rebuilt) on any read failure."""
        try:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])
        except (sqlite3.Error, TypeError, IndexError):
            return 0

    def schema_version(self) -> int | None:
        """Return current schema version, or None if uninitialized."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT MAX(version) AS v FROM sibyl_memory_schema_version"
            ).fetchone()
            return row["v"] if row else None

    def _tighten_db_file_perms(self) -> None:
        """Set memory.db (and WAL/SHM sidecars if present) to mode 0600.

        Idempotent. Safe on systems where chmod is a no-op (Windows): we
        guard with hasattr. Errors during chmod are non-fatal: we want
        secure-by-default but won't block a working DB if the chmod call
        races a concurrent process or hits a read-only mount edge case.
        """
        if not hasattr(os, "chmod"):
            return  # platform without POSIX chmod (Windows)
        targets = [self.db_path]
        for suffix in _DB_SIDECAR_SUFFIXES:
            sidecar = self.db_path.with_name(self.db_path.name + suffix)
            if sidecar.exists():
                targets.append(sidecar)
        # Hardening #10: prefer an lchmod-style call that does NOT follow
        # symlinks where the platform supports it. On Linux, os.chmod is not in
        # os.supports_follow_symlinks (the kernel forbids chmod-ing a symlink),
        # so we fall back to a plain chmod AFTER an explicit is_symlink() skip —
        # never retargeting a symlink's chmod onto its victim.
        follow_supported = os.chmod in getattr(os, "supports_follow_symlinks", set())
        for path in targets:
            try:
                if path.is_symlink():
                    # Never chmod THROUGH a symlinked sidecar (a symlinked
                    # sidecar is already rejected at open; this is belt-and-
                    # suspenders for one planted between open and this call).
                    continue
                if follow_supported:
                    os.chmod(path, _DB_FILE_MODE, follow_symlinks=False)
                else:
                    os.chmod(path, _DB_FILE_MODE)
            except OSError:
                # Non-fatal: log nothing, defer to caller noticing if perms
                # are truly broken (write operations will fail downstream).
                pass

    @staticmethod
    def logical_size_bytes(conn: sqlite3.Connection) -> int:
        """Return the size the cap charges, read on ``conn``.

        W5 (2026-12-07): stored content bytes from the usage counter. Inside a
        write transaction the triggers have already added the staged rows, so
        the CAP-2 recheck ("true size immediately before commit") stays exact.
        Without a counter (never on a store this client opened, kept for safety)
        the live pages ``(page_count - freelist_count) * page_size``; 0 only on
        total failure (the caller treats 0 as "measurement unavailable" and
        fails closed, see ``client._verify_committed_size``).
        """
        from .usage import read_usage
        content = read_usage(conn)
        if content is not None:
            return content
        return _live_page_bytes(conn)

    @staticmethod
    def file_size_bytes(conn: sqlite3.Connection) -> int:
        """``page_count * page_size``: the database's logical file size, for
        status displays and compaction reports (never for the cap)."""
        try:
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            return int(page_count) * int(page_size)
        except (sqlite3.Error, TypeError, IndexError):
            return 0

    def _disk_bytes(self) -> int:
        """Bytes on disk: the main file plus its WAL."""
        total = 0
        for path in (self.db_path, self.db_path.with_name(self.db_path.name + "-wal")):
            try:
                total += path.stat().st_size
            except OSError:
                pass
        return total

    _FTS_TABLES = ("entities_fts", "state_documents_fts", "reference_documents_fts",
                   "journal_events_fts", "search_shadow")

    def optimize_fts(self, conn: sqlite3.Connection) -> dict[str, bool]:
        """Run the FTS5 'optimize' command on every FTS table (merged segments
        drop postings of deleted rows). Each in its own statement; a failure is
        recorded, never raised."""
        out: dict[str, bool] = {}
        for t in self._FTS_TABLES:
            try:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                (t,)).fetchone() is None:
                    continue
                conn.execute(f"INSERT INTO {t}({t}) VALUES('optimize')")
                out[t] = True
            except sqlite3.Error:
                out[t] = False
        return out

    _JOURNAL_FTS_BACKFILL = """
        INSERT INTO journal_events_fts(rowid, ts, payload, tenant_id, event_id)
        SELECT rowid, ts,
               COALESCE(evaluated,'') || ' ' || COALESCE(acted,'') || ' ' ||
               COALESCE(forward,'') || ' ' || COALESCE(extra,''),
               tenant_id, id
          FROM journal_events
    """

    def scrub_fts(self, conn: sqlite3.Connection) -> dict[str, bool]:
        """Rewrite every FTS index from the rows that still exist, so no term
        of a deleted row stays in an index page (W2, 2026-12-08; run by
        ``compact`` since 2026-12-13). The caller holds the write transaction.

        'optimize' is not enough for erasure. FTS5 records a delete as a
        tombstone entry under the deleted row's terms and only drops those
        entries when a merge writes the oldest level of the index. On a store
        with some history (a single merged segment below the last level, which
        is the normal state after automerge or an earlier optimize) the merge
        keeps the tombstones, 'optimize' then sees one segment and does
        nothing, and the erased words stay readable in ``*_data`` for good.
        VACUUM copies them along. So:

        * the three external-content porter indexes and the trigram shadow use
          the FTS5 'rebuild' command, which discards the whole index and
          reindexes from the content rows;
        * ``journal_events_fts`` is a standalone table ('rebuild' and
          'delete-all' are refused for it, and a plain DELETE only adds more
          tombstones), so it is dropped, recreated from its own stored DDL and
          backfilled. Its triggers live on ``journal_events`` and survive.

        ``secure_delete`` (on for every Storage connection) zeroes the pages
        the old indexes occupied. A failure is recorded per table, not raised
        (the caller decides; ``compact`` reports it)."""
        out: dict[str, bool] = {}

        def _has(name: str) -> bool:
            return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                (name,)).fetchone() is not None

        for t in ("entities_fts", "state_documents_fts", "reference_documents_fts",
                  "search_shadow"):
            try:
                if not _has(t):
                    continue
                conn.execute(f"INSERT INTO {t}({t}) VALUES('rebuild')")
                out[t] = True
            except sqlite3.Error:
                out[t] = False
        try:
            row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                               "AND name='journal_events_fts'").fetchone()
            if row is not None and row[0]:
                conn.execute("SAVEPOINT scrub_journal_fts")
                try:
                    conn.execute("DROP TABLE journal_events_fts")
                    conn.execute(row[0])
                    conn.execute(self._JOURNAL_FTS_BACKFILL)
                    conn.execute("RELEASE scrub_journal_fts")
                except sqlite3.Error:
                    conn.execute("ROLLBACK TO scrub_journal_fts")
                    conn.execute("RELEASE scrub_journal_fts")
                    raise
                out["journal_events_fts"] = True
        except sqlite3.Error:
            out["journal_events_fts"] = False
        return out

    def compact(self) -> dict[str, int]:
        """Reclaim free pages and rebuild every index (W5, 2026-12-07).

        1. ``before`` = bytes on disk (main + WAL).
        2. One transaction: ``scrub_fts`` rewrites every FTS index (the three
           porter indexes and the trigram shadow by FTS5 'rebuild', the journal
           index dropped, recreated and backfilled) from the rows that exist,
           so no word of a deleted row survives as an FTS5 tombstone; then FTS5
           'optimize' on all five, and ``PRAGMA user_version = 2``, below the
           FTS rebuild marker. That is the "indexes must be rebuilt" signal the
           open path already understands, so a crash anywhere after this step
           is healed by the next open. The scrub runs BEFORE the VACUUM so the
           pages the old index segments held are freed (and zeroed:
           ``secure_delete``) and the VACUUM copies none of them.
        3. Close every connection; ``VACUUM`` on a fresh autocommit connection
           with the migration busy timeout. The porter indexes are external
           content keyed on the implicit rowid of TEXT-keyed tables and the
           journal index reuses the journal rowid; SQLite may renumber those
           rowids on VACUUM, which is why step 4 is not optional.
        4. Under the widened timeout, one transaction rebuilds the porter and
           journal indexes and stamps the marker back (7 when the shadow is
           current: its map ids are an INTEGER PRIMARY KEY, which VACUUM keeps;
           otherwise 3 and ``_migrate_if_needed`` rebuilds the shadow too).
        5. Recount the usage counter, ``PRAGMA wal_checkpoint(TRUNCATE)``,
           tighten file modes.

        Erasure (finish-up 2026-12-13): delete a memory, then compact. After
        both, no text of the deleted row is left in the database file, its
        indexes or the WAL (``wal_truncated`` is false when another process
        holds a read transaction and the WAL could not be truncated; run it
        again when the other agents are idle). Forgetting archives: an
        archived body stays on disk by design. Backups made earlier still
        hold the text.

        This is the only caller of VACUUM in the package. Returns
        ``{"before_bytes", "after_bytes", "content_bytes", "indexes_scrubbed",
        "wal_truncated"}`` (the last two added 2026-12-13; ``indexes_scrubbed``
        maps each FTS table to True when its rewrite succeeded).
        """
        from .usage import recount
        before = self._disk_bytes()
        with self.transaction() as conn:
            scrubbed = self.scrub_fts(conn)
            self.optimize_fts(conn)
            conn.execute("PRAGMA user_version = 2")
        self.close()
        raw = sqlite3.connect(str(self.db_path), isolation_level=None,
                              timeout=_MIGRATION_BUSY_TIMEOUT_MS / 1000)
        try:
            raw.execute(f"PRAGMA busy_timeout = {int(_MIGRATION_BUSY_TIMEOUT_MS)}")
            raw.execute("PRAGMA secure_delete = ON")
            raw.execute("VACUUM")
        except sqlite3.Error as e:
            raise StorageError(
                f"Compaction failed: {type(e).__name__}",
                recovery="Close other agents using this memory store and retry. Nothing "
                         "was lost: the indexes rebuild on the next open.",
            ) from e
        finally:
            raw.close()
        with self.connection() as conn:
            conn.execute(f"PRAGMA busy_timeout = {int(_MIGRATION_BUSY_TIMEOUT_MS)}")
        try:
            # The porter indexes (and the journal index) key on base-table
            # rowids, so they are rebuilt. The shadow keys on its own map ids
            # (an INTEGER PRIMARY KEY, which VACUUM preserves) and joins by
            # business key, so a current, usable shadow is kept as is; any other
            # shadow is rebuilt by _migrate_if_needed below.
            from .shadow import (shadow_format_current, shadow_triggers_complete,
                                 shadow_usable)
            with self.transaction() as conn:
                self._rebuild_porter_indexes(conn)
                keep_shadow = (shadow_format_current(conn) and shadow_usable(conn)
                               and shadow_triggers_complete(conn))
                conn.execute(f"PRAGMA user_version = "
                             f"{int(_SHADOW_MARKER if keep_shadow else _FTS_REBUILD_MARKER)}")
            self._migrate_if_needed()
            with self.transaction() as conn:
                content = recount(conn)
            wal_truncated = False
            with self.connection() as conn:
                try:
                    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    wal_truncated = row is not None and int(row[0]) == 0
                except sqlite3.Error:
                    pass
            if wal_truncated:
                wal = Path(str(self.db_path) + "-wal")
                try:
                    wal_truncated = not wal.exists() or wal.stat().st_size == 0
                except OSError:
                    wal_truncated = False
        finally:
            with self.connection() as conn:
                conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_MS)}")
        self._tighten_db_file_perms()
        return {"before_bytes": before, "after_bytes": self._disk_bytes(),
                "content_bytes": content, "indexes_scrubbed": scrubbed,
                "wal_truncated": wal_truncated}

    def rebuild_indexes(self) -> None:
        """Rebuild every derived index from the base tables in ONE transaction:
        the porter FTS indexes, the trigram shadow (dropped and recreated with
        the local tokenizer clause), the markers, and the usage counter."""
        from .shadow import apply_shadow_migration
        from .usage import ensure_usage, recount
        with self.connection() as conn:
            conn.execute(f"PRAGMA busy_timeout = {int(_MIGRATION_BUSY_TIMEOUT_MS)}")
        try:
            with self.transaction() as conn:
                self._rebuild_fts_indexes(conn)
                apply_shadow_migration(conn)
                conn.execute(f"PRAGMA user_version = {int(_SHADOW_MARKER)}")
                ensure_usage(conn)
                recount(conn)
        finally:
            with self.connection() as conn:
                conn.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_MS)}")

    def more_rows_than(self, tables: tuple[str, ...], tenant_id: str, n: int) -> bool:
        """Do these canonical tables hold more than ``n`` rows for a tenant
        together? Stops at row ``n + 1``, so it costs the same on a store of any
        size; ``count_rows`` reads every row and does not."""
        left = n + 1
        with self.connection() as conn:
            for table in tables:
                if table not in ("entities", "state_documents", "journal_events",
                                 "reference_documents"):
                    raise StorageError(
                        f"more_rows_than: unknown table {table!r}",
                        recovery="Pass one of the canonical memory tables.",
                    )
                left -= conn.execute(
                    f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} WHERE tenant_id = ? LIMIT ?)",
                    (tenant_id, left),
                ).fetchone()[0]
                if left <= 0:
                    return True
        return False

    def count_rows(self, table: str, tenant_id: str) -> int:
        """Return COUNT(*) for a tenant in one of the canonical tables.

        CORE-6/MH-3 (2026-06-25 pre-launch audit): multi_record_search needs a
        corpus size for IDF weighting. It previously did
        ``len(list_entities(limit=100000))`` — a full materialization of every
        entity row (and a JSON decode of each body) just to count them. This is a
        cheap COUNT(*) that touches no bodies. ``table`` is matched against a
        fixed allowlist (never user input) so the interpolation is injection-safe;
        the tenant value is parameterized.
        """
        allowed = {
            "entities", "state_documents", "journal_events",
            "reference_documents", "archived_entities", "memory_links",
        }
        if table not in allowed:
            raise StorageError(
                f"count_rows: unknown table {table!r}",
                recovery="Pass one of the canonical memory tables.",
            )
        with self.connection() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
        return int(row["n"]) if row else 0

    def close(self) -> None:
        """Close all tracked connections (mainly for tests / shutdown).

        CORE-13 (2026-06-25 pre-launch audit): previously only the calling
        thread's TLS connection was closed, leaking every connection opened by
        a worker thread. Now reap the full registry so no fd / WAL handle is
        left open at shutdown.

        Real #2 (0.4.19): the registry now holds ``(weakref, conn)`` tuples.
        close() is safe to call from any thread — it closes every registered
        connection (including other threads') and clears only its OWN TLS slot;
        sibling threads detect their now-closed handle via the liveness probe in
        connection() and transparently reopen, so no thread is left poisoned.
        """
        with self._registry_lock:
            registry = list(self._conn_registry)
            self._conn_registry.clear()
        for _thread_ref, conn in registry:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        # Drop the calling thread's TLS slot so a later connection() reopens.
        # Other threads' TLS slots cannot be reached from here (threading.local
        # exposes only the calling thread's slot); they self-heal via the
        # connection() liveness probe.
        if getattr(self._tls, "conn", None) is not None:
            self._tls.conn = None
