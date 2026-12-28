"""End-to-end tests for the assembled `run_guided_setup` flow (the orchestrator).
Wirers are injected at fake paths; extraction is stubbed (the real-agent extraction is
validated separately by the live `claude -p` trial).

conftest forces the `claude` command absent for every test. Since panel fix 10
(2026-11-14) the Claude Code wirer then writes no MCP entry and reports `skipped`
with the manual `claude mcp add --scope user sibyl-memory -- <path>` command
(settings.json is not where Claude Code discovers servers). The `wired` path is
covered by `test_orchestrator_full_flow_with_claude_cli`, which fakes the
`claude mcp add` / `claude mcp get` calls; no test runs a real `claude`.
(W12, panel review 2026-12-07: this test was deselected in CI with the wrong
reason, "needs the claude binary".)"""
from pathlib import Path

import pytest

from sibyl_memory_cli import migrate as M
from sibyl_memory_cli import setup as SU
from sibyl_memory_cli.setup import ClaudeCodeWirer, CodexWirer
from sibyl_memory_client import MemoryClient

BLOAT = """# Project Atlas

## Identity
Atlas build agent. Stay in scope.

## Rules
- run tests before commit

## Accumulated memory
- user prefers tabs over spaces
- API base is https://api.atlas.local
- met Jordan about the Q3 roadmap
""" + "".join(f"- accumulated note {i} about the Atlas project history\n" for i in range(20))
# (2026-09-27 save/debloat build: the trim step now skips a file whose lean
# version would keep over 90 % of it, so the fixture carries enough memory to
# be worth trimming; the report's "debloat" phase is a list of per-file records.)


def _home(tmp_path):
    h = tmp_path / "home"
    (h / "proj").mkdir(parents=True)
    (h / "proj" / "CLAUDE.md").write_text(BLOAT)
    # Claude Code counts as present when its settings.json exists, so detection
    # does not depend on a `claude` command on this machine's PATH (CI has none).
    (h / ".claude").mkdir()
    (h / ".claude" / "settings.json").write_text("{}\n")
    (h / "AGENTS.md").write_text("user likes concise answers\n")
    (h / ".codex").mkdir()
    (h / ".codex" / "config.toml").write_text('model = "o4"\n')
    return h


def _fake_wirers(h):
    return {
        "claude-code": ClaudeCodeWirer(settings_path=h / ".claude" / "settings.json"),
        "codex": CodexWirer(config_path=h / ".codex" / "config.toml"),
    }


def _run_full_flow(tmp_path):
    h = _home(tmp_path); proj = h / "proj"
    db = h / ".sibyl-memory" / "memory.db"; db.parent.mkdir(parents=True)
    original = (proj / "CLAUDE.md").read_text()

    def fake_extract(backup_dir, db_path):
        # the agent reads from the BACKUP (never the live file) and writes to Sibyl
        assert (backup_dir / "proj" / "CLAUDE.md").read_text() == original
        c = MemoryClient.local(str(db_path), tenant_id="qa")
        c.set_entity("preferences", "indent", {"value": "tabs"})
        c.set_entity("facts", "api_base", {"value": "https://api.atlas.local"})
        c.set_entity("relationships", "jordan", {"note": "Q3 roadmap"})

    io = M.GuidedIO(scripted=["y"])   # confirm debloat = yes
    rep = M.run_guided_setup(home=h, cwd=proj, db_path=db, backup_parent=tmp_path / "bk",
                             io=io, wirers=_fake_wirers(h), extract_fn=fake_extract)
    return h, proj, io, rep


def _assert_rest_of_flow(h, proj, rep):
    assert rep["ok"]
    assert rep["phases"]["backup"]["ok"] and rep["phases"]["backup"]["files"] >= 3
    assert rep["phases"]["wire"]["codex"] in ("wired", "already")
    assert rep["phases"]["verify"]["new_total"] == 3
    trims = {r["file"]: r for r in rep["phases"]["debloat"]}
    assert trims["CLAUDE.md"]["written"]
    # live file trimmed, backup holds the full original
    assert (proj / "CLAUDE.md").stat().st_size < trims["CLAUDE.md"]["before"]
    bdir = Path(rep["phases"]["backup"]["dir"])
    assert "API base" in (bdir / "proj" / "CLAUDE.md").read_text()
    # codex config really got the block
    assert "[mcp_servers.sibyl_memory]" in (h / ".codex" / "config.toml").read_text()


def test_orchestrator_full_flow(tmp_path):
    """No `claude` command (conftest): the Claude Code MCP registration is
    `skipped` and the guided output carries the manual command; the rest of the
    flow (backup, codex, extraction, verify, trim) completes."""
    h, proj, io, rep = _run_full_flow(tmp_path)

    assert rep["phases"]["wire"]["claude-code"] == "skipped"
    said = "\n".join(io.lines)
    assert "claude mcp add --scope user sibyl-memory -- " in said
    assert "sibyl setup claude-code --force" in rep["later"]
    _assert_rest_of_flow(h, proj, rep)


def test_orchestrator_full_flow_with_claude_cli(tmp_path, monkeypatch):
    """`claude` on PATH (faked): the wirer registers through `claude mcp add
    --scope user`, confirms with `claude mcp get`, and reports `wired`. Every
    `claude` call goes to the fake below; nothing is executed."""
    registered = {"on": False}
    calls: list[list[str]] = []

    def fake_run(cmd, *, timeout=20.0):
        calls.append(list(cmd))
        assert cmd[:2] == ["claude", "mcp"], cmd      # the fake answers claude mcp only
        if cmd[2] == "get":
            return (0, "sibyl-memory: ok", "") if registered["on"] else (1, "", "not found")
        if cmd[2] == "add":
            registered["on"] = True
            return 0, "Added stdio MCP server sibyl-memory", ""
        if cmd[2] == "remove":
            registered["on"] = False
            return 0, "", ""
        raise AssertionError(f"unexpected claude call: {cmd}")

    monkeypatch.setattr(SU.ClaudeCodeWirer, "_claude_cli",
                        staticmethod(lambda: "/fake/bin/claude"))
    monkeypatch.setattr(SU, "_run", fake_run)
    monkeypatch.setattr(SU.ClaudeCodeWirer, "_ensure_mcp_binary",
                        lambda self, *a, **k: True)

    h, proj, io, rep = _run_full_flow(tmp_path)

    assert rep["phases"]["wire"]["claude-code"] == "wired"
    adds = [c for c in calls if c[2] == "add"]
    assert len(adds) == 1
    assert adds[0][:7] == ["claude", "mcp", "add", "--scope", "user", "sibyl-memory", "--"]
    assert ["claude", "mcp", "get", "sibyl-memory"] in calls
    assert "sibyl setup claude-code --force" not in rep["later"]
    _assert_rest_of_flow(h, proj, rep)


def test_orchestrator_no_files_aborts(tmp_path):
    h = tmp_path / "empty"; h.mkdir()
    rep = M.run_guided_setup(home=h, cwd=h, db_path=h / "m.db",
                             backup_parent=tmp_path / "bk", io=M.GuidedIO())
    assert rep["ok"] is False


def test_orchestrator_backup_failure_blocks_everything(tmp_path, monkeypatch):
    h = _home(tmp_path); proj = h / "proj"; orig = (proj / "CLAUDE.md").read_text()
    monkeypatch.setattr(M, "run_backup",
                        lambda files, parent, now=None: M.BackupResult(backup_dir=parent / "x", ok=False, error="disk full"))
    rep = M.run_guided_setup(home=h, cwd=proj, db_path=h / "m.db",
                             backup_parent=tmp_path / "bk", io=M.GuidedIO(["y"]))
    assert rep["ok"] is False
    assert "wire" not in rep["phases"] and "debloat" not in rep["phases"]
    assert (proj / "CLAUDE.md").read_text() == orig   # never touched


def test_orchestrator_declined_debloat_keeps_file(tmp_path):
    h = _home(tmp_path); proj = h / "proj"; orig = (proj / "CLAUDE.md").read_text()
    db = h / ".sibyl-memory" / "memory.db"; db.parent.mkdir(parents=True)

    def fx(bk, dbp):
        MemoryClient.local(str(dbp), tenant_id="qa").set_entity("f", "a", {"v": 1})

    rep = M.run_guided_setup(home=h, cwd=proj, db_path=db, backup_parent=tmp_path / "bk",
                             io=M.GuidedIO(scripted=["n"]),   # decline debloat
                             wirers={"codex": CodexWirer(config_path=h / ".codex" / "config.toml")},
                             extract_fn=fx)
    assert rep["phases"]["verify"]["new_total"] == 1
    assert not any(r["written"] for r in rep["phases"].get("debloat", []))
    assert (proj / "CLAUDE.md").read_text() == orig   # declined -> untouched
