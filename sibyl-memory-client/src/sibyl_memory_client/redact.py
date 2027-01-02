"""Credential masking (R1/R4, 2026-12-08).

Memory is not a secret store: keys belong in a secret manager (for example the
Doppler CLI) and an agent should store only a key's NAME. If a credential is
stored anyway, it must never be read back out. ``mask`` is the one read-side
choke point: every value ``MemoryClient`` returns passes through it, so a
stored key comes back as ``[redacted:<kind>:<last4>]`` (exact pass) or
``[redacted:<kind>]`` (normalized pass) and the stored bytes are unchanged.

Two passes:

* the EXACT pass (``redact_text`` / ``redact_value``): provider key formats
  with a fixed prefix, PEM private-key blocks, JWTs, bearer tokens after an
  ``Authorization`` header, and 64/128-hex keys LABELED as a private or secret
  key. A bare ``0x`` plus 64 hex (a transaction hash) is never touched. This is
  the only pass that ever changes stored text, and only on the Hermes per-turn
  journal.
* the NORMALIZED pass (read side only): the same rules on a length-preserving
  lowercased, punctuation-to-space copy, so a lowercased key, a slug or the
  space-split index text is caught too. It may over-mask a few trailing words.

Every rule is bounded (no nested unbounded repeats) and runs only when its own
literal hint is present. Nothing here logs, stores or returns a secret.
Standard library only.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any

__all__ = ["redact_text", "redact_value", "mask_text", "mask", "mask_counts", "looks_secret",
           "may_mask"]

_B = r"(?<![A-Za-z0-9])"
# (kind, regex, group, case-sensitive hint literals; () = lowercase hints in _LOW_HINTS)
PATTERNS = [
    ("anthropic", re.compile(_B + r"sk-ant-[A-Za-z0-9_\-]{20,}"), 0, ("sk-ant-",)),
    ("openai", re.compile(_B + r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_\-]{20,}"), 0, ("sk-",)),
    ("openai", re.compile(_B + r"sk-[A-Za-z0-9]{32,}(?![A-Za-z0-9])"), 0, ("sk-",)),
    ("aws", re.compile(_B + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"), 0, ("AKIA", "ASIA")),
    ("github", re.compile(_B + r"gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9])"), 0,
     ("ghp_", "gho_", "ghu_", "ghs_", "ghr_")),
    ("github", re.compile(_B + r"github_pat_[A-Za-z0-9_]{22,}"), 0, ("github_pat_",)),
    ("gitlab", re.compile(_B + r"glpat-[A-Za-z0-9_\-]{20,}"), 0, ("glpat-",)),
    ("npm", re.compile(_B + r"npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"), 0, ("npm_",)),
    ("huggingface", re.compile(_B + r"hf_[A-Za-z0-9]{30,}(?![A-Za-z0-9])"), 0, ("hf_",)),
    ("slack", re.compile(_B + r"xox[abposr]-\d{6,}-[A-Za-z0-9\-]{6,}"), 0, ("xox",)),
    ("stripe", re.compile(_B + r"(?:sk|rk)_live_[A-Za-z0-9]{16,}"), 0, ("_live_",)),
    ("stripe", re.compile(_B + r"whsec_[A-Za-z0-9]{24,}"), 0, ("whsec_",)),
    ("google", re.compile(_B + r"AIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9_\-])"), 0, ("AIza",)),
    ("jwt", re.compile(r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{10,2048}\.eyJ[A-Za-z0-9_\-]{10,8192}"
                       r"\.[A-Za-z0-9_\-]{10,1024}"), 0, ("eyJ",)),
    ("bearer", re.compile(r"(?i)\bauthorization[\s\"'`]{0,8}[:=][\s\"'`]{0,8}bearer\s{1,8}"
                          r"([A-Za-z0-9._~+/=\-]{20,})"), 1, ()),
    ("evm-key", re.compile(r"(?i)(?:private|secret|priv)[ _\-]?key\w{0,24}\W{0,24}(?:is\W{1,8})?"
                           r"((?:0x)?[0-9a-f]{64}(?:[0-9a-f]{64})?)(?![0-9a-f])"), 1, ()),
]
_LOW_HINTS = {"bearer": ("bearer",), "evm-key": ("priv", "secret")}

# Every hint of the exact rules, checked first in one loop: most strings hold none.
_EXACT_HINTS = tuple(dict.fromkeys([h for _k, _rx, _g, hs in PATTERNS for h in hs] + ["PRIVATE KEY"]))
_EXACT_LOW = tuple(dict.fromkeys(h for hs in _LOW_HINTS.values() for h in hs))


def _hinted(text: str, hints: tuple) -> bool:
    for h in hints:
        if h in text:
            return True
    return False

_PEM_BEGIN = re.compile(r"-----BEGIN ([A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?)-----")
# an unterminated block: its armor header lines (encrypted PEM, PGP), then key body lines
_PEM_BODY = re.compile(r"(?:(?:\\[nr]|\s){0,8}(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset): ?[^\r\n\\]{0,200}){0,6}"
                       r"(?:(?:\\[nr]|\s){0,8}[A-Za-z0-9+/=]{16,})*")
_PEM_MAX = 65536

def _replacement(kind: str, secret: str) -> str:
    if kind == "private-key":
        return "[redacted:private-key]"
    return f"[redacted:{kind}:{secret[-4:]}]"

def _mask_pem(text, counts):
    if "PRIVATE KEY" not in text:
        return text
    out = []; pos = 0
    for m in _PEM_BEGIN.finditer(text):
        if m.start() < pos:
            continue
        end_marker = "-----END " + m.group(1) + "-----"
        nxt = text.find("-----BEGIN ", m.end(), m.end() + _PEM_MAX)
        stop = nxt if nxt >= 0 else m.end() + _PEM_MAX
        e = text.find(end_marker, m.end(), stop)
        if e >= 0:
            end = e + len(end_marker)
        else:
            end = _PEM_BODY.match(text, m.end()).end()
        out.append(text[pos:m.start()]); out.append("[redacted:private-key]")
        counts["private-key"] = counts.get("private-key", 0) + 1
        pos = end
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)

def _apply(text, table, counts, low=None, low_hints=None):
    out = text
    for kind, rx, grp, hints in table:
        if hints:
            if not any(h in out for h in hints):
                continue
        else:
            if low is None:
                low = out.lower()
            if not any(h in low for h in low_hints[kind]):
                continue
        def _sub(m, kind=kind, grp=grp):
            counts[kind] = counts.get(kind, 0) + 1
            secret = m.group(grp)
            if grp == 0:
                return _replacement(kind, secret)
            s, e = m.span(grp); b = m.start(0); w = m.group(0)
            return w[:s-b] + _replacement(kind, secret) + w[e-b:]
        out = rx.sub(_sub, out)
    return out

def redact_text(text):
    """Exact-form pass. The ONLY redaction used on a write (Hermes journal)."""
    if not isinstance(text, str) or len(text) < 16:
        return text, {}
    if not _hinted(text, _EXACT_HINTS) and not _hinted(text.lower(), _EXACT_LOW):
        return text, {}
    counts = {}
    out = _mask_pem(text, counts)
    out = _apply(out, PATTERNS, counts, low_hints=_LOW_HINTS)
    return (out, counts) if counts else (text, {})

# ---- canonical (normalized) pass: read side only ----
_CANON = {i: (chr(i).lower() if chr(i).isalnum() else " ") for i in range(1, 128)}   # NUL stays NUL
_W = r"(?: [a-z0-9]+)"
CANON_PATTERNS = [
    ("private-key", re.compile(r"\bbegin(?: [a-z0-9]+){0,4} private key(?: block)?"
                               r"(?:(?: +(?!begin\b)[a-z0-9]+){0,400}? +end(?: [a-z0-9]+){0,4} private key(?: block)?"
                               # unterminated (a truncated slug or copy): a key body
                               # token within a few header words, then up to 48 more
                               # tokens (base64 splits into short pieces here; the
                               # normalized pass may over-mask, it never writes)
                               r"|(?: +[a-z0-9]{1,23}){0,12} +[a-z0-9]{24,}(?: +[a-z0-9]+){0,48})"),
     ("private key",)),
    ("anthropic", re.compile(r"\bsk ant [a-z0-9]+" + _W + r"{0,8}"), ("sk ant ",)),
    ("openai", re.compile(r"\bsk (?:proj|svcacct|admin) [a-z0-9]+" + _W + r"{0,8}"), ("sk proj ", "sk svcacct ", "sk admin ")),
    ("openai", re.compile(r"\bsk [a-z0-9]{32,}\b"), ("sk ",)),
    ("aws", re.compile(r"\b(?:akia|asia)[a-z0-9]{16}\b"), ("akia", "asia")),
    ("github", re.compile(r"\bgh[pousr] [a-z0-9]{30,}\b"), ("ghp ", "gho ", "ghu ", "ghs ", "ghr ")),
    ("github", re.compile(r"\bgithub pat [a-z0-9]+" + _W + r"{0,4}"), ("github pat ",)),
    ("gitlab", re.compile(r"\bglpat [a-z0-9]+" + _W + r"{0,4}"), ("glpat ",)),
    ("npm", re.compile(r"\bnpm [a-z0-9]{30,}\b"), ("npm ",)),
    ("huggingface", re.compile(r"\bhf [a-z0-9]{30,}\b"), ("hf ",)),
    ("slack", re.compile(r"\bxox[abposr] \d{6,}" + _W + r"{1,4}"), ("xox",)),
    ("stripe", re.compile(r"\b(?:sk|rk) live [a-z0-9]{16,}\b"), (" live ",)),
    ("stripe", re.compile(r"\bwhsec [a-z0-9]{24,}\b"), ("whsec ",)),
    ("google", re.compile(r"\baiza[a-z0-9 ]{24,35}"), ("aiza",)),
    ("jwt", re.compile(r"\beyj[a-z0-9]{8,}" + _W + r"{0,40}? eyj[a-z0-9]{8,}" + _W + r"{0,60}"), ("eyj",)),
    ("bearer", re.compile(r"\bauthorization {1,8}bearer {1,8}[a-z0-9]+" + _W + r"{0,12}"), ("bearer ",)),
    ("evm-key", re.compile(r"\b(?:private|secret|priv) ?key[a-z0-9]{0,24}(?: [a-z0-9]+){0,3}? +(?:0x)?[a-f0-9]{16,}\b"), ("key",)),
]

_CANON_HINTS = tuple(dict.fromkeys(h for _k, _rx, hs in CANON_PATTERNS for h in hs))
_PLACEHOLDER = re.compile(r"\[redacted:[A-Za-z0-9:_\-]{1,40}\]")

def _canon_pass(text, counts):
    src = text
    if "[redacted:" in text:
        # an existing placeholder is never re-read as part of a credential
        src = _PLACEHOLDER.sub(lambda m: "\x00" * (m.end() - m.start()), text)
    canon = src.translate(_CANON)
    if not _hinted(canon, _CANON_HINTS):
        return text
    spans = []
    for kind, rx, hints in CANON_PATTERNS:
        if not any(h in canon for h in hints):
            continue
        for m in rx.finditer(canon):
            spans.append((m.start(), m.end(), kind))
    if not spans:
        return text
    spans.sort()
    out = []; pos = 0
    for s, e, kind in spans:
        if s < pos:
            # Overlapping matches merge: the placeholder already written for
            # the earlier span now also covers the rest of this one. Dropping
            # it left its tail in clear (an Authorization header followed by a
            # PEM block: the bearer span ends inside the PEM span).
            pos = max(pos, e)
            continue
        out.append(text[pos:s]); out.append(f"[redacted:{kind}]")
        counts[kind] = counts.get(kind, 0) + 1
        pos = e
    out.append(text[pos:])
    return "".join(out)

_MASK_PASSES = 4


def _mask_once(text, counts):
    out, c = redact_text(text)
    for k, v in c.items():
        counts[k] = counts.get(k, 0) + v
    return _canon_pass(out, counts)


def mask_text(text):
    """THE output masker for one string: exact pass, then the canonical pass,
    repeated until a pass masks nothing more (at most ``_MASK_PASSES``).

    A placeholder ends in ``]``, so the text right after one starts at a word
    boundary on the next pass: a key glued to the end of another key (an
    ``AIza...`` key directly followed by a ``ghp_`` token) is caught there.
    Repeating inside this one call keeps the output masked once per string
    (callers never mask twice) and makes ``mask_text`` idempotent."""
    if not isinstance(text, str) or len(text) < 16:
        return text, {}
    counts: dict[str, int] = {}
    out = text
    for _ in range(_MASK_PASSES):
        before = sum(counts.values())
        out = _mask_once(out, counts)
        if sum(counts.values()) == before or len(out) < 16:
            break
    return (out, counts) if counts else (text, {})

_LABEL = re.compile(r"(?i)(?:private|secret|priv)[ _\-]?key|authorization")
def _rebuild_seq(obj: Any, items: list) -> Any:
    """A list or tuple of ``obj``'s own type holding ``items``, keeping its
    instance state (``SearchResults.verdict`` lives in ``__slots__``)."""
    if type(obj) is list:
        return items
    if type(obj) is tuple:
        return tuple(items)
    new = type(obj)(*items) if hasattr(obj, "_fields") else type(obj)(items)
    if hasattr(obj, "__dict__"):
        new.__dict__.update(obj.__dict__)
    for cls in type(obj).__mro__:
        for slot in getattr(cls, "__slots__", ()):
            if hasattr(obj, slot):
                setattr(new, slot, getattr(obj, slot))
    return new


def _walk(obj, counts, fn, label=None):
    """Apply ``fn`` to every string (dict keys included). ``label`` is the
    nearest enclosing dict key naming a private key or an authorization header:
    a leaf not masked on its own is probed as ``"<label>: <leaf>"``."""
    if isinstance(obj, str):
        new, c = fn(obj)
        if not c and label is not None and len(obj) <= 4096:
            head = label + ": "
            probe, c2 = fn(head + obj)
            if c2 and probe.startswith(head):
                new, c = probe[len(head):], c2
        for k, v in c.items():
            counts[k] = counts.get(k, 0) + v
        return new
    if isinstance(obj, dict):
        out = {}; changed = False
        for k, v in obj.items():
            nk = _walk(k, counts, fn) if isinstance(k, str) else k
            sub = k if isinstance(k, str) and _LABEL.search(k) else label
            nv = _walk(v, counts, fn, sub)
            changed = changed or nk is not k or nv is not v
            out[nk] = nv
        return out if changed else obj
    if isinstance(obj, (list, tuple)):
        items = [_walk(v, counts, fn, label) for v in obj]
        if all(a is b for a, b in zip(items, obj)):
            return obj
        return _rebuild_seq(obj, items)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        ch = {}
        for f in dataclasses.fields(obj):
            v = getattr(obj, f.name); nv = _walk(v, counts, fn, label)
            if nv is not v: ch[f.name] = nv
        return dataclasses.replace(obj, **ch) if ch else obj
    return obj

def redact_value(obj: Any) -> tuple[Any, dict[str, int]]:
    """Exact pass over a structure. The Hermes per-turn journal write path."""
    counts: dict[str, int] = {}
    return _walk(obj, counts, redact_text), counts


def mask(obj: Any) -> Any:
    """THE read-side choke point: ``obj`` with every credential masked."""
    return _walk(obj, {}, mask_text)


def mask_counts(obj: Any) -> tuple[Any, dict[str, int]]:
    """``mask`` plus what was masked (kinds and counts, never values)."""
    counts: dict[str, int] = {}
    return _walk(obj, counts, mask_text), counts


def _strings(obj: Any, out: list) -> bool:
    """Collect every string ``_walk`` would pass to its masker. False when the
    answer needs the full walk: a dict key that arms the label probe, or a type
    this does not know."""
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                if _LABEL.search(k):
                    return False
                out.append(k)
            if not _strings(v, out):
                return False
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            if not _strings(v, out):
                return False
    elif not (obj is None or isinstance(obj, (int, float))):
        return False
    return True


def _rule(table: list, kind: str, start: str) -> str:
    """The one rule of ``table`` with this kind whose pattern starts so."""
    (p,) = [r[1].pattern for r in table if r[0] == kind and r[1].pattern.startswith(start)]
    return p


# ``may_mask`` runs each rule's own regex, except these: a slow or
# Unicode-dependent rule is replaced by a form it cannot match without. Keyed by
# the rule's pattern, so a new or edited rule falls back to its own regex. In
# each, a literal comes first (``re`` jumps between literals; a leading ``\b`` or
# group makes it try every position) and the text before it is checked behind.
_KEY_BEHIND = "key(?:" + "|".join(
    f"(?<={w}{sep}key)" for w in ("private", "secret", "priv") for sep in ("", "[ _-]")) + ")"
_NEED_EXACT = {   # read on text.lower()
    _rule(PATTERNS, "bearer", "(?i)"): re.compile("authorization"),
    _rule(PATTERNS, "evm-key", "(?i)"): re.compile(_KEY_BEHIND),
}
_NEED_CANON = {
    _rule(CANON_PATTERNS, "private-key", r"\bbegin"): re.compile(r"begin(?: [a-z0-9]+){0,4} private key"),
    _rule(CANON_PATTERNS, "openai", r"\bsk [a-z0-9]"): re.compile(r"sk (?<![a-z0-9]sk )[a-z0-9]{32}"),
    _rule(CANON_PATTERNS, "slack", r"\bxox"): re.compile(r"xox[abposr] "),
    _rule(CANON_PATTERNS, "stripe", r"\b(?:sk|rk) live"): re.compile(r" live (?<=[sr]k live )[a-z0-9]{16}"),
    _rule(CANON_PATTERNS, "bearer", r"\bauthorization"): re.compile("authorization {1,8}bearer "),
    _rule(CANON_PATTERNS, "evm-key", r"\b(?:private"): re.compile(_KEY_BEHIND + r"[a-z0-9]{0,24}(?: [a-z0-9]+){0,3}? +(?:0x)?[a-f0-9]{16}"),
}
# (?i) also matches these for i and s, and str.lower() does not fold them back
_ODD_CASE = ("\u0130", "\u0131", "\u017f")
# _CANON on UTF-8 bytes (one C loop): non-ASCII becomes \x01, outside every class
_CANON_BYTES = bytes([0] + [ord(_CANON[i]) for i in range(1, 128)] + [1] * 128)


def may_mask(obj: Any) -> bool:
    """False only when ``mask_counts(obj)`` masks nothing. Not a heuristic: it
    asks the masker's own rules, once over all strings of ``obj`` joined by
    newlines instead of once per string (about 20 per stored row).

    Why it cannot miss: a rule that matches inside one string matches at the
    same place in the joined text, because every rule only asks its neighbours
    not to be letters, digits, ``_`` or ``-``, which a newline is not (a
    canonical newline is a space). Joining, and the forms above, can only add
    matches, and those just cost the caller the full mask.
    ``test_search_speed_2026_12_29`` fuzzes this against ``mask_counts``."""
    parts: list[str] = []
    if not _strings(obj, parts):
        return True
    text = "\n".join(parts)
    if "PRIVATE KEY" in text and _PEM_BEGIN.search(text):
        return True
    low = None
    for kind, rx, _grp, hints in PATTERNS:
        if hints:
            if _hinted(text, hints) and rx.search(text):
                return True
            continue
        if low is None:
            low = text.lower()
            odd = _hinted(text, _ODD_CASE)
        if _hinted(low, _LOW_HINTS[kind]):
            need = None if odd else _NEED_EXACT.get(rx.pattern)
            if (rx.search(text) if need is None
                    else need.search(low) and rx.search(text)):
                return True
    canon = text.encode("utf-8", "surrogatepass").translate(_CANON_BYTES).decode("ascii")
    for _kind, rx, hints in CANON_PATTERNS:
        if _hinted(canon, hints) and _NEED_CANON.get(rx.pattern, rx).search(canon):
            return True
    return False


def looks_secret(text: Any) -> bool:
    return bool(mask_text(text)[1]) if isinstance(text, str) else False


# ---- stored-text prefilter (search recall gate, 2026-12-14) ----
# One lowercase word that every rule above needs before it can fire: an exact
# rule's hint holds it, a canonical rule's hint is an alphanumeric run of it,
# and a label probe needs a dict key holding it. ``mask_counts(x)`` can be
# non-empty only when the lowercased stored JSON of ``x`` (``storage.dumps``,
# which never escapes an ASCII letter) contains one of them. The canonical
# EVM hint is the bare word "key", but its rule needs private/secret/priv at
# a word boundary, so "priv" and "secret" stand in for it.
# test_recall_gate_2026_12_14 fuzzes this claim against ``mask_counts``.
RAW_HINT_WORDS = (
    "sk", "hf", "npm", "xox", "eyj", "akia", "asia", "aiza",
    "ghp", "gho", "ghu", "ghs", "ghr", "github", "glpat", "live", "whsec",
    "bearer", "priv", "secret", "authorization",
)


def may_hold_secret(stored_lower: str) -> bool:
    """False only when no rule can mask anything in this stored text (the
    lowercased JSON of a row). A ``\\u`` escape is treated as a possible hint."""
    if "\\u" in stored_lower:
        return True
    for w in RAW_HINT_WORDS:
        if w in stored_lower:
            return True
    return False
