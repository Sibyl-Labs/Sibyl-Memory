#!/usr/bin/env python3
"""Release gate for the Free cap change dates (cap cutover spec, section 10 step 0).

Run on publish day S, after the dates are filled in and before any wheel is built:

    python scripts/release_gate_cap_dates.py --publish-day 2026-12-16 \\
        --api-dir ../api-sibyllabs --account-dir ../account-sibyllabs

N (the notice instant) is 00:00:00 UTC on S + 1 day; D (the effective date) is
00:00:00 UTC on S + 31 days. The gate asserts, and exits 1 on any mismatch:

* the plugin's ``tiers.FREE_CAP_EFFECTIVE_AT`` (sibyl-memory-client) is D, and is
  not the sentinel the unreleased source carries;
* the api's ``api/_lib/tiers.js`` defines FREE_CAP_NOTICE_AT = N and
  FREE_CAP_EFFECTIVE_AT = D, once each;
* the account app's ``src/lib/plan.ts`` defines the same two, once each;
* no sentinel instant (2100-01-01) remains in any of the three;
* every README and CHANGELOG sentence that names the date (``DOC_ANCHORS``) is
  present, carries no unresolved ``[EFFECTIVE DATE]`` token, and names D in
  words ("January 15, 2027"), and no ``[EFFECTIVE DATE]`` token is left anywhere
  in a README or CHANGELOG.

Standard library only. Reads files; never writes.
"""
from __future__ import annotations

import argparse
import ast
import calendar
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TIERS_PY = Path("sibyl-memory-client/src/sibyl_memory_client/tiers.py")
API_TIERS = Path("api/_lib/tiers.js")
ACCOUNT_PLAN = Path("src/lib/plan.ts")
SENTINEL = 4_102_444_800           # 2100-01-01T00:00:00Z, tiers.FREE_CAP_EFFECTIVE_AT_SENTINEL
SENTINEL_ISO = "2100-01-01"
TOKEN = "[EFFECTIVE DATE]"
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December")

_DATE = r"(?P<date>\[EFFECTIVE DATE\]|(?:" + "|".join(MONTHS) + r") \d{1,2}, \d{4})"

# (file, sentence with {DATE}, how many times it must appear). Matched on the file
# text with all whitespace runs folded to one space, so a wrapped line still matches.
DOC_ANCHORS: tuple[tuple[str, str, int], ...] = (
    ("README.md", "Until {DATE}, Free accounts that existed before this release", 1),
    ("sibyl-memory-client/README.md", "Until {DATE}, Free accounts that existed before this release", 1),
    ("sibyl-memory-cli/README.md", "Until {DATE}, Free accounts that existed before this release", 1),
    ("sibyl-memory-mcp/README.md", "Until {DATE}, Free accounts that existed before this release", 1),
    ("sibyl-memory-hermes/README.md", "Until {DATE}, Free accounts that existed before this release", 1),
    ("sibyl-memory-client/CHANGELOG.md", "Until {DATE} the client holds a Free account", 1),
    ("sibyl-memory-client/CHANGELOG.md", "`tiers.FREE_CAP_EFFECTIVE_AT` ({DATE}) is baked into this release", 1),
    ("sibyl-memory-cli/CHANGELOG.md", "until {DATE} for a Free account that existed before this release", 1),
    ("sibyl-memory-mcp/CHANGELOG.md", "(until {DATE}, for a Free account that existed before this release", 1),
    ("sibyl-memory-hermes/CHANGELOG.md", "(until {DATE}, for a Free account that existed before this release", 1),
    ("sibyl-memory-langgraph/CHANGELOG.md", "(until {DATE}, 5 MB for an account that existed before this release)", 1),
)
DOC_GLOBS = ("README.md", "sibyl-memory-*/README.md", "sibyl-memory-*/CHANGELOG.md",
             "sibyl-memory-*/*/README.md")

_JS_LINE = re.compile(
    r"^\s*(?:export\s+)?const\s+(FREE_CAP_NOTICE_AT|FREE_CAP_EFFECTIVE_AT)\s*=\s*"
    r"Date\.parse\(\s*['\"](\d{4}-\d{2}-\d{2})T00:00:00Z['\"]\s*\)\s*;", re.M)
_JS_ANY = re.compile(r"\bconst\s+(FREE_CAP_NOTICE_AT|FREE_CAP_EFFECTIVE_AT)\b")


def instants(publish_day: str) -> tuple[int, int]:
    """(N, D) in epoch seconds for publish day S (YYYY-MM-DD)."""
    s = date.fromisoformat(publish_day)
    n, d = s + timedelta(days=1), s + timedelta(days=31)
    return (calendar.timegm((n.year, n.month, n.day, 0, 0, 0)),
            calendar.timegm((d.year, d.month, d.day, 0, 0, 0)))


def in_words(epoch: int) -> str:
    t = time.gmtime(epoch)
    return f"{MONTHS[t.tm_mon - 1]} {t.tm_mday}, {t.tm_year}"


def _iso_epoch(iso_day: str) -> int:
    y, m, d = (int(x) for x in iso_day.split("-"))
    return calendar.timegm((y, m, d, 0, 0, 0))


def plugin_effective_at(root: Path = ROOT) -> list[int]:
    """Every literal assigned to FREE_CAP_EFFECTIVE_AT in the client's tiers.py."""
    tree = ast.parse((root / TIERS_PY).read_text(encoding="utf-8"))
    out = []
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "FREE_CAP_EFFECTIVE_AT"):
            out.append(ast.literal_eval(node.value))
    return out


def js_instants(path: Path) -> dict[str, list[int]]:
    """{name: [epoch, ...]} for the gate-format definitions in a .js/.ts file,
    plus a ``_malformed`` entry for definitions the format does not parse."""
    raw = path.read_text(encoding="utf-8")
    # Code lines only: the files document the format in comments.
    text = "\n".join(ln for ln in raw.splitlines()
                     if not ln.lstrip().startswith(("//", "*", "/*")))
    out: dict[str, list[int]] = {"FREE_CAP_NOTICE_AT": [], "FREE_CAP_EFFECTIVE_AT": []}
    for m in _JS_LINE.finditer(text):
        out[m.group(1)].append(_iso_epoch(m.group(2)))
    parsed = sum(len(v) for v in out.values())
    out["_malformed"] = [0] * (len(_JS_ANY.findall(text)) - parsed)
    out["_sentinel"] = [1] if SENTINEL_ISO in text else []
    return out


def doc_dates(root: Path = ROOT) -> list[tuple[str, str, list[str]]]:
    """[(file, anchor, [date or token found at each match])] for DOC_ANCHORS."""
    out = []
    for rel, anchor, _count in DOC_ANCHORS:
        p = root / rel
        text = " ".join(p.read_text(encoding="utf-8").split()) if p.exists() else ""
        rx = re.compile(re.escape(anchor).replace(re.escape("{DATE}"), _DATE))
        out.append((rel, anchor, [m.group("date") for m in rx.finditer(text)]))
    return out


def leftover_tokens(root: Path = ROOT) -> list[str]:
    hits = []
    seen = set()
    for g in DOC_GLOBS:
        for p in sorted(root.glob(g)):
            if p in seen:
                continue
            seen.add(p)
            if TOKEN in " ".join(p.read_text(encoding="utf-8").split()):
                hits.append(str(p.relative_to(root)))
    return hits


def check(publish_day: str, api_dir: Path, account_dir: Path, root: Path = ROOT) -> list[str]:
    """Every mismatch, as one line each. Empty means the gate passes."""
    errors: list[str] = []
    n, d = instants(publish_day)
    words = in_words(d)

    vals = plugin_effective_at(root)
    if len(vals) != 1:
        errors.append(f"{TIERS_PY}: FREE_CAP_EFFECTIVE_AT defined {len(vals)} times (want 1)")
    for v in vals:
        if v == SENTINEL:
            errors.append(f"{TIERS_PY}: FREE_CAP_EFFECTIVE_AT is still the sentinel {SENTINEL}")
        elif v != d:
            errors.append(f"{TIERS_PY}: FREE_CAP_EFFECTIVE_AT = {v} ({in_words(int(v))}), "
                          f"want D = {d} ({words})")

    for label, path in (("api", Path(api_dir) / API_TIERS),
                        ("account", Path(account_dir) / ACCOUNT_PLAN)):
        if not path.exists():
            errors.append(f"{label}: {path} not found")
            continue
        got = js_instants(path)
        if got["_malformed"]:
            errors.append(f"{label}: {path}: {len(got['_malformed'])} definition(s) not in the "
                          "gate format `const NAME = Date.parse('YYYY-MM-DDT00:00:00Z');`")
        if got["_sentinel"]:
            errors.append(f"{label}: {path}: the sentinel {SENTINEL_ISO} is still present")
        for name, want in (("FREE_CAP_NOTICE_AT", n), ("FREE_CAP_EFFECTIVE_AT", d)):
            vs = got[name]
            if len(vs) != 1:
                errors.append(f"{label}: {name} defined {len(vs)} times (want 1)")
            for v in vs:
                if v != want:
                    errors.append(f"{label}: {name} = {time.strftime('%Y-%m-%d', time.gmtime(v))}, "
                                  f"want {time.strftime('%Y-%m-%d', time.gmtime(want))}")

    counts = {(rel, anchor): c for rel, anchor, c in DOC_ANCHORS}
    for rel, anchor, found in doc_dates(root):
        want_n = counts[(rel, anchor)]
        if len(found) != want_n:
            errors.append(f"{rel}: '{anchor}' found {len(found)} time(s), want {want_n}")
        for f in found:
            if f == TOKEN:
                errors.append(f"{rel}: '{anchor}' still says {TOKEN}")
            elif f != words:
                errors.append(f"{rel}: '{anchor}' says {f}, want {words}")
    for rel in leftover_tokens(root):
        errors.append(f"{rel}: an unresolved {TOKEN} token remains")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--publish-day", required=True, help="publish day S, YYYY-MM-DD (UTC)")
    ap.add_argument("--api-dir", required=True, type=Path, help="checkout of the api repo")
    ap.add_argument("--account-dir", required=True, type=Path, help="checkout of the account app")
    ap.add_argument("--plugin-dir", type=Path, default=ROOT, help="this repo (default: here)")
    a = ap.parse_args(argv)
    try:
        n, d = instants(a.publish_day)
    except ValueError:
        print(f"--publish-day must be YYYY-MM-DD, got {a.publish_day!r}", file=sys.stderr)
        return 2
    errors = check(a.publish_day, a.api_dir, a.account_dir, a.plugin_dir)
    print(f"publish day S = {a.publish_day}; N = {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(n))}; "
          f"D = {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(d))} ({in_words(d)}, epoch {d})")
    if errors:
        print(f"FAIL: {len(errors)} mismatch(es)")
        for e in errors:
            print("  - " + e)
        return 1
    print("PASS: plugin, api and account app carry N and D; every doc date names D")
    return 0


if __name__ == "__main__":
    sys.exit(main())
