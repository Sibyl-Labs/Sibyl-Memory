"""R10 benchmark (2026-12-08): set_entity UPDATE latency through MemoryClient,
free tier, real CapGate. Not collected by pytest (no test_ prefix).

    python bench_write_r10.py --src <sibyl-memory-client/src> --home <empty dir>

Layouts: N=200 one store; N=1,500 one store; N=1,500 plus a second store at
~/.hermes/sibyl/memory.db (200 entities). 500 updates of existing rows; prints
one JSON line per layout with p50/p95 in ms and sqlite3.connect calls per
write. The gate's limit is raised to 64 MiB on both trees so the 1,500-row
layouts stay under it (same code path; only the number differs).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import statistics
import sys
import time
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--home", required=True)
    ap.add_argument("--writes", type=int, default=500)
    a = ap.parse_args()
    sys.path.insert(0, a.src)
    from sibyl_memory_client import MemoryClient
    from sibyl_memory_client.testing import NullEntitlementGate
    body = {"text": "x" * 1000}
    for name, n, second in (("n200", 200, False), ("n1500", 1500, False),
                            ("n1500+hermes", 1500, True)):
        home = Path(a.home) / name
        shutil.rmtree(home, ignore_errors=True)
        home.mkdir(parents=True)
        os.environ["HOME"] = str(home)
        os.environ.pop("SIBYL_MEMORY_DB", None)
        os.environ.pop("HERMES_HOME", None)
        os.environ["SIBYL_MEMORY_TELEMETRY"] = "0"
        if second:
            h = MemoryClient.local(home / ".hermes" / "sibyl" / "memory.db",
                                   entitlement_gate=NullEntitlementGate(), telemetry=False)
            h._cap_gate._cap = 64 << 20
            for i in range(200):
                h.set_entity("h", f"h{i}", body)
            h.storage.close()
        c = MemoryClient.local(home / "store" / "memory.db", entitlement_gate=NullEntitlementGate(),
                               telemetry=False)
        c._cap_gate._cap = 64 << 20
        for i in range(n):
            c.set_entity("note", f"e{i}", body)
        for i in range(20):                                   # warm-up
            c.set_entity("note", f"e{i}", {"text": "w" * 1000})
        calls = [0]
        real = sqlite3.connect

        def counting(*x, **k):
            calls[0] += 1
            return real(*x, **k)
        sqlite3.connect = counting
        times = []
        try:
            for i in range(a.writes):
                t0 = time.perf_counter()
                c.set_entity("note", f"e{i % n}", {"text": str(i) + "y" * 1000})
                times.append((time.perf_counter() - t0) * 1000)
        finally:
            sqlite3.connect = real
        times.sort()
        print(json.dumps({"layout": name, "p50_ms": round(statistics.median(times), 3),
                          "p95_ms": round(times[int(len(times) * 0.95)], 3),
                          "connects_per_write": calls[0] / a.writes}))
        c.storage.close()


if __name__ == "__main__":
    main()
