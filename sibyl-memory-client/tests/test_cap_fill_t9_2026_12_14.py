"""T9 (cap cutover spec section 11): the fill test at the final constant.

A store is filled to its cap by the RELEASED 0.10.0 client (5 MiB of database
file, the trigram shadow and free pages included), then opened by this client
(0.11.0). Measured per body profile: the user text held, the stored content
the 0.11.0 counter charges, and the percent of the 1,572,864-byte cap that
content uses after the upgrade. Gate: every profile lands under 100 percent,
so nobody who is full today is over the new cap on upgrade day. A second pass
fills 0.11.0 itself to the final cap and reports the user text it holds; those
are the figures a public comparison may quote.

The released client must be a real 0.10.0 install: point
``SIBYL_T9_RELEASED_SRC`` at the site-packages directory of an environment
holding ``sibyl-memory-client==0.10.0`` from PyPI (its
``sibyl_memory_client-0.10.0.dist-info`` must sit beside the package). The
test is skipped, with the reason, when the variable is unset or does not name
such a directory: the plugin clone is the release under test, never 0.10.0.
Run with ``-s`` to see the table.
"""
from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from sibyl_memory_client import MemoryClient
from sibyl_memory_client._capcheck import CapGate, TierCache
from sibyl_memory_client.exceptions import CapExceededError
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.tiers import FREE, SOFT_CAPS

RELEASED_VERSION = "0.10.0"
_RELEASED_ENV = os.environ.get("SIBYL_T9_RELEASED_SRC", "").strip()
RELEASED_SRC = Path(_RELEASED_ENV) if _RELEASED_ENV else None


def _released_skip_reason() -> str | None:
    if RELEASED_SRC is None:
        return ("SIBYL_T9_RELEASED_SRC is not set: point it at the site-packages of a "
                f"venv with sibyl-memory-client=={RELEASED_VERSION} from PyPI")
    if not (RELEASED_SRC / "sibyl_memory_client" / "client.py").is_file():
        return f"SIBYL_T9_RELEASED_SRC={RELEASED_SRC} holds no sibyl_memory_client package"
    if not (RELEASED_SRC / f"sibyl_memory_client-{RELEASED_VERSION}.dist-info").is_dir():
        return (f"SIBYL_T9_RELEASED_SRC={RELEASED_SRC} is not a sibyl-memory-client "
                f"{RELEASED_VERSION} install (no matching dist-info)")
    return None
FINAL = SOFT_CAPS[FREE]
MIB = 1024 * 1024
PROFILES = {"short": 120, "medium": 1_000, "long": 8_000}     # characters of text per memory

_WORDS = ("the project decision meeting client deadline review budget design team plan "
          "release customer feedback issue fix test build deploy roadmap priority risk "
          "owner status update notes call email follow up contract scope estimate api "
          "database search memory agent model prompt context session summary weekly").split()


def _text(rng: random.Random, n: int) -> str:
    out: list[str] = []
    size = 0
    while size < n:
        w = rng.choice(_WORDS)
        out.append(w)
        size += len(w) + 1
    return " ".join(out)[:n]


_FILL_010 = r"""
import json, random, sys
sys.path.insert(0, sys.argv[1])
from sibyl_memory_client import MemoryClient, __file__ as f
from sibyl_memory_client.testing import NullEntitlementGate
from sibyl_memory_client.exceptions import CapExceededError
WORDS = json.loads(sys.argv[4])
def text(rng, n):
    out, size = [], 0
    while size < n:
        w = rng.choice(WORDS); out.append(w); size += len(w) + 1
    return " ".join(out)[:n]
rng = random.Random(9)
c = MemoryClient.local(sys.argv[2], entitlement_gate=NullEntitlementGate())
n = int(sys.argv[3]); held = 0; count = 0
while True:
    t = text(rng, n)
    try:
        c.set_entity("notes", f"m{count:06d}", {"text": t})
    except CapExceededError:
        break
    held += len(t.encode()); count += 1
print(json.dumps({"file": f, "entities": count, "user_text": held}))
"""


def _fill_released(db: Path, chars: int) -> dict:
    res = subprocess.run([sys.executable, "-c", _FILL_010, str(RELEASED_SRC), str(db), str(chars),
                          json.dumps(_WORDS)], capture_output=True, text=True, timeout=900,
                         env={**os.environ, "SIBYL_MEMORY_TELEMETRY": "0"})
    assert res.returncode == 0, res.stderr[-2000:]
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["file"].startswith(str(RELEASED_SRC)), out["file"]      # really the released code
    return out


def _fill_current(db: Path, chars: int) -> dict:
    c = MemoryClient.local(db, entitlement_gate=NullEntitlementGate())
    c._cap_gate = CapGate(account_id=None, session_token=None,
                          db_size_fn=lambda: c._primary_bytes() or 0,
                          cache=TierCache(db.parent / "tc.json"))      # pre-activation: local 1.5 MB
    rng = random.Random(9)
    held = count = 0
    while True:
        t = _text(rng, chars)
        try:
            c.set_entity("notes", f"m{count:06d}", {"text": t})
        except CapExceededError:
            break
        held += len(t.encode())
        count += 1
    content = c._primary_bytes()
    c.storage.close()
    return {"entities": count, "user_text": held, "content": content}


@pytest.mark.skipif(_released_skip_reason() is not None,
                    reason=_released_skip_reason() or "")
def test_t9_fill_at_the_final_constant(tmp_path, capsys):
    rows = []
    for name, chars in PROFILES.items():
        db = tmp_path / name / "memory.db"
        db.parent.mkdir()
        old = _fill_released(db, chars)
        file_before = db.stat().st_size + (Path(str(db) + "-wal").stat().st_size
                                           if Path(str(db) + "-wal").exists() else 0)
        c = MemoryClient.local(db, entitlement_gate=NullEntitlementGate())   # the upgrade
        content = c._primary_bytes()
        assert len(c.list_entities(category="notes", limit=5)) == 5
        c.storage.close()
        new = _fill_current(tmp_path / name / "fresh.db", chars)
        rows.append({"profile": name, "chars": chars,
                     "v010_entities": old["entities"], "v010_user_text": old["user_text"],
                     "v010_file": file_before, "content_after_upgrade": content,
                     # Truncated, never rounded up: 1,572,529 of 1,572,864 is
                     # 99.97 %, not "100.0" (the gate reads the raw bytes).
                     "pct_of_final_cap": math.floor(10000 * content / FINAL) / 100,
                     "v011_entities": new["entities"], "v011_user_text": new["user_text"],
                     "v011_content": new["content"]})
    with capsys.disabled():
        print("\nT9 fill at", FINAL, "bytes")
        for r in rows:
            print(json.dumps(r))
    for r in rows:
        assert r["content_after_upgrade"] < FINAL, r                    # the gate
        assert r["v011_content"] <= FINAL
        assert r["v011_user_text"] > r["v010_user_text"]                 # more text than a full 0.10.0
