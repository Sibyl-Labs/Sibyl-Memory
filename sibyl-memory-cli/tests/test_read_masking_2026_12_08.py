"""R1 sweep rows 24 to 26 (2026-12-08): what the CLI prints from a legacy
store holding every R4 sample verbatim is masked (the CLI reads through the
client's gate and has no masking code). Row 26 (purge) is gone with the
command (2026-12-13)."""
from __future__ import annotations

import importlib.util
import json
import sys
import io
from pathlib import Path

import pytest

from sibyl_memory_cli import cli
from sibyl_memory_client.testing import write_entitlement

from conftest import assert_convention

_FIX = Path(__file__).resolve().parents[2] / "sibyl-memory-client" / "tests" / "legacy_fixture.py"
_spec = importlib.util.spec_from_file_location("legacy_fixture", _FIX)
LF = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(LF)


@pytest.fixture
def pro(test_signer, monkeypatch):
    monkeypatch.setenv("SIBYL_MEMORY_TELEMETRY", "0")
    sm = Path.home() / ".sibyl-memory"
    write_entitlement(sm, test_signer.mint(tier="pro", cap=None, src="pro"))
    creds = json.loads((sm / "credentials.json").read_text())
    LF.build_legacy_store(sm / "memory.db", creds.get("tenant_id") or creds["account_id"])
    return sm


def _run(sm: Path, capsys, *argv: str) -> str:
    cli.main(["--credentials", str(sm / "credentials.json"), "--db", str(sm / "memory.db"), *argv])
    cap = capsys.readouterr()
    assert "Traceback" not in cap.out + cap.err
    return cap.out


def test_row_24_memory_commands(pro, capsys):
    outs = [_run(pro, capsys, "memory", "list", "--limit", "500")]
    for cat in ("notes", "names", "status", "arch"):
        outs.append(_run(pro, capsys, "memory", "list", cat, "--limit", "500"))
    for q in ("deploy note", "runbook", "ebracor", "title"):
        outs.append(_run(pro, capsys, "memory", "search", q, "--limit", "50"))
    for i in range(len(LF.SAMPLES)):
        outs.append(_run(pro, capsys, "memory", "recall", "notes", f"body-{i}"))
        outs.append(_run(pro, capsys, "memory", "recall", "status", f"st-{i}"))
        outs.append(_run(pro, capsys, "memory", "neighbors", "--entity", "notes", f"body-{i}"))
    LF.assert_no_secret(outs)
    assert "[redacted:" in "".join(outs)


def test_row_25_skill_proposals(pro, capsys):
    out = _run(pro, capsys, "skills", "proposals")
    LF.assert_no_secret(out)
    import re
    ids = re.findall(r"\b([0-9a-f]{8})\b", out)
    assert ids
    for pid in ids[:5]:
        LF.assert_no_secret(_run(pro, capsys, "skills", "proposals", "show", pid))


def test_row_26_purge_is_gone(capsys):
    """Purge was dropped (finish-up 2026-12-13): `sibyl memory purge` is not a
    command. Erasure is delete, then `sibyl memory compact`."""
    with pytest.raises(SystemExit):
        cli.main(["memory", "purge", "--match-stdin", "--yes"])
    capsys.readouterr()
