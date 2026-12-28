"""`sibyl setup` guided onboarding flow (v2): backup -> wire MCP -> extract -> verify -> debloat.

Design (operator-locked 2026-05-31): one dynamic, resumable, guided flow that gets a
user "set up and optimized" no matter which harness they run. The CLI does the
DETERMINISTIC work (back up files, detect state, verify the DB, trim files) and
CONDUCTS; the user's own harness does the semantic EXTRACTION (it has the memory
tools). Every gap (no plugin, MCP not wired) prints exact per-harness instructions.

This module adds the new phases on top of the existing wirers in setup.py
(HermesWirer / ClaudeCodeWirer) and adds CodexWirer so all three harnesses are
first-class. Nothing here touches live files except the explicitly-confirmed
debloat step, and only after a verified backup exists.
"""
from __future__ import annotations

import shlex
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

# ----------------------------------------------------------------------
# 1. Memory/agent file discovery (per harness)
# ----------------------------------------------------------------------
# Candidate memory + agent files we back up + (optionally) extract from.
# Globs are resolved relative to `home`. Directories are copied whole.

HARNESS_FILES: dict[str, list[str]] = {
    "claude-code": ["CLAUDE.md", ".claude/CLAUDE.md", ".claude/settings.json"],
    "codex":       ["AGENTS.md", ".codex/config.toml", ".codex/AGENTS.md"],
    "hermes":      [".hermes/config.yaml", ".hermes/memory"],
    "generic":     ["AGENTS.md", "MEMORY.md", "memory.md", ".cursorrules", ".cursor/rules"],
}


# Save/debloat build (spec plugin-save-debloat 6.1): one surface definition.
# CONTEXT_FILES are the instruction files an agent loads on every session
# (measured by `sibyl debloat`, trimmable by the migrate trim step);
# CONFIG_FILES are backed up and extracted from, NEVER trimmed. The union is
# every HARNESS_FILES entry (a test keeps the three from drifting).
try:
    from sibyl_memory_client.lifecycle.measure import CONFIG_FILES, CONTEXT_FILES
except Exception:  # pragma: no cover - client without the lifecycle package
    CONTEXT_FILES = frozenset({"CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md", ".codex/AGENTS.md",
                               "MEMORY.md", "memory.md", ".cursorrules", ".cursor/rules"})
    CONFIG_FILES = frozenset({".claude/settings.json", ".codex/config.toml",
                              ".hermes/config.yaml", ".hermes/memory"})


@dataclass
class FoundFile:
    harness: str
    path: Path          # absolute
    rel: str            # path relative to home (for backup layout)
    is_dir: bool
    size: int
    matched: str = ""   # the HARNESS_FILES entry it matched (root-relative name)


def _backup_rel(p: Path, home: Path, cwd: Optional[Path]) -> str:
    """Collision-free backup path for a source file. Files under home keep their
    home-relative path; files outside home (a project elsewhere) get a `project/`
    prefix; anything else `external/<name>`. This prevents a home file and a
    same-named project file from clobbering each other in the backup (data-loss bug)."""
    try:
        if p.is_relative_to(home):
            return str(p.relative_to(home))
    except (ValueError, OSError):
        pass
    if cwd:
        try:
            cwd = Path(cwd)
            if p.is_relative_to(cwd):
                return "project/" + str(p.relative_to(cwd))
        except (ValueError, OSError):
            pass
    return "external/" + p.name


def scan_memory_files(home: Optional[Path] = None, cwd: Optional[Path] = None) -> list[FoundFile]:
    """Find existing memory/agent files across harnesses. De-dupes by resolved path.
    Looks in both the user's home and the current project dir (CLAUDE.md lives in projects)."""
    home = Path(home).expanduser() if home else Path.home()
    roots = [home]
    if cwd:
        roots.append(Path(cwd))
    seen: set[Path] = set()
    found: list[FoundFile] = []
    for harness, rels in HARNESS_FILES.items():
        for rel in rels:
            for root in roots:
                p = (root / rel)
                if not p.exists():
                    continue
                try:
                    key = p.resolve()
                except OSError:
                    key = p
                if key in seen:
                    continue
                seen.add(key)
                is_dir = p.is_dir()
                size = _tree_size(p) if is_dir else p.stat().st_size
                found.append(FoundFile(harness, p, _backup_rel(p, home, cwd), is_dir, size, rel))
    return found


def _tree_size(p: Path) -> int:
    """Sum the byte size of every regular file under ``p``.

    B005 (audit #19): a permission-denied file or a broken symlink raises
    OSError on ``is_file()``/``stat()``. A single un-statable entry must not
    abort the whole size estimate, so each entry is guarded independently and
    the offending one is simply skipped (counted as zero).
    """
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def _fsync_path(p: Path) -> None:
    """Best-effort fsync of a file or directory so a crash right after backup
    can't leave a partially-flushed copy. CLI-9: backups must survive a power
    loss before we trust them enough to trim the originals."""
    try:
        if p.is_dir():
            flags = getattr(os, "O_DIRECTORY", 0)
            fd = os.open(str(p), os.O_RDONLY | flags)
        else:
            fd = os.open(str(p), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        # Directory fsync is not portable everywhere; never fail the backup on it.
        pass


# ----------------------------------------------------------------------
# 2. Backup (deterministic, verified, timestamped) — the safety win
# ----------------------------------------------------------------------

@dataclass
class BackupResult:
    backup_dir: Path
    files: list[str] = field(default_factory=list)
    total_bytes: int = 0
    ok: bool = True
    error: Optional[str] = None
    # W3 (2026-12-07): symlinked entries inside a copied folder are not
    # followed; their backup-relative paths are listed here.
    skipped: list[str] = field(default_factory=list)


def default_backup_parent(home: Optional[Path] = None) -> Path:
    """Where migration backups go unless --backup-dir says otherwise:
    ``~/.sibyl-memory/backups/migrate`` (private, inside the plugin home)."""
    home = Path(home).expanduser() if home else Path.home()
    return home / ".sibyl-memory" / "backups" / "migrate"


def _private_mkdir(d: Path, created: list[Path]) -> None:
    """Create ``d`` and any missing parents 0700 (umask-proof), recording each
    directory this call created. An existing directory is left as it is."""
    missing = []
    cur = Path(d)
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for m in reversed(missing):
        try:
            os.mkdir(m, 0o700)
        except FileExistsError:
            continue
        os.chmod(m, 0o700)
        created.append(m)


def _copy_private(src: Path, dst: Path) -> int:
    """Copy the bytes of ``src`` into a NEW 0600 file ``dst`` (O_EXCL, never
    through an existing path), keep the mtime, fsync. Returns bytes copied."""
    fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                 0o600)
    n = 0
    try:
        with open(src, "rb") as fin:
            while True:
                chunk = fin.read(1 << 20)
                if not chunk:
                    break
                os.write(fd, chunk)
                n += len(chunk)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(dst, 0o600)
    try:
        st = os.stat(src)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass
    return n


def _copy_tree_private(src: Path, dst: Path, rel: str, created: list[Path],
                       skipped: list[str]) -> tuple[int, int]:
    """Copy a directory: every directory 0700, every file 0600, symlinked
    entries skipped (recorded). Returns (source bytes, copied bytes) over the
    regular files actually copied."""
    _private_mkdir(dst, created)
    src_total = dst_total = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        rroot = Path(root)
        rel_root = rroot.relative_to(src)
        keep_dirs = []
        for dn in sorted(dirs):
            sp = rroot / dn
            if sp.is_symlink():
                skipped.append(str(Path(rel) / rel_root / dn))
                continue
            keep_dirs.append(dn)
            _private_mkdir(dst / rel_root / dn, created)
        dirs[:] = keep_dirs
        for fn in sorted(files):
            sp = rroot / fn
            if sp.is_symlink() or not sp.is_file():
                skipped.append(str(Path(rel) / rel_root / fn))
                continue
            size = sp.stat().st_size
            copied = _copy_private(sp, dst / rel_root / fn)
            src_total += size
            dst_total += copied
    return src_total, dst_total


def backup_dir_name(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return "sibyl-migration-backup-" + now.strftime("%Y-%m-%dT%H_%M_%S")


def run_backup(files: list[FoundFile], dest_parent: Path, *, now: Optional[datetime] = None) -> BackupResult:
    """Copy each found file/dir into a fresh timestamped backup folder under dest_parent.
    Verifies byte counts. Never modifies sources. Aborts (ok=False) on first failure.

    W3 (2026-12-07): the backup is private whatever the umask: the backup root
    and every directory under it are 0700, every file 0600 (created O_EXCL,
    bytes copied, mtime kept, fsynced). A found top-level file that is a
    symlink is followed (a CLAUDE.md linked from a dotfiles repo) and copied as
    a regular file; symlinked entries INSIDE a copied folder are not followed
    and are listed in ``skipped``."""
    dest_parent = Path(dest_parent).expanduser()
    backup = dest_parent / backup_dir_name(now)
    res = BackupResult(backup_dir=backup)
    created: list[Path] = []
    try:
        if backup.exists() or backup.is_symlink():
            raise FileExistsError(f"{backup} already exists")
        # Parents (e.g. ~/.sibyl-memory/backups/migrate) are created 0700 when
        # missing; an existing parent of the person's choosing is left as is.
        _private_mkdir(dest_parent, created)
        if backup.exists() or backup.is_symlink():
            raise FileExistsError(f"{backup} already exists")
        from sibyl_memory_client._fsio import ensure_private_dir
        ensure_private_dir(backup)
        created.append(backup)
    except Exception as e:
        res.ok = False; res.error = f"could not create backup dir: {e}"
        return res
    for f in files:
        target = backup / f.rel
        try:
            _private_mkdir(target.parent, created)
            if f.is_dir:
                src_sz, dst_sz = _copy_tree_private(f.path, target, f.rel, created, res.skipped)
            else:
                src_sz = f.path.stat().st_size      # follows a top-level symlink
                dst_sz = _copy_private(f.path, target)
            if src_sz != dst_sz:
                res.ok = False; res.error = f"byte mismatch on {f.rel} ({src_sz} != {dst_sz})"
                return res
            res.files.append(f.rel); res.total_bytes += dst_sz
        except Exception as e:
            res.ok = False; res.error = f"copy failed on {f.rel}: {type(e).__name__}: {e}"
            return res
    # Every directory this call created is 0700 (explicit chmod: mkdir's mode
    # is filtered through the umask on some platforms).
    for d in created:
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    # CLI-9: fsync the backup directory itself so its directory entries (the
    # newly-created files) are persisted, not just the file contents.
    _fsync_path(backup)
    return res


# ----------------------------------------------------------------------
# 3. Wirers live in setup.py (canonical). Codex now auto-wires config.toml;
#    Claude Code registers via `claude mcp add --scope user`.
# ----------------------------------------------------------------------

from .setup import CodexWirer, ClaudeCodeWirer, HermesWirer  # noqa: E402  (canonical wirers)


# Per-harness wiring instructions for the guided flow (no silent edits across the board;
# we print and let the user run them, matching the operator's 'walk them through' intent).
def wire_instructions(harness: str) -> list[str]:
    if harness == "claude-code":
        return ["Open a new terminal and run:",
                "    claude mcp add sibyl-memory -- sibyl-memory-mcp",
                "Restart Claude Code (or /mcp -> reconnect sibyl-memory), then return here."]
    if harness == "codex":
        return CodexWirer().instructions()
    if harness == "hermes":
        return ["Open a new terminal and run:",
                "    sibyl setup hermes",
                "It installs the plugin and sets memory.provider: sibyl in your Hermes config.yaml. Restart Hermes."]
    return ["Register an MCP server named 'sibyl-memory' with command 'sibyl-memory-mcp' in your agent's MCP config, then restart it."]


# ----------------------------------------------------------------------
# 4. Extraction handoff — the harness does the semantic work, from the backup
# ----------------------------------------------------------------------

# W3 (2026-12-07): harness settings files are backed up (the wirers edit them)
# but are NEVER named as extraction sources: they can hold API keys and tokens.
CREDENTIAL_CONFIGS = frozenset({".claude/settings.json", ".codex/config.toml", ".hermes/config.yaml"})

# The memory tool each harness actually has: the MCP server's memory_remember
# everywhere except Hermes, whose adapter tool is sibyl_remember.
EXTRACTION_TOOL = {"claude-code": "memory_remember", "codex": "memory_remember",
                   "generic": "memory_remember", "hermes": "sibyl_remember"}

NEVER_STORE_LINE = ("Never store the value of any key, token, password or secret, and skip every "
                    "env, api_key, token or secret field. Keys belong in a secret manager such as "
                    "Doppler. If a setting matters, record only that it exists and what it is "
                    "called.")


def _is_credential_config(rel: str) -> bool:
    r = str(rel).replace("\\", "/")
    return any(r == c or r.endswith("/" + c) for c in CREDENTIAL_CONFIGS)


def extraction_prompt(harness: str, backup_dir: Path, files: Optional[list[str]] = None) -> str:
    """Tailored backup-first prompt the user runs IN their harness. Reads only from
    the backup; never edits live files. Mirrors the beta-page conventions.

    W3: names the harness's real memory tool, lists the exact backup-relative
    files to read (``files`` minus the credential-bearing settings files), and
    tells the agent never to store a credential."""
    tool = EXTRACTION_TOOL.get(harness, "memory_remember")
    sources = [f for f in (files or []) if not _is_credential_config(f)]
    if sources:
        listing = "".join(f"  - {f}\n" for f in sources)
        where = (f"Read ONLY from the backup folder at {backup_dir} (never touch my live "
                 f"files), and only these files in it; ignore every other file in that "
                 f"folder:\n{listing}")
    else:
        where = (f"Read ONLY from the backup folder at {backup_dir} (never touch my live "
                 f"files), and only its memory and instruction files; skip settings and "
                 f"config files.\n")
    return (
        where
        + "For every piece of accumulated memory in those files (facts, preferences and "
        "patterns, project context, people and relationship notes), write each one into Sibyl "
        f"Memory using {tool}:\n"
        "  - facts: structured key-value content\n"
        "  - preferences/patterns: tagged as preference\n"
        "  - project context/history: under a project namespace\n"
        "  - people/relationships: with the person's name as context\n"
        + NEVER_STORE_LINE + "\n"
        "Do not edit, trim, or delete any live file. When done, tell me how many entries you wrote "
        "in each category."
    )


# ----------------------------------------------------------------------
# 5. Verify — count what actually landed in the local Sibyl DB
# ----------------------------------------------------------------------

# Sentinel returned by db_baseline when the path EXISTS but is not a readable
# SQLite database (garbage bytes, wrong magic, locked, corrupt). Distinct from
# 0 (a valid empty DB / no DB yet). CLI-3 migrate half: the orchestrator must
# ABORT verify + debloat on this, never silently treat it as a 0-row DB and
# proceed to trim the user's real files against a backup it can't trust.
DB_UNREADABLE = -1


def _is_readable_db(db_path: Path) -> bool:
    """True if `db_path` is a non-empty file that opens as a real SQLite DB.

    A 0-byte file is treated as a fresh/empty DB by sqlite and counts as
    readable (no rows yet). Anything that fails the header check or PRAGMA is
    unreadable."""
    try:
        if not db_path.is_file():
            return False
        if db_path.stat().st_size == 0:
            return True
        with open(db_path, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return False
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("PRAGMA schema_version")
        finally:
            con.close()
        return True
    except (OSError, sqlite3.Error):
        return False


def db_baseline(db_path: Path) -> int:
    """Total entity count now, to diff against after extraction.

    Returns 0 if no DB exists yet (or an empty DB with no rows), and
    DB_UNREADABLE (-1) when the path exists but is not a usable SQLite DB —
    CLI-3: the caller must distinguish "no DB" from "unreadable DB"."""
    db_path = Path(db_path).expanduser()
    if not db_path.exists():
        return 0
    if not _is_readable_db(db_path):
        return DB_UNREADABLE
    # B001 (audit #19): close the connection on the error path too. If the
    # COUNT raises (e.g. no `entities` table yet), the bare con.close() below
    # the query would be skipped and the connection would leak.
    try:
        con = sqlite3.connect(str(db_path)); con.row_factory = sqlite3.Row
        try:
            n = con.execute("SELECT COUNT(*) c FROM entities").fetchone()["c"]
        finally:
            con.close()
        return int(n)
    except sqlite3.Error:
        # Readable SQLite file but no `entities` table yet (fresh schema) —
        # that's 0 baseline, not an unreadable DB.
        return 0


def verify_new_entries(db_path: Path, baseline_total: int) -> dict:
    """Return {'new_total': N, 'by_category': {...}, 'ok': bool}. ok = new_total > 0.

    CLI-3: if the DB path exists but is unreadable, set ok=False and flag
    `unreadable` so the orchestrator aborts rather than reporting 0 new
    entries (which would falsely gate a debloat)."""
    db_path = Path(db_path).expanduser()
    out = {"new_total": 0, "by_category": {}, "ok": False}
    if not db_path.exists():
        return out
    if not _is_readable_db(db_path):
        out["unreadable"] = True
        out["error"] = "database file exists but is not a readable SQLite database"
        return out
    # B001 (audit #19): wrap connect+query in try/finally so the connection is
    # always closed. The previous bare con.close() ran only after both queries
    # succeeded — any sqlite3.Error mid-query leaked the open connection.
    try:
        con = sqlite3.connect(str(db_path)); con.row_factory = sqlite3.Row
        try:
            total = con.execute("SELECT COUNT(*) c FROM entities").fetchone()["c"]
            cats = con.execute("SELECT category, COUNT(*) c FROM entities GROUP BY category ORDER BY c DESC").fetchall()
        finally:
            con.close()
        out["new_total"] = max(0, int(total) - int(baseline_total))
        from sibyl_memory_client.redact import mask
        out["by_category"] = mask({r["category"]: int(r["c"]) for r in cats})  # names are stored text
        out["ok"] = out["new_total"] > 0
    except sqlite3.Error as e:
        out["error"] = str(e)
    return out


# ----------------------------------------------------------------------
# 6. Debloat — confirmed trim of the live file; safe because backup exists
# ----------------------------------------------------------------------

KEEP_START, KEEP_END = "<!-- sibyl:keep -->", "<!-- /sibyl:keep -->"


def heuristic_lean(text: str) -> str:
    """Conservative lean version when the agent didn't provide one.
    If the file marks a keep-block, keep exactly that. Otherwise keep everything up to
    the first H2 section (identity/rules usually live at the top) and append a pointer.
    The full original is always in the backup, so this is reversible."""
    if KEEP_START in text and KEEP_END in text:
        core = text.split(KEEP_START, 1)[1].split(KEEP_END, 1)[0].strip()
    else:
        lines, core_lines = text.splitlines(), []
        seen_h2 = 0
        for ln in lines:
            if ln.startswith("## "):
                seen_h2 += 1
                if seen_h2 > 1:   # keep the first ## section (identity/core), trim the rest
                    break
            core_lines.append(ln)
        core = "\n".join(core_lines).strip()
    # The pointer claims only what is true: the whole file is in the backup,
    # and the migrate extraction stored entries (not necessarily this text)
    # in Sibyl Memory.
    pointer = ("\n\n<!-- Trimmed by sibyl migrate: a full copy of this file is in the pre-migration "
               "backup; the migrate extraction stored entries in Sibyl Memory, recalled on demand. -->\n")
    return core + pointer


def verify_backup_of(live_path: Path, backup_dir: Path, *, home: Path, cwd: Optional[Path]) -> bool:
    """Re-stat the SPECIFIC backup copy of `live_path` and confirm it exists
    with a matching byte count.

    CLI-9: before trimming an original we must verify the backup file on disk
    right now — not trust the in-memory `bk.ok` flag from earlier, which can't
    catch a backup that was deleted/truncated/corrupted in the meantime."""
    try:
        rel = _backup_rel(Path(live_path), Path(home), cwd)
        backup_copy = Path(backup_dir) / rel
        if not backup_copy.is_file():
            return False
        return backup_copy.stat().st_size == Path(live_path).stat().st_size
    except OSError:
        return False


def debloat_file(live_path: Path, lean_text: str, *, backup_exists: bool, dry_run: bool = False) -> dict:
    """Atomically replace live_path with lean_text. REFUSES unless backup_exists is True.
    Returns {before, after, written, error}."""
    live_path = Path(live_path).expanduser()
    out = {"before": 0, "after": len(lean_text.encode()), "written": False}
    if not backup_exists:
        out["error"] = "refused: no verified backup exists"; return out
    # CLI-8: refuse to trim through a symlink. os.replace on a symlinked target
    # would clobber whatever the link points at — potentially a file outside
    # the intended scope. The debloat is the highest-blast-radius step; it must
    # only ever rewrite a regular file we backed up.
    if live_path.is_symlink():
        out["error"] = "refused: live file is a symlink"; return out
    if not live_path.exists():
        out["error"] = "live file not found"; return out
    out["before"] = live_path.stat().st_size
    if dry_run:
        return out
    # CLI-8: mkstemp (unique per-process) + fsync + atomic os.replace, instead
    # of a fixed `.sibyl-tmp` name that two runs could collide on.
    data = lean_text.encode("utf-8")
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=str(live_path.parent),
                               prefix=live_path.name + ".", suffix=".sibyl-tmp")
    try:
        os.write(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    os.replace(tmp, str(live_path))
    out["written"] = True
    return out


# ----------------------------------------------------------------------
# 7. Orchestrator — the guided, resumable flow
# ----------------------------------------------------------------------

def detect_state(home: Optional[Path] = None, cwd: Optional[Path] = None, db_path: Optional[Path] = None) -> dict:
    """Snapshot for resumability: what's present, what's wired, how much memory exists."""
    from .setup import HermesWirer, ClaudeCodeWirer
    home = Path(home).expanduser() if home else Path.home()
    db_path = Path(db_path).expanduser() if db_path else (home / ".sibyl-memory" / "memory.db")
    wirers = {"claude-code": ClaudeCodeWirer(), "codex": CodexWirer(), "hermes": HermesWirer()}
    return {
        "files": scan_memory_files(home, cwd),
        "harnesses": {n: {"present": w.is_present(), **w.current_state()} for n, w in wirers.items()},
        "db_entries": db_baseline(db_path),
        "db_path": db_path,
    }


class GuidedIO:
    """IO seam so the guided flow is testable non-interactively. Pass `scripted`
    answers (list) to drive confirms/pauses without a TTY."""
    def __init__(self, scripted=None):
        self.scripted = list(scripted or [])
        self.lines: list[str] = []
        # True when the last confirm/pause hit end of input (no terminal):
        # the flow then says which default it took (agent handoff, N6 / N9).
        self.last_eof = False

    def say(self, s: str = "") -> None:
        self.lines.append(str(s))

    def confirm(self, q: str, *, default: bool = True) -> bool:
        self.last_eof = False
        if self.scripted:
            ans = self.scripted.pop(0)
        else:
            try:
                ans = input(f"{q} [{'Y/n' if default else 'y/N'}]: ").strip()
            except EOFError:
                ans = ""
                self.last_eof = True
        return default if not ans else ans.strip().lower().startswith("y")

    def pause(self, q: str = "press Enter to continue") -> None:
        self.last_eof = False
        if self.scripted:
            self.scripted.pop(0)
            return
        try:
            input(q)
        except EOFError:
            self.last_eof = True


def run_guided_setup(*, home=None, cwd=None, db_path=None, backup_parent=None,
                     io: Optional[GuidedIO] = None, wirers: Optional[dict] = None,
                     extract_fn: Optional[Callable[[Path, Path], None]] = None,
                     debloat: bool = True, force: bool = False, now=None) -> dict:
    """The assembled guided flow: backup -> auto-wire each harness (instructions on
    failure) -> extraction handoff -> verify -> confirmed debloat. Returns a structured
    report. `extract_fn(backup_dir, db_path)` performs/simulates extraction; default
    prints the prompt for the user to run in their own harness. `wirers` is injectable
    so tests (and isolation) never touch real config."""
    from .setup import ALL_WIRERS
    io = io or GuidedIO()
    home = Path(home).expanduser() if home else Path.home()
    db_path = Path(db_path).expanduser() if db_path else (home / ".sibyl-memory" / "memory.db")
    backup_parent = (Path(backup_parent).expanduser() if backup_parent
                     else default_backup_parent(home))
    # Agent handoff (spec 2026-10-03 rows N4 to N10): `handoff` is the block of
    # a failing phase; `later` collects follow-ups for the final block.
    report: dict = {"ok": True, "phases": {}, "later": []}

    # 1. scan + backup (deterministic, first, never modifies sources)
    files = scan_memory_files(home, cwd)
    report["files"] = [f.rel for f in files]
    if not files:
        io.say("No memory/agent files found. Nothing to migrate.")
        report["ok"] = False
        report["handoff"] = {"next": "sibyl setup", "human": None}
        return report
    bk = run_backup(files, backup_parent, now=now)
    report["phases"]["backup"] = {"ok": bk.ok, "dir": str(bk.backup_dir), "files": len(bk.files)}
    if not bk.ok:
        io.say(f"Backup failed: {bk.error}. Aborting; nothing else touched.")
        report["ok"] = False
        report["handoff"] = {
            "next": "sibyl migrate --backup-dir <dir>",
            "human": f"the backup folder {backup_parent} could not be written ({bk.error}); pick "
                     "another with --backup-dir"}
        return report
    io.say(f"Backed up {len(bk.files)} files -> {bk.backup_dir} (originals untouched)")
    if bk.skipped:
        report["phases"]["backup"]["skipped"] = list(bk.skipped)
        io.say(f"Not copied (symlinks inside a copied folder are not followed): "
               f"{', '.join(bk.skipped[:10])}{' ...' if len(bk.skipped) > 10 else ''}")

    # 2. detect + auto-wire each present harness; fall back to instructions
    if wirers is None:
        wirers = {n: cls() for n, cls in ALL_WIRERS.items()}
    detected = {n: w for n, w in wirers.items() if w.is_present()}
    wire_report = {}
    for name, w in detected.items():
        if w.current_state().get("wired_with_sibyl"):
            wire_report[name] = "already"
            continue
        outcome = w.wire(force=force)
        wire_report[name] = outcome.status
        if outcome.status not in ("wired", "already"):
            io.say(f"{name}: auto-wire incomplete ({outcome.message}). Do this manually:")
            for ln in wire_instructions(name):
                io.say("  " + ln)
            io.say(f"ask your human: run the steps above, restart {getattr(w, 'display_name', name)}, "
                   "then tell me")
            report["later"].append(f"sibyl setup {name} --force")
    report["phases"]["wire"] = wire_report

    # 3. extraction (the harness does it; default prints the prompt + pauses)
    baseline = db_baseline(db_path)
    # CLI-3: if the DB path exists but is unreadable, do NOT proceed to verify
    # + debloat. A debloat trims the user's live files; gating it on a DB we
    # cannot read would be unsafe. Abort cleanly with the originals intact.
    if baseline == DB_UNREADABLE:
        io.say("Sibyl memory DB exists but is unreadable (not a valid SQLite database).")
        io.say("Aborting before verify/trim — your originals and backup are intact.")
        report["phases"]["verify"] = {"new_total": 0, "by_category": {}, "ok": False, "unreadable": True}
        report["ok"] = False
        report["handoff"] = {"next": "sibyl status",
                             "human": f"{db_path} is not a readable SQLite file; move it aside or "
                                      "point --db elsewhere"}
        return report
    target = next(iter(detected), "claude-code")
    if extract_fn is not None:
        extract_fn(bk.backup_dir, db_path)
    else:
        io.say("Run this in your agent (it reads the backup, writes to Sibyl):")
        io.say(extraction_prompt(target, bk.backup_dir, files=bk.files))
        io.pause("After it finishes, press Enter to verify")
        if io.last_eof:
            io.say("no terminal to wait on: verify runs now and will count 0; after your agent runs "
                   "the prompt above, check with sibyl memory list and trim with sibyl debloat plan")
            io.say("ask your human: nothing; I run the extraction prompt above myself in this session")

    # 4. verify
    v = verify_new_entries(db_path, baseline)
    report["phases"]["verify"] = v
    io.say(f"Verified {v['new_total']} new entries in Sibyl Memory.")

    # 5. debloat (confirmed per file; safe because the backup exists).
    # Save/debloat build (spec 6.2): every instruction file the scan found is a
    # candidate (CLAUDE.md, AGENTS.md, .cursorrules, ...), not a hardcoded
    # CLAUDE.md; configuration files are never candidates; .cursor/rules is a
    # directory (measured by `sibyl debloat`, never trimmed). A project
    # .debloat.json "surface" narrows the candidates. One question per file,
    # default No; --yes never answers it.
    if debloat and v["ok"]:
        records: list[dict] = []
        for f, why in trim_candidates(files, home=home, cwd=cwd):
            if why:
                io.say(f"{f.matched or f.path.name}: {why}; left as is.")
                continue
            label = _trim_label(f, home=home, cwd=cwd)
            try:
                text = f.path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                io.say(f"{label}: not UTF-8 text; left as is.")
                _later_once(report, "sibyl debloat plan")
                continue
            lean = lean_text_for(text, f.path.name, bk.backup_dir)
            if lean is None:
                io.say(f"{label}: no safe trim found; left as is.")
                _later_once(report, "sibyl debloat plan")
                continue
            if not io.confirm(f"Trim {label} to lean now? Full backup is safe at {bk.backup_dir}",
                              default=False):
                if io.last_eof:
                    io.say(f"no terminal: {label} not trimmed (default no); later: "
                           f"sibyl debloat apply {shlex.quote(label)} --yes")
                records.append({"file": label, "written": False, "declined": True,
                                "before": f.path.stat().st_size, "after": 0})
                _later_once(report, "sibyl debloat plan")
                continue
            # CLI-9: re-verify the actual backup copy of THIS file on disk right
            # now, instead of trusting the earlier in-memory bk.ok.
            backup_ok_now = bk.ok and verify_backup_of(f.path, bk.backup_dir, home=home, cwd=cwd)
            if not backup_ok_now:
                io.say(f"Backup of {label} could not be re-verified; skipping trim. Original untouched.")
                records.append({"file": label, "written": False, "before": f.path.stat().st_size,
                                "after": 0, "error": "backup re-verification failed"})
                _later_once(report, "sibyl debloat plan")
                continue
            d = debloat_file(f.path, lean, backup_exists=backup_ok_now)
            records.append({"file": label, "written": d["written"], "before": d["before"],
                            "after": d["after"], **({"error": d["error"]} if d.get("error") else {})})
            if d["written"]:
                io.say(f"Trimmed {label}. Backup safe at {bk.backup_dir}")
        if records:
            report["phases"]["debloat"] = records
    return report


def _later_once(report: dict, cmd: str) -> None:
    later = report.setdefault("later", [])
    if cmd not in later:
        later.append(cmd)


def _trim_label(f: FoundFile, *, home: Path, cwd: Optional[Path]) -> str:
    """The name a person recognises: project files relative to the project,
    home files as ~/<rel>."""
    if cwd is not None:
        try:
            return str(Path(f.path).relative_to(Path(cwd)))
        except ValueError:
            pass
    try:
        return "~/" + str(Path(f.path).relative_to(Path(home)))
    except ValueError:
        return f.path.name


def _within_roots(p: Path, home: Path, cwd: Optional[Path]) -> bool:
    ap = Path(os.path.normpath(str(p)))
    for base in [home] + ([Path(cwd)] if cwd is not None else []):
        bp = Path(os.path.normpath(str(base)))
        try:
            if ap == bp or ap.is_relative_to(bp):
                return True
        except ValueError:
            continue
    return False


def _project_surface(cwd: Optional[Path], home: Path) -> Optional[set]:
    """Resolved absolute paths named by a project .debloat.json "surface", or
    None when there is none. Entries outside home and the project are ignored."""
    if cwd is None:
        return None
    cfg = Path(cwd) / ".debloat.json"
    try:
        if not cfg.is_file() or cfg.is_symlink() or cfg.stat().st_size > 64 * 1024:
            return None
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    surface = data.get("surface") if isinstance(data, dict) else None
    if not isinstance(surface, list):
        return None
    out = set()
    for entry in surface:
        if not isinstance(entry, str) or not entry:
            continue
        p = Path(entry) if Path(entry).is_absolute() else Path(cwd) / entry
        if _within_roots(p, home, cwd):
            out.add(os.path.normpath(str(p)))
    return out


def trim_candidates(files: list[FoundFile], *, home: Path, cwd: Optional[Path]
                    ) -> list[tuple[FoundFile, str]]:
    """(file, reason-it-is-skipped or '') for every scanned file that is an
    instruction file, in scan order. Config files never appear; a directory
    (.cursor/rules) appears with its reason; an empty file is skipped."""
    surface = _project_surface(cwd, Path(home))
    out: list[tuple[FoundFile, str]] = []
    for f in files:
        if f.matched not in CONTEXT_FILES:
            continue
        if surface is not None and os.path.normpath(str(f.path)) not in surface:
            continue
        if f.is_dir:
            out.append((f, "a directory (measured by sibyl debloat, never trimmed)"))
            continue
        if f.size <= 0:
            continue
        if f.path.is_symlink():
            out.append((f, "a symlink"))
            continue
        out.append((f, ""))
    return out


def lean_text_for(text: str, name: str, backup_dir: Path, *, now=None) -> Optional[str]:
    """The lean version of an instruction file, or None when there is no safe
    trim. The safe splitter's CURRENT projection when it finds history
    (spec 6.2), else the first-H2 rule (heuristic_lean). A result that keeps
    under 10 % or over 90 % of the original is not a safe trim; neither is a
    file that is not Markdown or plain text."""
    try:
        from sibyl_memory_client.lifecycle import splitter as S
    except Exception:  # pragma: no cover
        S = None
    kind = S.kind_for(name) if S is not None else ("markdown" if name.endswith(".md") else None)
    if kind is None:
        return None
    lean = None
    if S is not None:
        pl = S.split(text, kind=kind, now=now)
        if pl.safe:
            eol = "\r\n" if "\r\n" in text else "\n"
            sep = "" if (pl.current == "" or pl.current.endswith("\n")) else eol
            lean = (pl.current + sep + "<!-- Trimmed by sibyl migrate: a full copy of this file is in "
                    f"the backup at {backup_dir}; the migrate extraction stored entries in Sibyl "
                    "Memory, recalled on demand. -->" + eol)
    if lean is None:
        lean = heuristic_lean(text)
    before, after = len(text.encode("utf-8")), len(lean.encode("utf-8"))
    if before == 0 or after >= before * 0.9 or after <= before * 0.1:
        return None
    return lean
