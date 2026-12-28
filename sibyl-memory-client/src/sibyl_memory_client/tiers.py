"""The one place the client spells a tier name (tier convention, 2026-10-05).

The canonical product tiers are three: ``free``, ``pro`` and ``elite``.
Older servers, older credentials and historical subscription rows may still
carry a legacy label (``sync``, ``team``, ``lifetime``, ``stake``,
``enterprise``). Those are accepted on INPUT only, as aliases: every reader
normalises through :func:`normalize` and nothing in the client writes a legacy
label again.

An unrecognised label (a typo, a future plan name, an empty value) is treated
as Free, with the reason code :data:`UNKNOWN_REASON`, so a server/client skew
fails closed on both sides. The server still holds the authoritative cap, so a
write is never lost: at the cap the client asks the server, which answers.

Stdlib only and import-free on purpose: ``exceptions``, ``lint`` and
``_capcheck`` import it at module level, and the cli hooks mirror
:data:`PAID_TIERS` as a literal (a test asserts the two are equal).
"""

from __future__ import annotations

FREE, PRO, ELITE = "free", "pro", "elite"
CANONICAL = (FREE, PRO, ELITE)
PAID = frozenset({PRO, ELITE})

# Tokens and credentials from older servers. Input only, never written.
LEGACY_ALIASES = {
    "sync": PRO,
    "team": PRO,
    "lifetime": PRO,
    "stake": PRO,
    "enterprise": ELITE,
}

# The ONE paid set: canonical paid tiers plus every legacy alias (all of which
# map to a paid tier). Kept as a set of raw labels so a membership test on an
# already-lowercased label still works for callers that cannot normalise.
PAID_TIERS = frozenset(PAID) | frozenset(LEGACY_ALIASES)

UNKNOWN_REASON = "tier_unknown"

_DISPLAY = {FREE: "Free", PRO: "Pro", ELITE: "Elite"}

# Local soft caps per canonical tier. None means uncapped.
SOFT_CAPS: dict[str, int | None] = {
    FREE: 1_572_864,  # bytes of stored content (1.5 binary megabytes); operator decision 2026-12-13
    PRO: None,
    ELITE: None,
}

# The free-cap grace window (operator rulings D3, R1, R5; cap cutover spec 13).
# Until FREE_CAP_EFFECTIVE_AT a Free cap the SERVER grants is clamped to
# FREE_CAP_WINDOW_BYTES instead of SOFT_CAPS[FREE]; the server alone decides who
# gets the window (accounts that existed before the notice). Every branch with no
# server answer stays at SOFT_CAPS[FREE]. Read only through free_cap_at() (tests
# monkeypatch these module attributes; nothing reads the wall clock here).
FREE_CAP_WINDOW_BYTES = 5_242_880  # the cap until FREE_CAP_EFFECTIVE_AT (5,242,880 bytes)
# TODO-AT-PUBLISH: SENTINEL, not a date. Set to D, the Terms effective date,
# 00:00:00 UTC (publish day S + 31 days, spec section 10 step 0), BEFORE the
# wheel is built, and resolve every "[EFFECTIVE DATE]" in the READMEs and
# CHANGELOGs to D in words. The same instant is FREE_CAP_EFFECTIVE_AT in the
# api's tiers.js and the account app's plan.ts. This is the only place the
# client carries it. scripts/release_gate_cap_dates.py --publish-day S checks
# all of it and fails while this sentinel is here.
FREE_CAP_EFFECTIVE_AT_SENTINEL = 4_102_444_800  # 2100-01-01T00:00:00Z: unmistakably unset
FREE_CAP_EFFECTIVE_AT = 1_799_971_200  # 2027-01-15T00:00:00Z (D = publish day 2026-12-15 + 31)


def free_cap_at(now: float) -> int:
    """The ceiling on a server-granted Free cap at ``now`` (epoch seconds):
    the window cap before FREE_CAP_EFFECTIVE_AT, the final cap from then on."""
    final = SOFT_CAPS[FREE]
    return final if now >= FREE_CAP_EFFECTIVE_AT else max(final, FREE_CAP_WINDOW_BYTES)


def in_cap_window(now: float) -> bool:
    """True before FREE_CAP_EFFECTIVE_AT."""
    return now < FREE_CAP_EFFECTIVE_AT


def cap_label(n: int) -> str:
    """A cap in megabytes as people read it (one decimal at most, no trailing zero)."""
    return f"{n / (1024 * 1024):g} MB"


def free_cap_effective_date() -> str:
    """FREE_CAP_EFFECTIVE_AT as a full date ("January 15, 2027" style), UTC."""
    import time
    t = time.gmtime(FREE_CAP_EFFECTIVE_AT)
    months = ("January", "February", "March", "April", "May", "June", "July", "August",
              "September", "October", "November", "December")
    return f"{months[t.tm_mon - 1]} {t.tm_mday}, {t.tm_year}"


def normalize(value) -> str | None:
    """Canonical tier for ``value``, or None when it is not recognised.

    Strings only: stripped and lowercased; a canonical name maps to itself, a
    legacy alias to its canonical tier. Anything else (None, a number, an
    empty string, a typo) is None. Never raises."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    if v in CANONICAL:
        return v
    return LEGACY_ALIASES.get(v)


def known(value) -> bool:
    return normalize(value) is not None


def is_paid(value) -> bool:
    """True for pro, elite and every legacy paid alias. Free and unknown: False."""
    return normalize(value) in PAID


def display(value) -> str:
    """Display word: "Free" | "Pro" | "Elite". Unknown displays as "Free"."""
    return _DISPLAY[normalize(value) or FREE]


def free_cap_label() -> str:
    """The free cap as people read it (megabytes, one decimal). Every message uses this, so
    the number lives in one place (SOFT_CAPS)."""
    return cap_label(SOFT_CAPS[FREE])


def soft_cap(value) -> int | None:
    """Local soft cap for ``value``. Unknown gets the free cap."""
    return SOFT_CAPS[normalize(value) or FREE]


__all__ = [
    "CANONICAL", "ELITE", "FREE", "FREE_CAP_EFFECTIVE_AT", "FREE_CAP_WINDOW_BYTES",
    "LEGACY_ALIASES", "PAID", "PAID_TIERS", "PRO", "SOFT_CAPS", "UNKNOWN_REASON", "cap_label",
    "display", "free_cap_at", "free_cap_effective_date", "free_cap_label", "in_cap_window",
    "is_paid", "known", "normalize", "soft_cap",
]
