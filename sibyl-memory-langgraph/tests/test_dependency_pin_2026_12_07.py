"""W4 (panel review 2026-12-07): the langgraph-checkpoint pin.

The 0.3.0 pin was ``langgraph-checkpoint>=2.0.0,<3``. Every install resolved to
2.1.2, which is affected by PYSEC-2026-1527, PYSEC-2026-2574 and
PYSEC-2026-2573 (fixed in 3.0.0, 4.0.0 and 4.1.1), and the plugin could not be
installed next to current LangGraph. The floor is now 4.1.1, the first release
with all three fixes, and the ceiling is the next major.

Both tests fail on the base commit: the declared floor was 2.0.0 and the
resolved install was 2.1.2.
"""
from __future__ import annotations

import re
from importlib import metadata
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
FLOOR = (4, 1, 1)


def _version_tuple(v: str) -> tuple[int, ...]:
    """Leading numeric release segment only (``4.1.1``, ``4.3.2.post1`` -> (4, 3, 2))."""
    m = re.match(r"\s*(\d+(?:\.\d+)*)", v)
    assert m, v
    parts = tuple(int(x) for x in m.group(1).split("."))
    return parts + (0,) * (3 - len(parts))


def _checkpoint_spec() -> str:
    # Regex instead of tomllib: the package supports Python 3.10, which has no tomllib.
    text = PYPROJECT.read_text(encoding="utf-8")
    deps = re.search(r"^dependencies\s*=\s*\[(.*?)^\]", text, re.S | re.M)
    assert deps, "no [project] dependencies list in pyproject.toml"
    specs = re.findall(r'"(langgraph-checkpoint[^"]*)"', deps.group(1))
    assert len(specs) == 1, specs
    return specs[0]


def test_declared_pin_floor_is_4_1_1_and_ceiling_is_below_5():
    spec = _checkpoint_spec()
    clauses = [c.strip() for c in spec[len("langgraph-checkpoint"):].split(",") if c.strip()]
    lower = [c for c in clauses if c.startswith(">=")]
    upper = [c for c in clauses if c.startswith("<") and not c.startswith("<=")]
    assert len(lower) == 1 and len(upper) == 1, spec
    assert _version_tuple(lower[0][2:]) >= FLOOR, spec
    assert _version_tuple(upper[0][1:]) == (5, 0, 0), spec


def test_installed_checkpoint_is_at_least_the_floor():
    installed = metadata.version("langgraph-checkpoint")
    assert _version_tuple(installed) >= FLOOR, installed
    assert _version_tuple(installed) < (5, 0, 0), installed
