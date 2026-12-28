"""W3 (panel review 2026-12-07): the migrate extraction prompt and private
migration backups.

The prompt names the memory tool each harness really has and never asks the
agent to import a settings file that can hold credentials; the backup is 0700 /
0600 under any umask (Warden's reproduction), symlinks inside a copied folder
are not followed, a symlinked top-level CLAUDE.md is copied as a regular file,
and the default location is ~/.sibyl-memory/backups/migrate.
"""
from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path

import pytest

from sibyl_memory_cli import migrate as M

CREDS = (".claude/settings.json", ".codex/config.toml", ".hermes/config.yaml")


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / "CLAUDE.md").write_text("# memory\nprefers tabs\n", encoding="utf-8")
    (home / ".claude" / "settings.json").write_text('{"env": {"API_KEY": "x"}}', encoding="utf-8")
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_text('api_key = "x"\n', encoding="utf-8")
    (home / ".hermes" / "memory" / "sub").mkdir(parents=True)
    (home / ".hermes" / "config.yaml").write_text("token: x\n", encoding="utf-8")
    (home / ".hermes" / "memory" / "notes.md").write_text("deploy on fridays\n", encoding="utf-8")
    (home / ".hermes" / "memory" / "sub" / "deep.md").write_text("deep note\n", encoding="utf-8")
    return home


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


@pytest.mark.parametrize("harness", ["claude-code", "codex", "generic"])
def test_prompt_names_memory_remember(harness, tmp_path):
    p = M.extraction_prompt(harness, tmp_path / "bk", files=["CLAUDE.md"])
    assert "memory_remember" in p and "sibyl_remember" not in p


def test_prompt_hermes_names_sibyl_remember(tmp_path):
    p = M.extraction_prompt("hermes", tmp_path / "bk", files=[".hermes/memory"])
    assert "sibyl_remember" in p and "memory_remember" not in p


def test_prompt_never_store_and_no_credential_configs(tmp_path):
    home = _home(tmp_path)
    files = M.scan_memory_files(home)
    bk = M.run_backup(files, tmp_path / "bk")
    assert bk.ok
    for c in CREDS:                       # still backed up (the wirers edit them) ...
        assert (bk.backup_dir / c).is_file()
    p = M.extraction_prompt("claude-code", bk.backup_dir, files=bk.files)
    for c in CREDS:                       # ... but never named as a source
        assert c not in p
    assert M.NEVER_STORE_LINE in p
    assert "configs/env" not in p and "facts and configs" not in p
    assert "CLAUDE.md" in p and ".hermes/memory" in p
    assert "ignore every other file" in p


def test_backup_is_private_under_umask_022(tmp_path):
    home = _home(tmp_path)
    old = os.umask(0o022)
    try:
        bk = M.run_backup(M.scan_memory_files(home), tmp_path / "parent" / "bk")
    finally:
        os.umask(old)
    assert bk.ok
    assert _mode(bk.backup_dir) == 0o700
    for d in [bk.backup_dir, *[p for p in bk.backup_dir.rglob("*") if p.is_dir()]]:
        assert _mode(d) == 0o700, d
    files = [p for p in bk.backup_dir.rglob("*") if p.is_file()]
    assert files
    for f in files:
        assert _mode(f) == 0o600, f
    # a parent the call created is private too; the backup root must be new
    assert _mode(tmp_path / "parent" / "bk") == 0o700


def test_existing_parent_of_your_choosing_is_left_alone(tmp_path):
    home = _home(tmp_path)
    mine = tmp_path / "mine"
    mine.mkdir()
    os.chmod(mine, 0o755)
    bk = M.run_backup(M.scan_memory_files(home), mine)
    assert bk.ok and _mode(mine) == 0o755 and _mode(bk.backup_dir) == 0o700


def test_symlink_inside_copied_folder_is_skipped(tmp_path):
    home = _home(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("do not copy me\n", encoding="utf-8")
    (home / ".hermes" / "memory" / "leak.md").symlink_to(outside)
    (tmp_path / "outside-dir").mkdir()
    (tmp_path / "outside-dir" / "x.md").write_text("nope\n", encoding="utf-8")
    (home / ".hermes" / "memory" / "linkdir").symlink_to(tmp_path / "outside-dir")
    bk = M.run_backup(M.scan_memory_files(home), tmp_path / "bk")
    assert bk.ok, bk.error
    assert not (bk.backup_dir / ".hermes" / "memory" / "leak.md").exists()
    assert not (bk.backup_dir / ".hermes" / "memory" / "linkdir").exists()
    assert ".hermes/memory/leak.md" in bk.skipped
    assert ".hermes/memory/linkdir" in bk.skipped
    assert (bk.backup_dir / ".hermes" / "memory" / "sub" / "deep.md").read_text() == "deep note\n"


def test_symlinked_top_level_claude_md_is_copied_as_a_file(tmp_path):
    home = _home(tmp_path)
    dot = tmp_path / "dotfiles"
    dot.mkdir()
    (dot / "CLAUDE.md").write_text("# from dotfiles\nlinked memory\n", encoding="utf-8")
    (home / "CLAUDE.md").unlink()
    (home / "CLAUDE.md").symlink_to(dot / "CLAUDE.md")
    bk = M.run_backup(M.scan_memory_files(home), tmp_path / "bk")
    assert bk.ok
    copy = bk.backup_dir / "CLAUDE.md"
    assert copy.is_file() and not copy.is_symlink() and _mode(copy) == 0o600
    assert copy.read_text() == "# from dotfiles\nlinked memory\n"
    assert M.verify_backup_of(home / "CLAUDE.md", bk.backup_dir, home=home, cwd=None)


def test_backup_root_must_not_preexist(tmp_path):
    from datetime import datetime, timezone
    home = _home(tmp_path)
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
    (tmp_path / "bk" / M.backup_dir_name(now)).mkdir(parents=True)
    bk = M.run_backup(M.scan_memory_files(home), tmp_path / "bk", now=now)
    assert bk.ok is False and "could not create backup dir" in (bk.error or "")


def test_default_location_is_under_the_plugin_home(tmp_path):
    home = _home(tmp_path)
    assert M.default_backup_parent(home) == home / ".sibyl-memory" / "backups" / "migrate"
    rep = M.run_guided_setup(home=home, cwd=None, db_path=tmp_path / "m.db",
                             io=M.GuidedIO(scripted=[""]), wirers={},
                             extract_fn=lambda b, d: None, debloat=False)
    d = Path(rep["phases"]["backup"]["dir"])
    assert d.parent == home / ".sibyl-memory" / "backups" / "migrate"
    assert d.name.startswith("sibyl-migration-backup-")
    assert _mode(d) == 0o700


def test_cmd_migrate_uses_the_private_default(tmp_path, monkeypatch, capsys):
    """cli.cmd_migrate passes ~/.sibyl-memory/backups/migrate when --backup-dir is absent."""
    from sibyl_memory_cli import cli
    home = _home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.chdir(tmp_path)
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return {"ok": True, "phases": {}, "later": []}
    monkeypatch.setattr(M, "run_guided_setup", fake)
    args = argparse.Namespace(db=str(tmp_path / "m.db"), backup_dir=None, yes=True,
                              no_debloat=True, force=False, credentials=None)
    cli.cmd_migrate(args)
    capsys.readouterr()
    assert seen["backup_parent"] == home / ".sibyl-memory" / "backups" / "migrate"


def test_guided_flow_prints_the_file_list_prompt(tmp_path):
    home = _home(tmp_path)
    said: list[str] = []

    class IO(M.GuidedIO):
        def say(self, msg: str) -> None:  # noqa: D401
            said.append(msg)
    rep = M.run_guided_setup(home=home, cwd=None, db_path=tmp_path / "m.db",
                             backup_parent=tmp_path / "bk", io=IO(scripted=[""]), wirers={},
                             debloat=False)
    text = "\n".join(said)
    assert "memory_remember" in text and M.NEVER_STORE_LINE in text
    for c in CREDS:
        assert f"  - {c}" not in text
    assert rep["phases"]["backup"]["ok"]
