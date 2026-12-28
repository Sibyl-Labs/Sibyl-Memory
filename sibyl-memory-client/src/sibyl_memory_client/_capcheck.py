"""Hard-cap enforcement with server-authoritative tier verification.

Design (v0.3.0):

    1. Every write call (set_entity, write_event, set_state, set_reference)
       calls _check_write_allowed(proposed_delta_bytes).
    2. Three fast paths skip the server call:
       a) tier in PAID_TIERS (locally cached, refreshed weekly)
       b) db_size + delta would still be well under the cap
       c) we have a recent cached server result that says we're under-cap
    3. The slow path (only fires at the cap boundary) hits the server endpoint
       POST /api/plugin/check-write with current_size + proposed_delta. The
       server is the authoritative source for tier: credentials.json
       tampering is detected here because the server looks up the real tier
       from the server-side account database.
    4. Server response is cached for 7 days. After that, the next write at the
       cap forces a refresh. Users who go offline keep working under the
       cached result; if their cached tier says paid, they keep their grant
       for up to a week.
    5. Offline at the cap boundary with NO cache: hard block with a clear
       error pointing at the upgrade URL.

The local-first promise is preserved: no memory *content* ever crosses the
network. The check-write endpoint receives only account/verification
identifiers, never entity bodies.

0.9.0 (spec account-gated 3.1, 5.5, D11): a MemoryClient-built gate sends
``account_id``, ``session_token``, ``current_size_bytes``,
``proposed_delta_bytes`` and ``entitlement`` (the server-signed SE1 token,
when the device holds a verified one). It no longer sends
``credentials_claim`` / ``credentials_signature``, which took the account
email + wallet off this wire (the Contract PII follow-up). A CapGate built
directly WITHOUT ``entitlement_token_fn`` (legacy direct use) keeps the old
HMAC-claim payload. This docstring is the honest enumeration.

Server answers a new client can meet (spec 5.6): 403 ``entitlement_invalid``
(the presented token failed verification: re-run ``sibyl init``) and, after
the ``min_client_version`` cutoff, 403 ``client_too_old`` (update the plugin).
Both are authoritative denials (TierAuthError): the free cap is enforced and
the message names the one action.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# v0.4.0: CapExceededError + TierVerificationError live in exceptions.py
# (canonical exception module). _capcheck imports them back so existing
# callers that import from `sibyl_memory_client._capcheck` still resolve.
# The MCP server (sibyl-memory-mcp >= 0.1.2) imports from the canonical
# `.exceptions` path; this re-export keeps the historical path alive too.
from . import tiers as _tiers
from .tiers import FREE, PAID_TIERS, SOFT_CAPS, cap_label, free_cap_label, is_paid  # noqa: F401  (PAID_TIERS re-exported)

_FREES_ROOM = ("Deleting frees room; forgotten (archived) memories still count until you run "
               "sibyl memory purge.")


def _mb(n: int, *, beside: str | None = None) -> str:
    """Megabytes, one decimal; two when one decimal would print the same figure
    as ``beside`` (a store just over the cap never prints the cap's own figure)."""
    one = f"{n / (1024 * 1024):.1f} MB"
    if beside is not None and one.replace(".0 MB", " MB") == beside:
        return f"{n / (1024 * 1024):.2f} MB"
    return one


def over_cap_message(current: int, cap: int) -> str:
    """The refusal for a Free account whose stored memory is over its cap
    (cap cutover spec 5.1). Says how much is stored, the cap, that nothing was
    deleted, and the two ways forward."""
    label = cap_label(cap)
    return (f"Your memory holds {_mb(current, beside=label)} and the Free plan stores up to "
            f"{label}. Nothing was deleted, and you can still read and search everything. "
            "To write again, delete memories you no longer need, or upgrade to Pro: sibyl upgrade. "
            "To free space: delete memories you no longer need, and run `sibyl memory purge` "
            "to permanently delete forgotten ones.")
from .exceptions import (  # noqa: F401  (re-exported for backwards compat)
    CapExceededError,
    SibylMemoryError,
    TierAuthError,
    TierVerificationError,
)

# ----------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------

# History: raised 2026-08-06 (operator directive) from 2 MiB to compensate for the
# v0.5.0 folded-trigram search shadow's added on-disk footprint (spec §6).
# Since 0.11.0 (W5, 2026-12-07) the cap measures stored content bytes (indexes
# and free pages are not counted; see usage.py). R9 (2026-12-08): the cap is
# 1,572,864 bytes of stored content, archived rows included; deleting frees room.
FREE_TIER_CAP_BYTES = SOFT_CAPS[FREE]  # the one free cap lives in tiers (free_cap_label())
GRACE_PERIOD_SECONDS = 7 * 24 * 60 * 60  # 7 days
# A cached Free answer is honored without the server for up to this long: the
# offline branch of _refresh_and_check and the in-transaction recheck use the
# same rule (cap cutover spec 13.2, builder check 4).
OFFLINE_CACHE_SECONDS = 2 * GRACE_PERIOD_SECONDS  # 14 days
# A tier cache stamped further ahead of this client's clock than this is not a
# record this client wrote: it is ignored (the next capped write asks again).
CACHE_FUTURE_SKEW_SECONDS = 300
# PAID_TIERS (re-exported for backwards compat) is the shared tiers set:
# canonical pro + elite plus the legacy aliases older servers may still send.
# Every membership test below goes through tiers.is_paid (case and whitespace
# tolerant; an unknown label is not paid).

DEFAULT_CHECK_WRITE_URL = "https://api.sibyllabs.org/api/plugin/check-write"
CHECK_WRITE_PATH = "/api/plugin/check-write"
DEFAULT_UPGRADE_URL = "https://docs.sibyllabs.org/memory/tiers"
DEFAULT_CACHE_PATH = "~/.sibyl-memory/tier_cache.json"

# Network timeout for the check-write call. Short to keep latency tolerable
# on the user's first write at the cap.
HTTP_TIMEOUT_SECONDS = 4.0

# Bounded retry for transient verification failures (v0.4.14). Under sustained
# free-tier write volume the server can return a rate-limit-shaped 429; a couple
# of short backoff retries clears the transient case before we treat the call as
# unreachable. Kept small so worst-case added latency stays ~1.2s.
#
# CAP-5 / CORE-2 (2026-06-25 pre-launch audit): 401 and 403 are NO LONGER
# retryable and must NEVER route into the fail-open path. A 401/403 is the
# server's authoritative "you are not entitled" (bad/expired/forged token, or
# tier revoked) — retrying then failing open would let a forged token write past
# the cap. _refresh_and_check now treats any TierAuthError (raised on 401/403)
# as a hard denial: enforce the free cap, never fail open. Genuine rate limiting
# must be a 429 (still retryable), not a 401.
RETRYABLE_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
# Authoritative "not entitled" codes: hard-deny, never fail-open.
AUTH_DENY_HTTP_CODES = frozenset({401, 403})
CHECK_WRITE_MAX_RETRIES = 2
CHECK_WRITE_RETRY_BACKOFF = 0.4  # seconds, exponential: 0.4, 0.8

# Fail-open safety ceiling (v0.4.14). When tier verification is unreachable and
# there is no usable cache, the write is allowed to avoid silent data loss
# (durability > cap enforcement during an outage; the server reconciles on the
# next reachable check). This is bounded: a permanently offline free user can
# still only grow to FAIL_OPEN_CEILING_MULT x the cap before hard-blocking, so
# the concession can't be abused indefinitely.
FAIL_OPEN_CEILING_MULT = 4


# ----------------------------------------------------------------------
# Cache
# ----------------------------------------------------------------------

@dataclass
class TierCacheEntry:
    """A single tier-check result cached on disk.

    Fields:
        account_id, tier, checked_at, cap_bytes, last_known_size: original
            v0.3.0 schema fields.
        grace_seconds: legacy local grace window (default 7d).
        server_expires_at: T1-4 anchor (v0.3.2+). The server-supplied
            subscription expiry (epoch seconds). When set, this is the
            authoritative end-of-validity. Cache is honored only while
            `now < min(checked_at + grace_seconds, server_expires_at)`.
            For staker/free tier this is None (cache uses grace_seconds only).
        cache_token: T1-2-lite (v0.3.2+). Opaque token issued by the
            server (currently a copy of `credentials.signature`). Sent back
            on every cap-check so the server can detect tampering of the
            cache file. Authoritative cap decision still comes from the
            server-side tier lookup.
        cap_basis: the server's ``cap_basis`` for this answer (cap cutover
            2026-12-14): ``"content"`` when the server metered stored content
            for a content-metering client, ``"file"`` for an old client's
            answer, None in an entry written before the field existed. Only a
            ``"content"`` entry can carry the grace-window cap; any other is
            held to the final Free cap (the file is unsigned and shared with
            older clients on the same machine).
    """
    account_id: str
    tier: str
    checked_at: float          # epoch seconds when we got the result
    cap_bytes: int | None      # None = uncapped (paid)
    last_known_size: int = 0   # the size we reported when we made the check
    grace_seconds: int = GRACE_PERIOD_SECONDS
    server_expires_at: float | None = None
    cache_token: str | None = None
    cap_basis: str | None = None

    @property
    def expires_at(self) -> float:
        local = self.checked_at + self.grace_seconds
        if self.server_expires_at is not None:
            return min(local, self.server_expires_at)
        return local

    @property
    def is_fresh(self) -> bool:
        return time.time() < self.expires_at


class TierCache:
    """File-backed tier cache. Mode 0600. Single entry per file."""

    def __init__(self, path: str | Path = DEFAULT_CACHE_PATH) -> None:
        raw = Path(path).expanduser()
        # Hardening #3: resolve only the PARENT directory and keep the final
        # component literal. A full ``.resolve()`` follows a symlinked cache
        # file, which made the ``is_symlink()`` guard in load()/store() dead
        # code (SEC-11 was silently defeated — a swapped symlink was followed).
        # Resolving just the parent still canonicalizes a relocated/
        # containerized home while leaving the cache file itself detectable as
        # a symlink.
        self.path = raw.parent.resolve() / raw.name
        created = not self.path.parent.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Hardening #4a: ``mkdir(mode=0o700)`` is a no-op when the directory
        # already exists, so a pre-existing 0o755 dir keeps its loose mode under
        # the process umask. Tighten explicitly (best-effort; guarded for
        # platforms without POSIX chmod). W11 (2026-12-07): same rule as
        # Storage: only a directory this call created or the plugin home is
        # tightened; the cache file itself is always 0600.
        from .storage import _is_plugin_home, _tighten_dir
        if created or _is_plugin_home(self.path.parent):
            _tighten_dir(self.path.parent)

    def load(self) -> TierCacheEntry | None:
        """Load the cache entry. v0.3.3 hardens against symlink swapping:
        refuses to follow symlinks (SEC-11). Returns None on missing,
        symlinked, corrupted, or unreadable cache."""
        if not self.path.exists():
            return None
        try:
            # SEC-11: reject symlinks. A low-privilege attacker who once had
            # write to ~/.sibyl-memory could symlink the cache to /dev/null
            # or another sensitive file.
            if self.path.is_symlink():
                return None
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            server_exp = raw.get("server_expires_at")
            return TierCacheEntry(
                account_id=raw["account_id"],
                tier=raw["tier"],
                checked_at=float(raw["checked_at"]),
                cap_bytes=raw.get("cap_bytes"),
                last_known_size=int(raw.get("last_known_size", 0)),
                grace_seconds=int(raw.get("grace_seconds", GRACE_PERIOD_SECONDS)),
                server_expires_at=(float(server_exp) if server_exp is not None else None),
                cache_token=raw.get("cache_token"),
                cap_basis=(raw.get("cap_basis") if isinstance(raw.get("cap_basis"), str)
                           else None),
            )
        except (OSError, KeyError, ValueError, json.JSONDecodeError):
            return None  # corrupted cache, treat as missing

    def store(self, entry: TierCacheEntry) -> None:
        """Atomic store with mode 0o600 set at creation (not after the fact).

        SEC-2 hardening (v0.3.3): open-with-mode (not write_text() + chmod())
        avoids a world-readable window between syscalls.

        Real #5 (0.4.19): the temp file now gets a UNIQUE name via
        ``tempfile.mkstemp`` instead of a fixed ``<name>.tmp``. Two cap checks
        running concurrently — Hermes opens a fresh thread per turn, and
        multiple processes can share ``~/.sibyl-memory`` — previously unlinked
        each other's in-flight ``<name>.tmp`` and crashed ``os.replace`` with a
        FileNotFoundError, so a cache-persist attempt could fail the caller's
        memory write. mkstemp creates the file O_CREAT|O_EXCL with mode 0o600
        (no fixed-name collision, no world-readable window); we write + fsync,
        then atomically rename over the destination.

        Hardening #3: a symlinked destination is refused (never written
        THROUGH). The raw literal path preserved in __init__ makes this
        ``is_symlink()`` check meaningful again.
        """
        # Hardening #3: never persist THROUGH a symlinked cache path. os.replace
        # would swap the link itself rather than follow it, but refusing keeps
        # load()/store() symmetric and avoids writing under an attacker-planted
        # link at all.
        if self.path.is_symlink():
            return
        payload = {
            "account_id": entry.account_id,
            "tier": entry.tier,
            "checked_at": entry.checked_at,
            "cap_bytes": entry.cap_bytes,
            "last_known_size": entry.last_known_size,
            "grace_seconds": entry.grace_seconds,
            "server_expires_at": entry.server_expires_at,
            "cache_token": entry.cache_token,
            "cap_basis": entry.cap_basis,
        }
        data = json.dumps(payload, indent=2).encode("utf-8")
        # Unique temp name in the SAME directory: the atomic os.replace stays a
        # same-filesystem rename, and no two writers can collide on one name.
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, str(self.path))
        except BaseException:
            # Never leave a stray temp file behind on any failure (the successful
            # path has already renamed tmp_name away, so this only fires on error).
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def clear(self) -> None:
        if self.path.exists():
            self.path.unlink()


# ----------------------------------------------------------------------
# Account-level size aggregation (v0.4.18)
# ----------------------------------------------------------------------

_SIZE_CACHE: dict[str, tuple[tuple, int]] = {}
_SIZE_LOCK = threading.Lock()


def _store_signature(path: Path) -> tuple:
    """(mtime_ns, size) of a store file and its -wal: two stat calls."""
    sig = []
    for p in (path, path.with_name(path.name + "-wal")):
        try:
            st = p.stat()
            sig += [st.st_mtime_ns, st.st_size]
        except OSError:
            sig += [None, None]
    return tuple(sig)


def _cached_size(path: Path, resolved: str) -> int:
    """``db_size_bytes(path)``, recomputed only when the file or its WAL changed
    (R10: another store is sized without opening a connection per write)."""
    from .storage import db_size_bytes
    sig = _store_signature(path)
    with _SIZE_LOCK:
        hit = _SIZE_CACHE.get(resolved)
    if hit is not None and hit[0] == sig:
        return hit[1]
    n = db_size_bytes(path)
    with _SIZE_LOCK:
        _SIZE_CACHE[resolved] = (sig, n)
    return n


def aggregate_db_size(primary_db: str | Path, *, primary_bytes: int | None = None) -> int:
    """Total stored content bytes (indexes and free pages are not counted)
    across every memory.db an agent on this machine resolves.

    The FREE-tier cap is per ACCOUNT, not per DB file. Sizing only the store
    being written to lets N stores yield N times the cap on one free account
    (Discord report 2026-06-11: 6.29 MB across 9 stores). This walks every
    store an agent on this machine can resolve and sums them:

      - ``primary_db`` (the store the current client is writing to)
      - ``~/.sibyl-memory/memory.db`` (SDK default location)
      - ``$HERMES_HOME/sibyl/memory.db`` (Hermes adapter; ``HERMES_HOME``
        defaults to ``~/.hermes``)
      - ``$HERMES_HOME/sibyl/profiles/<p>/memory.db`` for each profile dir
      - ``$SIBYL_MEMORY_DB`` override, when set

    Candidates are deduped by resolved path. Missing or unreadable
    candidates contribute 0; this function never raises.

    R10 (0.11.0): ``primary_bytes`` is the primary store's content size read
    on the writer's already-open connection; every other store is sized from a
    cache keyed by its file and WAL signature, so a steady-state write opens no
    connection at all.

    COMPOSITION WITH CAP-1 (0.4.15): each existing candidate is sized with
    ``storage.db_size_bytes``: stored content bytes from the usage counter
    (0.11.0, W5), or for a store not yet opened by 0.11.0 the same content
    figure recounted read-only (F1, 2026-12-13; never its file size), falling
    back to main + -wal + -shm file bytes only for a store that cannot be
    read; NOT a plain ``st_size``. Committed data still living in a store's -wal
    journal therefore counts toward the account footprint. Summing raw
    ``st_size`` per file here would silently regress CAP-1 for every store
    in the walk.
    """
    candidates: list[Path] = [
        Path(primary_db).expanduser(),
        Path.home() / ".sibyl-memory" / "memory.db",
    ]
    if os.environ.get("HERMES_HOME"):
        hermes_home = Path(os.environ["HERMES_HOME"]).expanduser()
    else:
        hermes_home = Path.home() / ".hermes"
    candidates.append(hermes_home / "sibyl" / "memory.db")
    profiles_dir = hermes_home / "sibyl" / "profiles"
    try:
        if profiles_dir.is_dir():
            for prof in sorted(profiles_dir.iterdir()):
                candidates.append(prof / "memory.db")
    except OSError:
        pass
    if os.environ.get("SIBYL_MEMORY_DB"):
        candidates.append(Path(os.environ["SIBYL_MEMORY_DB"]).expanduser())

    seen: set[str] = set()
    total = 0
    for i, path in enumerate(candidates):
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
        if resolved in seen:
            continue
        seen.add(resolved)
        if i == 0 and primary_bytes is not None:
            total += int(primary_bytes)
            continue
        try:
            if path.is_file():
                # WAL-inclusive per-store size (CAP-1), never plain st_size.
                total += _cached_size(path, resolved)
        except OSError:
            continue
    return total


# ----------------------------------------------------------------------
# Server check
# ----------------------------------------------------------------------

CLIENT_TOO_OLD_MESSAGE = (
    "update the plugin: pip install -U sibyl-memory-client sibyl-memory-mcp "
    "sibyl-memory-hermes sibyl-memory-cli"
)
ENTITLEMENT_INVALID_MESSAGE = (
    "Sibyl Labs did not accept this computer's sign-in file (damaged, expired "
    "or from another computer). Run sibyl init to sign in again. Your local "
    "memory is kept."
)


def _error_code(err: Any) -> str | None:
    """The api's ``code`` field from an HTTPError body, or None. Bounded read;
    never echoes the server's free-text error (SEC-9)."""
    try:
        raw = err.read(4097)
    except Exception:
        return None
    if not raw or len(raw) > 4096:
        return None
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) and len(code) <= 64 else None

def resolve_check_write_url() -> str:
    """The check-write URL on the same base the CLI and the sign-in use
    (``SIBYL_API_BASE``, else production). The call carries the session
    bearer, so a base the bearer may not go to (not https ``*.sibyllabs.org``
    and not a loopback host) keeps the production default instead."""
    from ._entitlement import _api_base, _bearer_allowed
    url = _api_base() + CHECK_WRITE_PATH
    return url if _bearer_allowed(url) else DEFAULT_CHECK_WRITE_URL


def _default_check_write_fn(
    url: str,
    payload: dict[str, Any],
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Default network transport for the check-write call.

    Stdlib urllib transport; TLS trust comes from the shared certifi-backed
    context (``_trust.https_context()``) so macOS framework-build Pythons,
    which ship an empty OpenSSL trust store, verify api.sibyllabs.org
    correctly (certifi is a declared runtime dependency). If the
    call fails (timeout, network error, non-2xx), raises TierVerificationError.
    Callers can pass in a custom fn for testing or for using their own
    HTTP client.
    """
    import urllib.request
    import urllib.error
    from ._trust import https_context
    body = json.dumps(payload).encode("utf-8")
    # User-Agent sourced from installed metadata so version drift is impossible.
    try:
        from importlib.metadata import version as _pkg_version, PackageNotFoundError
        try:
            _ua_ver = _pkg_version("sibyl-memory-client")
        except PackageNotFoundError:
            _ua_ver = "0.0.0+source"
    except Exception:
        _ua_ver = "0.0.0+source"
    # v0.4.1 (auth-redesign wave 1 step 15): forward-compat with the
    # server bearer model. If the payload carries a bearer_token (new server protocol)
    # OR session_token (v1 backward compat where bearer == session), send it
    # as `Authorization: Bearer <token>` in addition to the body field. Server
    # accepts either path; this aligns the SDK to the new protocol without
    # breaking older servers that only read the body.
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"sibyl-memory-client/{_ua_ver}",
        "Accept": "application/json",
    }
    # 0.9.0: the entitlement also rides as X-Sibyl-Entitlement (spec 5.6; the
    # api reads body.entitlement first, the header is the same token).
    ent_value = payload.get("entitlement")
    if isinstance(ent_value, str) and ent_value:
        headers["X-Sibyl-Entitlement"] = ent_value
    auth_value = payload.get("bearer_token") or payload.get("session_token")
    if auth_value:
        headers["Authorization"] = f"Bearer {auth_value}"
    req = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method="POST",
    )
    # v0.4.14: bounded retry on transient verification failures. Under sustained
    # free-tier write volume the server can return a rate-limit-shaped 401/429
    # (the silent-write-loss path reported in beta). A couple of short backoff
    # retries clears the transient case before the caller treats verification as
    # unreachable. A clean non-retryable HTTP error (e.g. 400/403/404) still
    # raises immediately so we don't add latency to genuine failures.
    for attempt in range(CHECK_WRITE_MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=https_context()) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            # CAP-5 / CORE-2: 401/403 are authoritative "not entitled". Do not
            # retry and do not let them reach the generic TierVerificationError
            # branch (which is fail-open eligible). Raise the distinct
            # TierAuthError so _refresh_and_check hard-denies at the free cap.
            if e.code in AUTH_DENY_HTTP_CODES:
                server_code = _error_code(e)
                if server_code == "client_too_old":
                    msg = CLIENT_TOO_OLD_MESSAGE
                elif server_code == "entitlement_invalid":
                    msg = ENTITLEMENT_INVALID_MESSAGE
                else:
                    msg = (f"Sibyl Labs refused to authorize this account "
                           f"(HTTP {e.code}). Re-activate to continue.")
                err = TierAuthError(msg)
                err.server_code = server_code
                err.http_status = e.code
                raise err from e
            if e.code in RETRYABLE_HTTP_CODES and attempt < CHECK_WRITE_MAX_RETRIES:
                time.sleep(CHECK_WRITE_RETRY_BACKOFF * (2 ** attempt))
                continue
            # T2-3 fix: do NOT synthesize a fake "free tier" decision on HTTP
            # error. Previously a transient 502 would write `{tier:free,
            # cap_bytes:<free cap>}` into the cache for a legitimately paid user,
            # locking them out for up to 7 days. Now we raise
            # TierVerificationError: the caller (_refresh_and_check) falls back
            # to a recent cache if one exists, or fails open for no-cache writes.
            # SEC-9 (v0.3.3): do not echo the server-side `error` string (verbose
            # internal detail / potential PII) into user logs.
            raise TierVerificationError(
                f"Sibyl Labs returned HTTP {e.code} while verifying your account. "
                f"Retry shortly.",
            ) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < CHECK_WRITE_MAX_RETRIES:
                time.sleep(CHECK_WRITE_RETRY_BACKOFF * (2 ** attempt))
                continue
            raise TierVerificationError(
                f"Could not reach Sibyl Labs to verify your account: {type(e).__name__}",
            ) from e


# ----------------------------------------------------------------------
# Cap gate
# ----------------------------------------------------------------------

class CapGate:
    """Orchestrates the cap check across the SDK write paths.

    Args:
        account_id: the account_id from credentials.json (None for
            unactivated users; the gate behaves as free tier with no
            server check capability)
        session_token: bearer token sent with the check-write call
        db_size_fn: callable returning the current SQLite db size in bytes
        local_tier_hint: initial tier from credentials.json (advisory; the
            server's answer always wins when we have one)
        cache: TierCache instance (defaults to ~/.sibyl-memory/tier_cache.json)
        check_url: full URL to the check-write endpoint (default: resolved
            from SIBYL_API_BASE by resolve_check_write_url())
        check_fn: pluggable transport (default: stdlib urllib)
    """

    def __init__(
        self,
        *,
        account_id: str | None,
        session_token: str | None,
        db_size_fn: Callable[[], int],
        local_tier_hint: str = FREE,
        cache: TierCache | None = None,
        check_url: str | None = None,
        check_fn: Callable[..., dict[str, Any]] | None = None,
        cap_bytes: int | None = None,
        credentials_claim: dict[str, Any] | None = None,
        credentials_signature: str | None = None,
        entitlement_tier_fn: Callable[[], str | None] | None = None,
        entitlement_token_fn: Callable[[], str | None] | None = None,
        on_auth_denied: Callable[[str | None], None] | None = None,
        entitlement_now_fn: Callable[[], int | float | None] | None = None,
        entitlement_cap_fn: Callable[[], int | None] | None = None,
    ) -> None:
        self.account_id = account_id
        self.session_token = session_token
        self._db_size_fn = db_size_fn
        self._local_hint = local_tier_hint
        self._cache = cache if cache is not None else TierCache()
        # None: the SIBYL_API_BASE-resolved URL (production by default).
        self._check_url = check_url or resolve_check_write_url()
        self._check_fn = check_fn or _default_check_write_fn
        # ``self._cap`` has ONE job since the grace window (spec 13.2): the
        # threshold under which check() answers locally, and the cap of every
        # branch with no server answer. A cap the server grants is clamped by
        # _enforced_cap() instead. A custom cap_bytes (tests, embedders) is
        # honored as before: the window applies only to the default.
        self._windowed = cap_bytes is None
        self._cap = FREE_TIER_CAP_BYTES if cap_bytes is None else int(cap_bytes)
        self._entitlement_now_fn = entitlement_now_fn
        # The verified entitlement's signed ``cap`` (Gate.cap_bytes): a Free
        # cap read from the unsigned tier cache never exceeds it.
        self._entitlement_cap_fn = entitlement_cap_fn
        # HMAC signature + the claim it commits to. When both are present,
        # the server can verify and log mismatches as tamper-suspected
        # telemetry. Authoritative tier always comes from the DB regardless
        #: these fields are advisory, defense in depth only.
        self._credentials_claim = credentials_claim
        self._credentials_signature = credentials_signature
        # 0.9.0 (spec 3.1): the verified entitlement's tier is the local hint
        # (the file hint is used only when there is none), and the token
        # replaces the HMAC claim on the wire (D11). Both callables are cheap
        # (the gate caches) and never raise into the write path.
        self._entitlement_tier_fn = entitlement_tier_fn
        self._entitlement_token_fn = entitlement_token_fn
        self._on_auth_denied = on_auth_denied
        # A paid (uncapped) verdict THIS process just received from
        # /check-write (epoch expiry). Trusted by the SEC-13 extension below:
        # the threat it closes is a forged tier_cache.json on disk, not the
        # server's own answer. Covers the window between an upgrade and the
        # next entitlement refresh (which the verdict also requests).
        self._server_uncapped_until: float | None = None

    def _entitlement_tier(self) -> str | None:
        fn = self._entitlement_tier_fn
        if fn is None:
            return None
        try:
            tier = fn()
        except Exception:
            return None
        return tier if isinstance(tier, str) and tier else None

    @property
    def _hint(self) -> str:
        """The local tier hint: the entitlement's tier when verified, else the
        credentials file hint (bootstrap / legacy direct use)."""
        return self._entitlement_tier() or self._local_hint

    def _cache_uncapped_trusted(self) -> bool:
        """SEC-13 extension (0.9.0): an account-matched UNCAPPED tier cache is
        honored only while a verified entitlement also says paid. A forged or
        leftover ``tier_cache.json`` claiming ``cap_bytes: null`` for the real
        account_id no longer unlocks anything on its own. Legacy direct CapGate
        use (no entitlement wiring) keeps the pre-0.9.0 rule."""
        if self._entitlement_tier_fn is None:
            return True
        if is_paid(self._entitlement_tier()):
            return True
        until = self._server_uncapped_until
        return until is not None and time.time() < until

    # ------------------------------------------------------------------
    # Public entry point: called by every write path
    # ------------------------------------------------------------------
    def check(self, proposed_delta_bytes: int = 0) -> None:
        """Verify that the proposed write is permitted. Raises
        CapExceededError if not. A write that adds no stored bytes (an update
        to a shorter body: a negative delta) is always allowed, also over the
        cap, with no server call (cap cutover spec 5.1)."""
        if proposed_delta_bytes < 0:
            return
        # Fast path 1: locally hinted as paid AND we have a fresh cache
        # that agrees → allow without network.
        cached = self._cached()
        if cached and self._fresh(cached) and cached.account_id == self.account_id:
            if cached.cap_bytes is None:
                # Cached as paid (uncapped) within grace window: allow — but
                # ONLY for a real account. A free/pre-activation user has
                # account_id=None; a forged tier_cache.json with
                # account_id:null + cap_bytes:null matches that null state and
                # would otherwise spoof an uncapped account (SEC-13). A
                # legitimately uncapped tier always carries a real account_id.
                # 0.9.0: and only while the entitlement agrees (SEC-13 ext).
                if self.account_id is not None and self._cache_uncapped_trusted():
                    return
                # Forged/null-account uncapped claim: distrust the cache and
                # fall through to the credentials-hint + server path below.
            else:
                # Cached as free with a cap. Enforce locally.
                current = self._db_size_fn()
                if current + proposed_delta_bytes <= self._free_cap(cached.cap_bytes,
                                                                    cached.cap_basis):
                    if self._crosses_final_cap(cached, current, proposed_delta_bytes):
                        # Spec 13.2: the write that takes a content-basis
                        # store past the final cap reports its size, so the
                        # account app learns it now, not when the cache ages
                        # out. Once per crossing: the next write starts above.
                        return self._refresh_and_check(proposed_delta_bytes,
                                                       absolute_total=current)
                    return
                # Over the cached cap. Try to refresh (user may have upgraded).
                return self._refresh_and_check(proposed_delta_bytes, absolute_total=current)

        # No fresh cache. Use the credentials.json hint as a fast path
        # for the "obviously under cap" case to avoid a server call for
        # every brand-new user's first writes.
        current = self._db_size_fn()
        new_size = current + proposed_delta_bytes
        if is_paid(self._hint):
            # Credentials say paid; verify with server then cache the result.
            # If user genuinely paid: server confirms, we cache, done. If
            # credentials are tampered: server says free, we cache, enforce.
            # R10: the size just read is passed on, never read twice.
            return self._refresh_and_check(proposed_delta_bytes, absolute_total=current)
        if new_size <= self._cap:
            # Free + under cap. Trust the credentials hint, no server call.
            return
        # Free + at/past cap → must call server.
        return self._refresh_and_check(proposed_delta_bytes, absolute_total=current)

    def _crosses_final_cap(self, cached: TierCacheEntry, current: int, delta: int) -> bool:
        """True for the one free, content-basis write that takes stored content
        from at or under the final cap (``SOFT_CAPS[FREE]``) to above it while
        the cached cap (the grace window) still allows more."""
        if not self._windowed or cached.cap_basis != "content" or delta <= 0:
            return False
        if not self.account_id or not self.session_token:
            return False        # nothing to report it with (pre-activation)
        final = SOFT_CAPS[FREE]
        if not (current <= final < current + delta):
            return False
        cap = self._free_cap(cached.cap_bytes, cached.cap_basis)
        return cap is not None and cap > final

    def _now(self, base: float | None = None) -> float:
        """The clock the grace window and the tier cache's age are judged by:
        the local clock (or ``base``), floored by the entitlement gate's
        rollback-proof server clock (``EntitlementGate.server_now``: the
        persisted high-water mark of the local clock minus the bounded receipt
        skew). Moving the local clock back moves neither."""
        now = time.time() if base is None else float(base)
        fn = self._entitlement_now_fn
        if fn is not None:
            try:
                server = fn()
            except Exception:
                server = None
            if isinstance(server, (int, float)) and not isinstance(server, bool) and server > now:
                now = float(server)
        return now

    def _fresh(self, cached: TierCacheEntry) -> bool:
        """The entry's freshness on this gate's clock (``_now``)."""
        return self._now() < cached.expires_at

    def _recent(self, cached: TierCacheEntry) -> bool:
        """Within the 14-day offline allowance (``OFFLINE_CACHE_SECONDS``) and
        before any server expiry: the age at which the offline branch of
        ``_refresh_and_check`` and the in-transaction recheck still honor a
        cached Free cap."""
        now = self._now()
        return (now - cached.checked_at < OFFLINE_CACHE_SECONDS
                and (cached.server_expires_at is None or now < cached.server_expires_at))

    def _cached(self) -> TierCacheEntry | None:
        """The tier cache entry, or None when its ``checked_at`` lies further
        in the future than ``CACHE_FUTURE_SKEW_SECONDS``: no answer this
        client stored can be stamped there, and a far-future stamp would keep
        a forged entry fresh for good."""
        cached = self._cache.load()
        if cached is not None and cached.checked_at > self._now() + CACHE_FUTURE_SKEW_SECONDS:
            return None
        return cached

    def _entitlement_cap(self) -> int | None:
        fn = self._entitlement_cap_fn
        if fn is None:
            return None
        try:
            cap = fn()
        except Exception:
            return None
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
            return cap
        return None

    def _enforced_cap(self) -> int:
        """The ceiling on a Free cap the server granted: the window cap before
        ``tiers.FREE_CAP_EFFECTIVE_AT``, the final cap from then on. A custom
        constructor cap is its own ceiling."""
        if not self._windowed:
            return self._cap
        return _tiers.free_cap_at(self._now())

    def _free_cap(self, v: int | None, basis: str | None = None) -> int | None:
        """R9: a free cap from the server or the tier cache never exceeds this
        client's ceiling. The ONLY place the window cap is used: it clamps a
        cap the server granted, live or cached, and never raises a cap the
        server did not grant. None (uncapped) is kept.

        The ceiling is the window cap before the effective date
        (``_enforced_cap``) only when the answer's ``cap_basis`` is
        ``"content"``, the basis a content-metering client is answered on. Any
        other answer (an old client's ``"file"`` answer written to the shared
        cache, an entry from before the field, a hand-edited file) is held to
        ``tiers.SOFT_CAPS[FREE]``. Either way the verified entitlement's signed
        ``cap`` also bounds it when present, so an unsigned cache never
        outgrows what the server signed for this account."""
        if v is None:
            return None
        if not self._windowed:
            ceiling = self._cap
        elif basis == "content":
            ceiling = self._enforced_cap()
        else:
            ceiling = SOFT_CAPS[FREE]
        signed = self._entitlement_cap()
        if signed is not None:
            ceiling = min(ceiling, signed)
        return min(int(v), ceiling)

    def cap_change_due(self, now: float | None = None) -> int | None:
        """Stored bytes when the grace-window notice applies, else None (spec
        13.4): a Free account, before the effective date, holding more than the
        final cap, AND the server's word that this account is in the window (an
        account-matched cached Free cap above the final cap, on a content
        answer, no older than the 14-day offline allowance; a new account never
        has one). Never raises; no network."""
        try:
            if not self._windowed or self.account_id is None:
                return None
            if not _tiers.in_cap_window(self._now(now)):
                return None
            if is_paid(self._entitlement_tier()):
                return None
            cached = self._cached()
            # The 14-day rule, not the 7-day one: offline with a cache 7 to 14
            # days old, writes up to the window cap are still allowed
            # (_refresh_and_check's offline branch), so the notice still shows.
            if not (cached and self._recent(cached) and cached.account_id == self.account_id
                    and cached.cap_bytes is not None
                    and self._free_cap(cached.cap_bytes, cached.cap_basis) > self._cap):
                return None
            used = int(self._db_size_fn())
            return used if used > self._cap else None
        except Exception:
            return None

    def report_size(self) -> None:
        """One zero-delta /check-write (``sibyl status``): tells the server this
        account's size and refreshes the tier cache. Never raises."""
        try:
            if self.account_id and self.session_token:
                self._refresh_and_check(0)
        except Exception:
            pass

    def decides_locally(self, proposed_delta_bytes: int = 0) -> bool:
        """True only when EVERY write of this client, whatever its size, is
        decided without a network call: a fresh, account-matched, UNCAPPED
        tier cache that the verified entitlement agrees with (the same test
        ``check()``, ``check_total()`` and the in-transaction recheck apply
        first). Never raises. A short-lived caller (the Claude Code hooks,
        killed after a few seconds) writes only when this is True.

        A capped answer (a fresh free cache, or a free hint under the cap) is
        deliberately NOT local here: ``proposed_delta_bytes`` is the caller's
        estimate, and the real write can be larger (a debloat history move is
        up to 2 MB per file, several files per run), and any write that ends
        over a capped limit goes to the server. The hook only writes on Pro,
        where the uncapped cache is what a verified device holds; without it
        the hook plans only and the file is trimmed at a later start.
        ``proposed_delta_bytes`` is accepted for the call signature."""
        try:
            cached = self._cached()
            return bool(cached and self._fresh(cached) and cached.account_id == self.account_id
                        and cached.cap_bytes is None and self.account_id is not None
                        and self._cache_uncapped_trusted())
        except Exception:
            return False

    def check_total(self, total_size_bytes: int) -> None:
        """Gate on an ABSOLUTE resulting footprint (CAP-2).

        ``check()`` gates on ``db_size_fn() + proposed_delta`` *before* the
        write, so it can never see the true post-write size (WAL lag + estimate
        error). This entry point takes the actual resulting total — measured by
        the caller immediately before COMMIT, inside the same transaction (via
        SQLite ``page_count * page_size``, which already reflects the pending
        INSERT) — and decides allow/deny against the effective cap.

        It reuses the same trust ladder as ``check()``: a fresh account-matched
        paid cache short-circuits to allow; an over-cap total triggers the
        server refresh path (which hard-denies on auth failure and applies the
        CAP-4 fail-open rules). The only difference is the size is the real total
        rather than current + estimate, expressed as a zero-delta refresh so all
        the size comparisons in _refresh_and_check operate on it directly.
        """
        cached = self._cached()
        if cached and self._fresh(cached) and cached.account_id == self.account_id:
            if cached.cap_bytes is None:
                if self.account_id is not None and self._cache_uncapped_trusted():
                    return  # account-matched paid cache: uncapped
            elif total_size_bytes <= self._free_cap(cached.cap_bytes, cached.cap_basis):
                return
            else:
                return self._refresh_and_check_total(total_size_bytes)

        if is_paid(self._hint):
            return self._refresh_and_check_total(total_size_bytes)
        if total_size_bytes <= self._cap:
            return
        return self._refresh_and_check_total(total_size_bytes)

    def _effective_cap_local(self) -> int | None:
        """The cap to enforce WITHOUT any network call. None = uncapped.

        Used by the in-transaction recheck (check_total_local), which runs under
        the BEGIN IMMEDIATE write lock where a urlopen would starve concurrent
        writers (2026-06-25 audit blocker). The authoritative tier/cap decision
        was already made by the pre-write check() BEFORE the transaction (and it
        populated the cache); here we only read that result locally:
          - a real account's paid grant in the cache (cap_bytes is None) -> uncapped
          - a fresh cached free cap -> that cap
          - otherwise -> the free default cap
        The bare credentials paid-hint is NOT trusted here (check() already
        server-verified it); a null-account uncapped cache is distrusted (SEC-13).
        """
        cached = self._cached()
        if (cached and cached.account_id == self.account_id
                and self.account_id is not None):
            if cached.cap_bytes is None:
                if self._cache_uncapped_trusted():
                    return None          # account-matched paid grant -> uncapped
                return self._cap         # SEC-13 ext: the cache alone never unlocks
            # Builder check 4 (cap cutover 2026-12-14): the same 14-day rule as
            # the offline branch of _refresh_and_check, so a write that branch
            # allowed is not refused here. Still bounded by a server expiry.
            if self._recent(cached):
                return self._free_cap(cached.cap_bytes, cached.cap_basis)  # recent cached free cap
        return self._cap                 # free default

    def check_total_local(self, total_size_bytes: int) -> None:
        """Local-only absolute-footprint gate for the in-transaction recheck.

        MUST NOT make a network call — it runs inside the BEGIN IMMEDIATE write
        lock. Enforces the true post-stage footprint against the cap that the
        pre-write check() already established (via _effective_cap_local). Raises
        CapExceededError if over, so the surrounding transaction rolls back.
        """
        cap = self._effective_cap_local()
        if cap is None or total_size_bytes <= cap:
            return
        raise CapExceededError(
            over_cap_message(total_size_bytes, cap),
            current_size=total_size_bytes,
            cap=cap,
            proposed_delta=0,
        )

    def _refresh_and_check_total(self, total_size_bytes: int) -> None:
        """Server-authoritative recheck of an absolute footprint (CAP-2).

        WARNING: this may perform a network call — do NOT call it while holding
        a SQLite write lock. The in-transaction recheck uses check_total_local()
        instead. Retained for any out-of-transaction absolute-footprint check.

        Passes the absolute total to _refresh_and_check via the explicit
        ``absolute_total`` argument (delta 0). This keeps the auth-deny /
        fail-open / cache logic single-sourced rather than duplicated.

        Hardening #13 (0.4.19): the previous implementation swapped
        ``self._db_size_fn`` for a lambda and restored it in a ``finally``.
        That instance-state mutation was NOT thread-safe — two threads calling
        check_total concurrently could observe each other's swapped size fn (a
        crossed total), or leave a patched fn behind if the restore was ever
        skipped. Threading the size through as a local argument removes the
        shared mutable state entirely.
        """
        self._refresh_and_check(0, absolute_total=total_size_bytes)

    # ------------------------------------------------------------------
    # Network refresh
    # ------------------------------------------------------------------
    def _refresh_and_check(
        self, proposed_delta_bytes: int, *, absolute_total: int | None = None
    ) -> None:
        # Hardening #13: ``absolute_total`` lets the CAP-2 absolute-footprint
        # path (_refresh_and_check_total) supply the exact size to evaluate
        # WITHOUT swapping self._db_size_fn. When None, size comes from the
        # gate's configured db_size_fn (the pre-write delta path).
        if not self.account_id or not self.session_token:
            # Pre-activation user trying to write past the cap. They never
            # had a binding; we can't verify a tier they don't have.
            current = (
                absolute_total if absolute_total is not None else self._db_size_fn()
            )
            new_size = current + proposed_delta_bytes
            if new_size <= self._cap:
                return
            raise CapExceededError(
                f"You're at the {free_cap_label()} free-tier cap and your account isn't "
                "activated. Run `sibyl init` to activate, or stay under "
                f"the cap. {_FREES_ROOM}",
                current_size=current,
                cap=self._cap,
                proposed_delta=proposed_delta_bytes,
            )

        current = (
            absolute_total if absolute_total is not None else self._db_size_fn()
        )
        payload = {
            "account_id": self.account_id,
            "session_token": self.session_token,
            "current_size_bytes": current,
            "proposed_delta_bytes": proposed_delta_bytes,
        }
        if self._entitlement_token_fn is not None:
            # 0.9.0 (D11): the entitlement INSTEAD of the HMAC claim. With no
            # verified token (bootstrap) nothing extra is sent; the api accepts
            # an absent token until min_client_version is set.
            try:
                token = self._entitlement_token_fn()
            except Exception:
                token = None
            if isinstance(token, str) and token:
                payload["entitlement"] = token
        elif self._credentials_signature and self._credentials_claim:
            # Legacy direct CapGate use: signed-credentials claim for the
            # server's tamper telemetry; the decision itself is unaffected.
            payload["credentials_signature"] = self._credentials_signature
            payload["credentials_claim"] = self._credentials_claim

        try:
            resp = self._check_fn(self._check_url, payload)
        except TierAuthError as e:
            # 0.9.0: let the account gate re-check itself (a refresh is the
            # authority on revocation; 403 entitlement_invalid means the token
            # we hold was refused).
            if self._on_auth_denied is not None:
                try:
                    self._on_auth_denied(getattr(e, "server_code", None))
                except Exception:
                    pass
            server_code = getattr(e, "server_code", None)
            # CAP-5 / CORE-2: authoritative "not entitled" (401/403). NEVER fail
            # open: the token is bad/expired/forged/revoked, so the account is
            # treated as free and the free cap is enforced. A recent PAID cache
            # is not honored here — a 401 means the server is actively refusing,
            # which supersedes a stale grant. The over-cap state is surfaced to
            # the caller as a raised CapExceededError, not just a log line.
            new_size = current + proposed_delta_bytes
            if new_size <= self._cap:
                return
            if server_code == "client_too_old":
                denial = (f"You're past the {free_cap_label()} free-tier cap and this plugin is "
                          f"too old for the server: {CLIENT_TOO_OLD_MESSAGE}.")
            elif server_code == "entitlement_invalid":
                denial = (f"You're past the {free_cap_label()} free-tier cap and Sibyl Labs did not accept "
                          "this computer's sign-in file. Run sibyl init to sign in again.")
            else:
                denial = ("Your account could not be authorized and you're past the "
                          f"{free_cap_label()} free-tier cap. Re-run `sibyl init` to refresh "
                          "credentials, or stay under the cap.")
            err = CapExceededError(
                denial,
                current_size=current,
                cap=self._cap,
                proposed_delta=proposed_delta_bytes,
                upgrade_url=DEFAULT_UPGRADE_URL,
            )
            if server_code == "client_too_old":
                # Agent handoff row M2: the fix is an update, not a purchase.
                from .exceptions import ENTITLEMENT_NEXT
                err.next = ENTITLEMENT_NEXT["client_too_old"]
                err.human_action = None
            raise err from e
        except TierVerificationError as e:
            # Verification unreachable (timeout / connection error / 5xx — NOT an
            # auth refusal; those are TierAuthError, handled above). First, honor
            # a recent cache if we have one (within an extended 2x grace window),
            # respecting any server-supplied subscription expiry.
            #
            # T1-4 fix: respect server-supplied subscription expiry on the
            # offline path. The cache can no longer be honored past the
            # actual subscription end-of-validity even if the user
            # blackholes /api/plugin/check-write. Subscription expiry is
            # authoritative, not a refresh-able grace window.
            cached = self._cached()
            had_paid_grant = False
            if cached and cached.account_id == self.account_id:
                now = self._now()
                if cached.server_expires_at is not None and now >= cached.server_expires_at:
                    raise  # subscription already expired per server's own record
                # CAP-4: a paid grant in the cache (cap_bytes is None) is the
                # evidence that gates the bounded fail-open concession below.
                had_paid_grant = cached.cap_bytes is None
                age = now - cached.checked_at
                if age < OFFLINE_CACHE_SECONDS:
                    # Honor the cached result a bit longer for honest
                    # offline users.
                    if cached.cap_bytes is None:
                        return
                    new_size = current + proposed_delta_bytes
                    if new_size <= self._free_cap(cached.cap_bytes, cached.cap_basis):
                        return

            # CAP-4 + CORE-1: fail-open is for HONEST PAID users riding out an
            # extended outage — NOT for free / never-paid accounts. A user who
            # never had a verified paid grant (no cache, or a cache that says
            # free) must fail CLOSED at the free cap; the old code let ANY
            # account, including a blackholed free user with no cache, grow to
            # 4x the cap. The size read here is WAL-inclusive (db_size_fn now
            # sums the -wal/-shm sidecars per CAP-1), so this is the true
            # cumulative footprint, not a per-write delta.
            new_size = current + proposed_delta_bytes
            if not had_paid_grant:
                # Free / no-grant account, unreachable verification. Enforce the
                # free cap and surface the over-cap state to the caller.
                if new_size <= self._cap:
                    return
                raise CapExceededError(
                    f"You're past the {free_cap_label()} free-tier cap and Sibyl Labs can't be "
                    "reached to verify a paid tier. Reconnect to continue, or "
                    f"upgrade. {_FREES_ROOM}",
                    current_size=current,
                    cap=self._cap,
                    proposed_delta=proposed_delta_bytes,
                    upgrade_url=DEFAULT_UPGRADE_URL,
                ) from e

            # v0.4.14 FAIL-OPEN (paid-grant evidenced only): verification is
            # unreachable but the cache shows this account HELD a paid grant.
            # Allow continued writes to preserve durability during the outage;
            # the server reconciles tier/cap on the next reachable check.
            # Bounded by a safety ceiling so even a paid grant gone permanently
            # offline can't grow without limit.
            ceiling = self._cap * FAIL_OPEN_CEILING_MULT
            if new_size <= ceiling:
                logger.warning(
                    "Sibyl tier verification unreachable (%s); allowing write for "
                    "a previously-paid account to avoid data loss "
                    "(size=%.1fKB, reconciles when reachable).",
                    type(e).__name__, new_size / 1024,
                )
                return
            # Past the fail-open ceiling: hard-block to bound the concession.
            raise CapExceededError(
                "Memory is past the offline safety ceiling and Sibyl Labs can't "
                "be reached to verify your tier. Reconnect to continue, or upgrade.",
                current_size=current,
                cap=ceiling,
                proposed_delta=proposed_delta_bytes,
                upgrade_url=DEFAULT_UPGRADE_URL,
            ) from e

        # Got a response. Update the cache.
        ok = bool(resp.get("ok"))
        tier = resp.get("tier", FREE)
        cap_bytes = resp.get("cap_bytes") if "cap_bytes" in resp else (
            None if is_paid(tier) else self._cap
        )
        cap_basis = resp.get("cap_basis") if isinstance(resp.get("cap_basis"), str) else None
        if not is_paid(tier):
            # R9: the client constant binds a signed-in free account too.
            cap_bytes = self._cap if cap_bytes is None else self._free_cap(cap_bytes, cap_basis)
        # T1-4 anchor: capture server-supplied subscription expiry so the
        # cache cannot be honored past actual end-of-validity, even if the
        # user blackholes the network. Server returns ISO string; parse if
        # present.
        server_expires_at: float | None = None
        raw_exp = resp.get("expires_at")
        if raw_exp:
            try:
                from datetime import datetime, timezone
                server_expires_at = datetime.fromisoformat(
                    raw_exp.replace("Z", "+00:00")
                ).astimezone(timezone.utc).timestamp()
            except (ValueError, TypeError):
                server_expires_at = None
        if cap_bytes is None and is_paid(tier):
            self._server_uncapped_until = (
                min(time.time() + GRACE_PERIOD_SECONDS, server_expires_at)
                if server_expires_at is not None else time.time() + GRACE_PERIOD_SECONDS)
        else:
            self._server_uncapped_until = None
        ent_tier = self._entitlement_tier()
        if ent_tier is not None and ent_tier != tier and self._on_auth_denied is not None:
            # The server's tier differs from the entitlement's (an upgrade or a
            # downgrade since it was issued): refresh the entitlement now.
            try:
                self._on_auth_denied("tier_changed")
            except Exception:
                pass
        entry = TierCacheEntry(
            account_id=self.account_id,
            tier=tier,
            checked_at=self._now(),
            cap_bytes=cap_bytes,
            last_known_size=current,
            server_expires_at=server_expires_at,
            # Cache token = the credentials signature we hold (defense-in-depth
            # link between cache and credentials.json identity). Server can
            # cross-check on next /check-write call.
            cache_token=self._credentials_signature,
            cap_basis=cap_basis,
        )
        # Real #5: a cache-persist failure (disk full, permissions, a lost
        # rename race) must degrade to "skip caching", never fail the caller's
        # memory write. The authoritative server decision below has already been
        # obtained; losing the local cache only costs one extra server
        # round-trip on the next at-cap write.
        try:
            self._cache.store(entry)
        except OSError as e:
            logger.warning(
                "Tier cache could not be persisted (%s); continuing without a "
                "cached tier result.", type(e).__name__,
            )

        if ok and (is_paid(tier) or current + proposed_delta_bytes <= cap_bytes):
            return  # server permitted the write (a free write within this client's cap)
        # Server rejected: typically free tier over cap (spec 5.1 wording).
        raise CapExceededError(
            over_cap_message(current, cap_bytes or self._cap) if not is_paid(tier) else (
                f"Your {tier} tier doesn't permit this write. "
                f"Current memory size: {current / 1024:.1f} KB. "
                f"Cap: {(cap_bytes or self._cap) / 1024:.1f} KB."),
            current_size=current,
            cap=cap_bytes or self._cap,
            proposed_delta=proposed_delta_bytes,
            upgrade_url=resp.get("upgrade_url", DEFAULT_UPGRADE_URL),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def invalidate_cache(self) -> None:
        """Forget any cached tier result. Next write at the cap will refetch."""
        self._cache.clear()

    def current_cap(self) -> int | None:
        """Return the current effective cap. None = uncapped.

        CAP-6 (2026-06-25 pre-launch audit): the cached entry is only trusted
        when its account_id matches this gate's account_id, mirroring the guard
        in check(). Without it, a tier_cache.json belonging to (or forged for) a
        different account — including a null-account forged uncapped entry —
        could be read as this account's cap, reporting uncapped for a free user.
        """
        cached = self._cached()
        if (cached and self._fresh(cached)
                and cached.account_id == self.account_id):
            # SEC-13: never honor a null-account "uncapped" entry
            # (cap_bytes=None, account_id=None) for a free/unactivated user. A
            # genuine uncapped tier always carries a real account_id, so this
            # would let a forged tier_cache.json spoof "uncapped" in status.
            # Mirrors the guard in check() / check_total().
            if not (cached.cap_bytes is None and self.account_id is None):
                if cached.cap_bytes is not None or self._cache_uncapped_trusted():
                    return self._free_cap(cached.cap_bytes, cached.cap_basis)
        if is_paid(self._hint):
            return None
        return self._cap
