"""Pre-sign-in memory adoption: DEFAULT_TENANT rows -> the account's tenant.

The product promise (0.9.0): memory written on this computer before sign-in is
never deleted and is readable again the moment you sign in. Before accounts,
unactivated installs wrote under ``DEFAULT_TENANT``; after sign-in every
surface resolves the account tenant (``tenant_id -> account_id``), so those
rows were invisible. This module moves them, LOCALLY:

* ONE local SQLite transaction (``BEGIN IMMEDIATE`` ... ``COMMIT``). A crash or
  error anywhere inside rolls the whole move back; there is no partial state.
* Nothing is deleted. Every DEFAULT_TENANT row in every tenant-scoped table is
  re-keyed to the target tenant; ids, bodies and timestamps are unchanged.
* Conflict rule (same business key in both tenants): KEEP BOTH, overwrite
  neither. The row already under the account keeps its key; the moved row gets
  ``<key> (before sign-in)`` (then ``(before sign-in 2)``, ...). Business keys
  are ``entities (category, name)``, ``state_documents document_key`` and
  ``reference_documents doc_key``; every other table is keyed by a random id and
  cannot conflict. Each rename is recorded in the audit row.
* Derived search state follows: the external-content FTS tables and the search
  shadow re-index entities/state/reference through their UPDATE triggers; the
  standalone journal FTS and the journal rows of the search shadow (append-only
  tables with no UPDATE trigger) are re-keyed explicitly in the same
  transaction.
* An audit row lands in ``tenant_adoptions`` (same transaction).
* No network, ever. Nothing here sends memory content (or anything else)
  anywhere.

Who may trigger it (spec deviation, documented in the 0.5.0 release notes):
``target_tenant`` must be the ``ten`` or ``sub`` of an entitlement the gate has
JUST verified and bound to this device. Automatic adoption (the client's first
gated operation for an account) runs at most once per account per store, and
ONLY when the store has never held another account (no data under another
tenant, no audit row for another account). Otherwise it is left to the explicit
``sibyl memory adopt`` command, which asks for confirmation.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable

from . import _links
from .storage import Storage, new_id

# Kept in sync with client.DEFAULT_TENANT (imported lazily there to avoid a
# cycle; a test asserts the two are equal).
DEFAULT_TENANT = "00000000-0000-0000-0000-000000000001"

RENAME_SUFFIX = " (before sign-in)"

# Every tenant-scoped base table in schema.sql. A test asserts this list equals
# every table with a tenant_id column that is not an FTS/shadow table, so a new
# table cannot be forgotten.
TENANT_TABLES = (
    "entities", "entity_relations", "state_documents", "journal_events",
    "revenue_events", "error_events", "reference_documents", "archived_entities",
    "flagged_actors", "skill_proposals", "learning_runs", "memory_links",
)

# Tables whose tenant_id is a derived copy that no UPDATE trigger maintains.
# (entities_fts / state_documents_fts / reference_documents_fts are
# external-content: their tenant_id column is read from the base row and their
# AU triggers re-index it.)
_JOURNAL_FTS = "journal_events_fts"
_SHADOW = "search_shadow"

TRIGGERS = ("auto", "command", "seen")


class AdoptionRefused(Exception):
    """The move was not attempted. ``reason`` is one of ``not_verified``,
    ``tenant_mismatch``, ``default_target``, ``other_account``."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass
class AdoptionResult:
    status: str                       # moved | nothing_to_move | skipped
    target_tenant: str
    counts: dict[str, int] = field(default_factory=dict)
    renamed: list[dict[str, str]] = field(default_factory=list)
    reason: str | None = None         # why skipped (auto path)
    # v6: moved edges identical to an edge the account already held (same fact;
    # the account's row kept). Recorded in the audit row too.
    dropped_duplicate_links: list[dict[str, Any]] = field(default_factory=list)
    # Every dropped moving edge (duplicates + rename collisions), audit shape
    # {id, from, to, relation, metadata, reason}.
    dropped_links: list[dict[str, Any]] = field(default_factory=list)
    # Edges NOT moved (left under DEFAULT_TENANT) because their endpoint is
    # ambiguous: an unstamped edge whose key has a "(before sign-in)" twin in
    # the account, or two different audited renames. Same audit shape.
    held_links: list[dict[str, Any]] = field(default_factory=list)
    # Edge sides re-pointed before the move: {id, side, from, to, how} with how
    # stamp | replay | collision.
    resolved_links: list[dict[str, Any]] = field(default_factory=list)
    # Moved edges with a side that exists in neither tenant (reported, kept).
    dangling_links: int = 0

    @property
    def moved(self) -> int:
        return sum(self.counts.values())


# ----------------------------------------------------------------------
# Read-only inspection
# ----------------------------------------------------------------------

def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def pending_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Rows per tenant table still under DEFAULT_TENANT (counts only)."""
    out: dict[str, int] = {}
    for t in TENANT_TABLES:
        n = conn.execute(f"SELECT COUNT(*) FROM {t} WHERE tenant_id = ?",
                         (DEFAULT_TENANT,)).fetchone()[0]
        if n:
            out[t] = int(n)
    return out


def _has_pending(conn: sqlite3.Connection) -> bool:
    for t in TENANT_TABLES:
        if conn.execute(f"SELECT 1 FROM {t} WHERE tenant_id = ? LIMIT 1",
                        (DEFAULT_TENANT,)).fetchone():
            return True
    return False


def other_accounts(conn: sqlite3.Connection, own: set[str]) -> bool:
    """True when this store has ever held an account other than ``own``: data
    under another tenant, or an audit row (sign-in or move) for another one."""
    allowed = set(own) | {DEFAULT_TENANT}
    marks = ",".join("?" for _ in allowed)
    params = tuple(allowed)
    for t in TENANT_TABLES:
        if conn.execute(f"SELECT 1 FROM {t} WHERE tenant_id NOT IN ({marks}) LIMIT 1",
                        params).fetchone():
            return True
    if _table_exists(conn, "tenant_adoptions"):
        if conn.execute(
            f"SELECT 1 FROM tenant_adoptions WHERE to_tenant NOT IN ({marks}) "
            f"OR account_id NOT IN ({marks}) LIMIT 1", params + params,
        ).fetchone():
            return True
    return False


def _account_seen(conn: sqlite3.Connection, account_id: str, target: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM tenant_adoptions WHERE account_id = ? OR to_tenant = ? LIMIT 1",
        (account_id, target),
    ).fetchone() is not None


# ----------------------------------------------------------------------
# The move
# ----------------------------------------------------------------------

def _free_name(taken: Callable[[str], bool], base: str) -> str:
    cand = base + RENAME_SUFFIX
    n = 2
    while taken(cand):
        cand = f"{base} (before sign-in {n})"
        n += 1
    return cand


def _resolve_conflicts(conn: sqlite3.Connection, target: str,
                       dropped: list | None = None) -> list[dict[str, str]]:
    """Rename every DEFAULT_TENANT row whose business key already exists under
    ``target``. The target's row is never touched. Edges follow the rename
    (rename_endpoint, same function); an entity rename moves only the edges
    stamped with THAT row (or unstamped); an edge that would duplicate an
    existing one is dropped into ``dropped`` instead of failing."""
    renamed: list[dict[str, str]] = []

    def _both(sql: str, *args: Any) -> bool:
        return conn.execute(sql, args).fetchone() is not None

    rows = conn.execute(
        "SELECT d.id, d.category, d.name FROM entities d JOIN entities t "
        "ON t.category = d.category AND t.name = d.name "
        "WHERE d.tenant_id = ? AND t.tenant_id = ?", (DEFAULT_TENANT, target),
    ).fetchall()
    for r in rows:
        cat = r[1]
        new = _free_name(lambda c: _both(
            "SELECT 1 FROM entities WHERE category = ? AND name = ? AND tenant_id IN (?, ?)",
            cat, c, DEFAULT_TENANT, target), r[2])
        conn.execute("UPDATE entities SET name = ? WHERE id = ?", (new, r[0]))
        # v6: edges are keyed by business key; rewrite BOTH endpoint columns of
        # the moved tenant's edges in this same transaction.
        _links.rename_endpoint(conn, DEFAULT_TENANT, "entity", cat, r[2], new,
                               entity_id=r[0], dropped=dropped)
        renamed.append({"table": "entities", "category": cat, "from": r[2], "to": new})

    for table, col in (("state_documents", "document_key"), ("reference_documents", "doc_key")):
        keys = [row[0] for row in conn.execute(
            f"SELECT d.{col} FROM {table} d JOIN {table} t ON t.{col} = d.{col} "
            f"WHERE d.tenant_id = ? AND t.tenant_id = ?", (DEFAULT_TENANT, target))]
        for key in keys:
            new = _free_name(lambda c: _both(
                f"SELECT 1 FROM {table} WHERE {col} = ? AND tenant_id IN (?, ?)",
                c, DEFAULT_TENANT, target), key)
            conn.execute(f"UPDATE {table} SET {col} = ? WHERE tenant_id = ? AND {col} = ?",
                         (new, DEFAULT_TENANT, key))
            _links.rename_endpoint(
                conn, DEFAULT_TENANT,
                "reference" if table == "reference_documents" else "state", "", key, new,
                dropped=dropped)
            renamed.append({"table": table, "from": key, "to": new})
            if table == "reference_documents":
                # An accepted skill proposal points at its reference doc by key.
                conn.execute(
                    "UPDATE skill_proposals SET accepted_doc_key = ? "
                    "WHERE tenant_id = ? AND accepted_doc_key = ?",
                    (new, DEFAULT_TENANT, key))
    return renamed


# ----------------------------------------------------------------------
# Edges whose DEFAULT-side endpoint is not live in DEFAULT (panel theme A)
# ----------------------------------------------------------------------
# Business-keyed edges attach to whatever later holds the key. Before moving
# memory_links, every DEFAULT edge side whose endpoint is NOT a live DEFAULT
# row (archived, deleted, or already moved by an earlier adoption, possibly a
# 0.9.0 one that never rewrote edges) is resolved, in this order (Fable
# consult Q3):
#   1. stamp: the side's entity id is a live row (either tenant) -> point the
#      side at that row's current name;
#   2. replay: unstamped side with an audited rename from an earlier adoption
#      into this target -> the renamed key (two different audited targets for
#      one key: HOLD, ambiguous);
#   3. hold: unstamped side, live in the target, and the target also holds a
#      "<key> (before sign-in ...)" twin -> not moved, recorded;
#   4. collision: an entity side live in the target under ANOTHER identity
#      (stamped id gone; archived in DEFAULT; or no earlier adoption could have
#      moved it there) -> renamed with the before-sign-in suffix in memory_links
#      and in the archived rows of that name, audited as a rename;
#   5. otherwise the side moves as is (dangling sides are counted).
# A rewrite that would duplicate an existing edge drops the moving copy
# (audited), never rolling the adoption back.

_DOC_TABLES = {"reference": ("reference_documents", "doc_key"),
               "state": ("state_documents", "document_key")}
_TABLE_TIER = {"entities": "entity", "reference_documents": "reference",
               "state_documents": "state"}


def _live(conn: sqlite3.Connection, tenant: str, tier: str, cat: str, key: str) -> bool:
    if tier == "entity":
        sql, args = ("SELECT 1 FROM entities WHERE tenant_id = ? AND category = ? AND name = ?",
                     (tenant, cat, key))
    else:
        table, col = _DOC_TABLES[tier]
        sql, args = f"SELECT 1 FROM {table} WHERE tenant_id = ? AND {col} = ?", (tenant, key)
    return conn.execute(sql, args).fetchone() is not None


def _has_twin(conn: sqlite3.Connection, tenant: str, tier: str, cat: str, key: str) -> bool:
    prefix = key + RENAME_SUFFIX[:-1]   # "<key> (before sign-in" (also matches " 2)")
    if tier == "entity":
        sql, args = ("SELECT 1 FROM entities WHERE tenant_id = ? AND category = ? "
                     "AND substr(name, 1, ?) = ? LIMIT 1", (tenant, cat, len(prefix), prefix))
    else:
        table, col = _DOC_TABLES[tier]
        sql = f"SELECT 1 FROM {table} WHERE tenant_id = ? AND substr({col}, 1, ?) = ? LIMIT 1"
        args = (tenant, len(prefix), prefix)
    return conn.execute(sql, args).fetchone() is not None


def _prior_renames(conn: sqlite3.Connection, target: str) -> tuple[dict[tuple, set], bool]:
    """Audited renames of earlier adoptions into ``target`` (0.9.0 or V1), keyed
    (tier, category, from) -> {to}; and whether any earlier adoption moved
    rows into ``target`` at all."""
    out: dict[tuple, set] = {}
    moved_before = False
    for kind, raw in conn.execute(
            "SELECT kind, renamed FROM tenant_adoptions WHERE from_tenant = ? AND to_tenant = ?",
            (DEFAULT_TENANT, target)):
        if kind != "seen":
            moved_before = True
        try:
            entries = json.loads(raw) if raw else []
        except ValueError:
            continue
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict):
                continue
            tier = _TABLE_TIER.get(e.get("table"))
            src, dst = e.get("from"), e.get("to")
            if tier and isinstance(src, str) and isinstance(dst, str):
                cat = e.get("category", "") if tier == "entity" else ""
                out.setdefault((tier, cat or "", src), set()).add(dst)
    return out, moved_before


def _key_taken(conn: sqlite3.Connection, target: str, tier: str, cat: str, key: str) -> bool:
    tenants = (DEFAULT_TENANT, target)
    if tier == "entity":
        for table in ("entities", "archived_entities"):
            if conn.execute(f"SELECT 1 FROM {table} WHERE tenant_id IN (?, ?) AND category = ? "
                            f"AND name = ? LIMIT 1", (*tenants, cat, key)).fetchone():
                return True
    else:
        table, col = _DOC_TABLES[tier]
        if conn.execute(f"SELECT 1 FROM {table} WHERE tenant_id IN (?, ?) AND {col} = ? LIMIT 1",
                        (*tenants, key)).fetchone():
            return True
    return conn.execute(
        "SELECT 1 FROM memory_links WHERE tenant_id IN (?, ?) AND ("
        "(from_tier = ? AND from_category = ? AND from_key = ?) OR "
        "(to_tier = ? AND to_category = ? AND to_key = ?)) LIMIT 1",
        (*tenants, tier, cat, key, tier, cat, key)).fetchone() is not None


def _resolve_edges(conn: sqlite3.Connection, target: str) -> dict[str, Any]:
    audit: dict[str, Any] = {"dropped": [], "held": [], "resolved": [], "renamed": [],
                             "dangling": 0}
    if not _table_exists(conn, "memory_links"):
        return audit
    prior, moved_before = _prior_renames(conn, target)
    rows = conn.execute(
        "SELECT id, from_tier, from_category, from_key, to_tier, to_category, to_key, "
        "relation_type, metadata, from_entity_id, to_entity_id FROM memory_links "
        "WHERE tenant_id = ? ORDER BY created_at, id", (DEFAULT_TENANT,)).fetchall()
    plans: list[tuple[Any, dict[str, Any]]] = []
    collisions: dict[tuple, set] = {}          # (tier, cat, key) -> stamps seen
    for r in rows:
        plan: dict[str, Any] = {}
        for side, (tier, cat, key, stamp) in (("from", (r[1], r[2], r[3], r[9])),
                                               ("to", (r[4], r[5], r[6], r[10]))):
            if _live(conn, DEFAULT_TENANT, tier, cat, key):
                continue
            if tier == "entity" and stamp:
                hit = conn.execute(
                    "SELECT category, name FROM entities WHERE id = ? AND tenant_id IN (?, ?)",
                    (stamp, DEFAULT_TENANT, target)).fetchone()
                if hit is not None:
                    if (hit[0], hit[1]) != (cat, key) and hit[0] == cat:
                        plan[side] = ("resolve", hit[1], "stamp")
                    continue
            renames = prior.get((tier, cat, key)) if not stamp else None
            if renames:
                if len(renames) > 1:
                    plan["hold"] = "ambiguous_rename"
                    break
                (dst,) = tuple(renames)
                if _live(conn, target, tier, cat, dst):
                    plan[side] = ("resolve", dst, "replay")
                    continue
            if not _live(conn, target, tier, cat, key):
                plan.setdefault("dangling", True)
                continue
            if not stamp and _has_twin(conn, target, tier, cat, key):
                plan["hold"] = "twin"
                break
            if tier != "entity":
                continue   # only an earlier adoption puts a DEFAULT doc key in the target
            archived = conn.execute(
                "SELECT 1 FROM archived_entities WHERE tenant_id = ? AND category = ? AND name = ? "
                "LIMIT 1", (DEFAULT_TENANT, cat, key)).fetchone() is not None
            if stamp or archived or not moved_before:
                plan[side] = ("collide", None, "archived" if archived else "dangling")
                collisions.setdefault((tier, cat, key), set()).add(stamp)
        plans.append((r, plan))

    names: dict[tuple, str] = {}
    for (tier, cat, key), stamps in collisions.items():
        new = _free_name(lambda c: _key_taken(conn, target, tier, cat, c), key)
        names[(tier, cat, key)] = new
        n_arch = conn.execute(
            "UPDATE archived_entities SET name = ? WHERE category = ? AND name = ? AND ("
            "tenant_id = ? OR (tenant_id = ? AND original_entity_id IN "
            "(SELECT value FROM json_each(?))))",
            (new, cat, key, DEFAULT_TENANT, target,
             json.dumps([s for s in stamps if s]))).rowcount
        audit["renamed"].append({"table": "archived_entities" if n_arch else "memory_links",
                                 "category": cat, "from": key, "to": new,
                                 "reason": "archived" if n_arch else "dangling"})

    for r, plan in plans:
        if "hold" in plan:
            audit["held"].append(_links._edge_dict(r, plan["hold"]))
            continue
        if plan.get("dangling"):
            audit["dangling"] += 1
        kw: dict[str, str] = {}
        for side, idx in (("from", 1), ("to", 4)):
            step = plan.get(side)
            if step is None:
                continue
            kind, new, how = step
            if kind == "collide":
                new = names[(r[idx], r[idx + 1], r[idx + 2])]
            kw[f"{side}_key"] = new
            audit["resolved"].append({"id": r[0], "side": side, "from": r[idx + 2], "to": new,
                                      "how": how if kind == "resolve" else "collision"})
        if kw:
            _links.rekey_edge(conn, r[0], dropped=audit["dropped"], **kw)
    return audit


def _move_table(conn: sqlite3.Connection, table: str, target: str) -> int:
    cur = conn.execute(f"UPDATE {table} SET tenant_id = ? WHERE tenant_id = ?",
                       (target, DEFAULT_TENANT))
    return int(cur.rowcount or 0)


def _move_links_except(conn: sqlite3.Connection, target: str, hold: list[str]) -> int:
    """memory_links move that leaves the held edges under DEFAULT_TENANT."""
    cur = conn.execute(
        "UPDATE memory_links SET tenant_id = ? WHERE tenant_id = ? "
        "AND id NOT IN (SELECT value FROM json_each(?))",
        (target, DEFAULT_TENANT, json.dumps(hold)))
    return int(cur.rowcount or 0)


def _trigger_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
    ).fetchone() is not None


def _move_derived(conn: sqlite3.Connection, target: str) -> None:
    """Re-key the derived copies no UPDATE trigger maintains.

    Since schema v7 (0.11.0, 2026-12-07) journal_events has UPDATE triggers for
    both its FTS index (``journal_events_au_fts``) and the search shadow
    (``journal_events_au_shadow``, which re-keys ``search_shadow_map``), so the
    base-table move above already re-keyed them and this is a no-op. The
    explicit re-key stays for a store whose triggers are missing."""
    if _table_exists(conn, _JOURNAL_FTS) and not _trigger_exists(conn, "journal_events_au_fts"):
        conn.execute(f"UPDATE {_JOURNAL_FTS} SET tenant_id = ? WHERE tenant_id = ?",
                     (target, DEFAULT_TENANT))
    if (_table_exists(conn, _SHADOW) and not _table_exists(conn, "search_shadow_map")
            and not _trigger_exists(conn, "journal_events_au_shadow")):
        conn.execute(f"UPDATE {_SHADOW} SET tenant_id = ? "
                     f"WHERE tier = 'journal' AND tenant_id = ?", (target, DEFAULT_TENANT))


def _record(conn: sqlite3.Connection, *, target: str, account_id: str, trigger: str,
            counts: dict[str, int], renamed: list[dict[str, str]],
            links_audit: dict[str, Any] | None = None) -> None:
    """``renamed`` is a homogeneous list of key renames ({table, category?, from,
    to, reason?}); edge outcomes (dropped / held / resolved / dangling) go in
    ``links_audit`` (JSON object), never mixed into ``renamed``."""
    la = None
    if links_audit and any(links_audit.get(k) for k in ("dropped", "held", "resolved", "dangling")):
        la = json.dumps({k: links_audit.get(k) for k in ("dropped", "held", "resolved", "dangling")},
                        sort_keys=True)
    conn.execute(
        "INSERT INTO tenant_adoptions (id, from_tenant, to_tenant, account_id, kind, "
        "counts, renamed, links_audit) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (new_id(), DEFAULT_TENANT, target, account_id, trigger,
         json.dumps(counts, sort_keys=True), json.dumps(renamed) if renamed else None, la),
    )


def adopt_default_tenant(
    storage: Storage,
    target_tenant: str,
    entitlement: Any,
    *,
    trigger: str = "command",
    confirm_other_accounts: bool = False,
) -> AdoptionResult:
    """Move every DEFAULT_TENANT row of ``storage`` to ``target_tenant``.

    ``entitlement`` must be the verified, device-bound Entitlement the gate
    just returned (``EntitlementGate.require``); ``target_tenant`` must be its
    ``ten`` or ``sub``. ``trigger``:

    * ``"auto"``: the client's first gated operation. Runs only when this store
      has no audit row for the account yet AND has never held another account;
      otherwise returns ``skipped`` (never raises for those). Always leaves an
      audit row for the account (``seen`` when nothing moved), so it is the
      FIRST sign-in only.
    * ``"command"``: ``sibyl memory adopt``. Moves whatever is under
      DEFAULT_TENANT now (idempotent: a re-run finds nothing and changes
      nothing). Raises ``AdoptionRefused("other_account")`` unless
      ``confirm_other_accounts`` when the store has held another account.
    """
    if trigger not in ("auto", "command"):
        raise ValueError("trigger must be 'auto' or 'command'")
    ten = getattr(entitlement, "ten", None)
    sub = getattr(entitlement, "sub", None)
    if not isinstance(ten, str) or not isinstance(sub, str) or not ten or not sub:
        raise AdoptionRefused("not_verified",
                              "No verified sign-in on this computer. Run sibyl init first.")
    if target_tenant == DEFAULT_TENANT:
        raise AdoptionRefused("default_target", "The target is the default tenant itself.")
    if target_tenant not in (ten, sub):
        raise AdoptionRefused("tenant_mismatch",
                              "The target tenant does not belong to the signed-in account.")
    own = {ten, sub}

    # Cheap pre-check outside the write lock: the common case (nothing under
    # DEFAULT_TENANT, account already seen) costs two indexed probes.
    with storage.connection() as conn:
        pending = _has_pending(conn)
        seen = _account_seen(conn, sub, target_tenant)
    if trigger == "auto" and seen:
        return AdoptionResult("skipped", target_tenant, reason="already_seen")
    if trigger == "command" and not pending:
        return AdoptionResult("nothing_to_move", target_tenant)

    with storage.transaction() as conn:
        # Re-check inside the lock (another process may have moved them).
        if trigger == "auto" and _account_seen(conn, sub, target_tenant):
            return AdoptionResult("skipped", target_tenant, reason="already_seen")
        if not _has_pending(conn):
            if trigger == "auto":
                _record(conn, target=target_tenant, account_id=sub, trigger="seen",
                        counts={}, renamed=[])
            return AdoptionResult("nothing_to_move", target_tenant)
        if other_accounts(conn, own):
            if trigger == "auto":
                # Not ours to merge automatically. No audit row: the explicit
                # command (with its confirmation) stays the way forward.
                return AdoptionResult("skipped", target_tenant, reason="other_account")
            if not confirm_other_accounts:
                raise AdoptionRefused(
                    "other_account",
                    "This computer's memory store also holds another account's memory. "
                    "Confirm before moving the rows written before sign-in into this account.")
        dropped: list[dict[str, Any]] = []
        renamed = _resolve_conflicts(conn, target_tenant, dropped)
        la = _resolve_edges(conn, target_tenant)
        renamed += la.pop("renamed")
        dropped += la["dropped"]
        held_ids = [h["id"] for h in la["held"]]
        # v6: an edge identical to one the target already holds is the same
        # fact. The target row is never touched; the moved copy is dropped and
        # recorded, instead of the UNIQUE failing (and rolling back) the move.
        dups = _links.drop_adoption_duplicates(conn, DEFAULT_TENANT, target_tenant,
                                               exclude=held_ids)
        dropped += dups
        la["dropped"] = dropped
        movable = sum(pending_counts(conn).values()) - len(held_ids)
        if movable <= 0 and not renamed and not dropped and not la["resolved"]:
            # Only held edges remain: nothing to do until the twin is resolved.
            # No audit row per re-run (Fable consult Q5).
            if trigger == "auto":
                _record(conn, target=target_tenant, account_id=sub, trigger="seen",
                        counts={}, renamed=[])
            return AdoptionResult("nothing_to_move", target_tenant, held_links=la["held"])
        counts: dict[str, int] = {}
        for table in TENANT_TABLES:
            if table == "memory_links" and held_ids:
                n = _move_links_except(conn, target_tenant, held_ids)
            else:
                n = _move_table(conn, table, target_tenant)
            if n:
                counts[table] = n
        _move_derived(conn, target_tenant)
        _record(conn, target=target_tenant, account_id=sub, trigger=trigger,
                counts=counts, renamed=renamed, links_audit=la)
    return AdoptionResult("moved", target_tenant, counts=counts, renamed=renamed,
                          dropped_duplicate_links=dups, dropped_links=dropped,
                          held_links=la["held"], resolved_links=la["resolved"],
                          dangling_links=la["dangling"])


def adoption_history(storage: Storage) -> list[dict[str, Any]]:
    """The audit rows, newest first (no memory content beyond renamed keys)."""
    with storage.connection() as conn:
        rows = conn.execute(
            "SELECT from_tenant, to_tenant, account_id, kind, moved_at, counts, renamed, "
            "links_audit FROM tenant_adoptions ORDER BY moved_at DESC, rowid DESC").fetchall()
    out = []
    for r in rows:
        out.append({
            "from_tenant": r[0], "to_tenant": r[1], "account_id": r[2], "trigger": r[3],
            "moved_at": r[4], "counts": json.loads(r[5] or "{}"),
            "renamed": json.loads(r[6]) if r[6] else [],
            "links": json.loads(r[7]) if r[7] else {},
        })
    return out


__all__ = [
    "AdoptionRefused", "AdoptionResult", "DEFAULT_TENANT", "RENAME_SUFFIX",
    "TENANT_TABLES", "adopt_default_tenant", "adoption_history", "other_accounts",
    "pending_counts",
]
