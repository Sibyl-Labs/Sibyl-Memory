"""W10 (panel review 2026-12-07): `sibyl save --fact` keys are collision-safe.

cli <= 0.7.0 keyed a fact by its first 60 lowercase ASCII characters. Two facts
sharing that prefix, or two non-ASCII facts sharing their only ASCII word, got
the same `fact/<slug>` and the second silently replaced the first, exit 0.

A fact is now keyed `<slug48>-<sha256[:10]>`: the same text always gives the
same key, different text a different one. A fact saved under its old key is
recognized and not duplicated; a key that already holds different text is
never overwritten.

The Atlas, CJK and concurrency tests fail on the base commit (one entity, the
second value replaced the first).
"""
from __future__ import annotations

import io
import json
import multiprocessing
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from sibyl_memory_cli import cli
from sibyl_memory_cli import lifecycle_cli as LC
from sibyl_memory_client import MemoryClient

from conftest import assert_convention

ATLAS_A = ("The staging API base URL for the Atlas project billing microservice is "
           "https://a.example")
ATLAS_B = ("The staging API base URL for the Atlas project billing microservice is "
           "https://b.example and the key rotates weekly")
CJK_A = "数据库密码在 vault 里"
CJK_B = "备份策略见 vault"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setenv("SIBYL_MEMORY_TELEMETRY", "0")
    monkeypatch.setenv("NO_COLOR", "1")


@pytest.fixture(autouse=True)
def _offline_server(monkeypatch):
    """No test reaches an api: /check-write answers uncapped and the CLI's own
    HTTP calls fail as offline."""
    from sibyl_memory_client import _capcheck
    monkeypatch.setattr(_capcheck, "_default_check_write_fn",
                        lambda url, payload, timeout=4.0: {"ok": True, "tier": "pro", "cap_bytes": None})

    def offline(*a, **k):
        raise cli.HttpError(0, {}, "offline")
    monkeypatch.setattr(cli, "http_request", offline)


@pytest.fixture
def sm():
    return Path.home() / ".sibyl-memory"


def _acct(sm: Path) -> list[str]:
    return ["--credentials", str(sm / "credentials.json"), "--db", str(sm / "memory.db")]


def _client(sm: Path) -> MemoryClient:
    c = json.loads((sm / "credentials.json").read_text())
    return MemoryClient.local(str(sm / "memory.db"), tenant_id=c.get("tenant_id") or c["account_id"],
                              credentials_path=sm / "credentials.json")


def _facts(sm: Path) -> dict[str, str]:
    return {e["name"]: e["body"]["value"] for e in _client(sm).list_entities("fact", limit=1000)}


def _save(sm: Path, capsys, text: str, *extra: str) -> tuple[int, str]:
    rc = cli.main(_acct(sm) + ["save", "--fact", text, *extra])
    cap = capsys.readouterr()
    assert_convention(cap.out, cap.err)
    return rc, cap.out


def test_key_shape_is_slug48_plus_hash10_and_deterministic():
    k = LC._fact_key(ATLAS_A)
    base, _, h = k.rpartition("-")
    assert len(h) == 10 and all(ch in "0123456789abcdef" for ch in h)
    assert len(base) <= 48 and ATLAS_A.lower().startswith(base.replace("-", " ")[:10])
    assert LC._fact_key(ATLAS_A) == k
    assert LC._fact_key(ATLAS_B) != k
    assert LC._fact_key("数据库").startswith("fact-")


def test_atlas_facts_sharing_60_chars_are_two_entities(sm, capsys):
    assert LC._legacy_slug(ATLAS_A) == LC._legacy_slug(ATLAS_B)     # the old collision
    rc_a, out_a = _save(sm, capsys, ATLAS_A)
    rc_b, out_b = _save(sm, capsys, ATLAS_B)
    assert rc_a == rc_b == 0
    ka, kb = LC._fact_key(ATLAS_A), LC._fact_key(ATLAS_B)
    assert f"Saved fact/{ka}." in out_a and f"Saved fact/{kb}." in out_b
    assert _facts(sm) == {ka: ATLAS_A, kb: ATLAS_B}
    for k, v in ((ka, ATLAS_A), (kb, ATLAS_B)):
        assert cli.main(_acct(sm) + ["memory", "recall", "fact", k]) == 0
        assert v in capsys.readouterr().out


def test_cjk_facts_sharing_their_only_ascii_word_are_two_entities(sm, capsys):
    assert LC._legacy_slug(CJK_A) == LC._legacy_slug(CJK_B) == "vault"
    assert _save(sm, capsys, CJK_A)[0] == 0
    assert _save(sm, capsys, CJK_B)[0] == 0
    assert sorted(_facts(sm).values()) == sorted([CJK_A, CJK_B])


def test_same_fact_twice_is_one_entity(sm, capsys):
    assert _save(sm, capsys, "  the deploy key rotates monthly ")[0] == 0
    rc, out = _save(sm, capsys, "the deploy key rotates monthly")
    k = LC._fact_key("the deploy key rotates monthly")
    assert rc == 0 and f"Already saved as fact/{k}." in out
    assert _facts(sm) == {k: "the deploy key rotates monthly"}


def test_legacy_key_with_same_value_is_recognized(sm, capsys):
    text = "The deploy key lives in the vault"
    legacy = LC._legacy_slug(text)
    _client(sm).set_entity("fact", legacy, {"value": text, "saved_at": "2026-11-01T00:00:00Z"})
    rc, out = _save(sm, capsys, text)
    assert rc == 0 and f"Already saved as fact/{legacy}." in out
    assert _facts(sm) == {legacy: text}


def test_legacy_key_with_other_value_is_left_alone(sm, capsys):
    old = "The staging API base URL for the Atlas project billing microservice is https://old"
    legacy = LC._legacy_slug(ATLAS_A)
    _client(sm).set_entity("fact", legacy, {"value": old, "saved_at": "2026-11-01T00:00:00Z"})
    rc, out = _save(sm, capsys, ATLAS_A)
    k = LC._fact_key(ATLAS_A)
    assert rc == 0 and f"Saved fact/{k}." in out
    assert _facts(sm) == {legacy: old, k: ATLAS_A}


def test_forced_key_collision_never_overwrites(sm, capsys, monkeypatch):
    monkeypatch.setattr(LC, "_fact_key", lambda text: "collide-0000000000")
    assert _save(sm, capsys, "first fact")[0] == 0
    rc, out = _save(sm, capsys, "second fact")
    assert rc == 1
    assert "A different fact is already stored under fact/collide-0000000000. Nothing was written." in out
    assert _facts(sm) == {"collide-0000000000": "first fact"}


def test_preview_names_the_new_key_and_writes_nothing(sm, capsys):
    rc, out = _save(sm, capsys, ATLAS_A, "--preview")
    assert rc == 0 and f"would write fact/{LC._fact_key(ATLAS_A)}  (nothing written)" in out
    assert _facts(sm) == {}


def _child_save(home, trusted, argv, barrier, q):
    """One spawned `sibyl save --fact` process: the fake home and the test
    signer's public key, the same offline stand-ins as the fixtures above."""
    import os
    os.environ.update(HOME=home, USERPROFILE=home, SIBYL_MEMORY_TELEMETRY="0", NO_COLOR="1")
    buf = io.StringIO()
    try:
        from sibyl_memory_client import _capcheck, _entitlement
        _entitlement.TRUSTED_KEYS = dict(trusted)

        def no_refresh(*a, **k):
            raise AssertionError("no entitlement refresh in this test")
        _entitlement.http_refresh = no_refresh
        _capcheck._default_check_write_fn = (
            lambda url, payload, timeout=4.0: {"ok": True, "tier": "pro", "cap_bytes": None})

        def offline(*a, **k):
            raise cli.HttpError(0, {}, "offline")
        cli.http_request = offline
        barrier.wait(timeout=60)
        with redirect_stdout(buf):
            rc = cli.main(argv)
    except BaseException as e:   # report, never hang the parent
        rc = f"{type(e).__name__}: {e}"
    q.put((rc, buf.getvalue()))


def test_twelve_concurrent_processes_save_twelve_facts(sm, capsys, test_signer):
    # Twelve spawned processes run the real `sibyl save --fact` on one store at
    # once, twelve facts sharing their first 60 characters.
    prefix = ATLAS_A[:60]
    texts = [f"{prefix} variant number {i} of the billing note" for i in range(12)]
    assert len({LC._legacy_slug(t) for t in texts}) == 1
    _client(sm).list_entities()                       # store created before the race
    ctx = multiprocessing.get_context("spawn")
    barrier, q = ctx.Barrier(12), ctx.Queue()
    procs = [ctx.Process(target=_child_save,
                         args=(str(Path.home()), test_signer.trusted,
                               _acct(sm) + ["save", "--fact", t], barrier, q))
             for t in texts]
    for p in procs:
        p.start()
    results = [q.get(timeout=180) for _ in procs]
    for p in procs:
        p.join(timeout=60)
    assert [r[0] for r in results] == [0] * 12, results
    for _rc, out in results:
        assert_convention(out)
    assert sorted(_facts(sm).values()) == sorted(texts)


# ---- R11 (2026-12-08): a key never embeds a credential; no input crashes -----------

import importlib.util as _ilu  # noqa: E402
import re as _re  # noqa: E402
import sqlite3 as _sqlite3  # noqa: E402

_FIX = Path(__file__).resolve().parents[2] / "sibyl-memory-client" / "tests" / "legacy_fixture.py"
_spec = _ilu.spec_from_file_location("legacy_fixture", _FIX)
LF = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(LF)


def _raw_names(sm: Path) -> list[str]:
    con = _sqlite3.connect(str(sm / "memory.db"))
    try:
        return [r[0] for r in con.execute("SELECT name FROM entities WHERE category = 'fact'")]
    finally:
        con.close()


@pytest.mark.parametrize("kind", list(LF.SAMPLES))
def test_credential_facts_keyed_from_masked_text(sm, capsys, kind):
    s = LF.SAMPLES[kind]
    for text in (s, f"{s} is the staging credential", f"the staging credential is {s} ok"):
        rc, out = _save(sm, capsys, text)
        assert rc == 0 and "secret manager" in out and "Doppler" in out, out
        LF.assert_no_secret(out)
        rc, out = _save(sm, capsys, text)
        assert rc == 0 and "Already saved" in out
        LF.assert_no_secret(out)
    LF.assert_no_secret(_raw_names(sm))
    frag = _re.sub(r"[^A-Za-z0-9]", "", s)
    frag = frag[len(frag) // 2 - 6: len(frag) // 2 + 6]
    rc = cli.main(_acct(sm) + ["memory", "search", frag])
    out = capsys.readouterr().out
    assert rc == 0 and "no matches" in out


def test_legacy_key_with_embedded_credential_prints_masked(sm, capsys):
    text = "the aws key is " + LF.SAMPLES["aws"]
    legacy = LC._legacy_slug(text)
    assert LF.SAMPLES["aws"].lower() in legacy
    _client(sm).set_entity("fact", legacy, {"value": text, "saved_at": "2026-11-01T00:00:00Z"})
    rc, out = _save(sm, capsys, text)
    assert rc == 0 and "Already saved as fact/" in out
    LF.assert_no_secret(out)


@pytest.mark.parametrize("text", ["", "   ", "x" * 10_000, "!@#$%^&*()_+-=[]{}|;':,./<>?",
                                  "数据库密码", "lone \ud800 surrogate", "nul \x00 inside"])
def test_odd_inputs_end_with_a_handoff(sm, capsys, text):
    rc = cli.main(_acct(sm) + ["save", "--fact", text])
    cap = capsys.readouterr()
    assert "Traceback" not in cap.out + cap.err
    assert_convention(cap.out, cap.err)
