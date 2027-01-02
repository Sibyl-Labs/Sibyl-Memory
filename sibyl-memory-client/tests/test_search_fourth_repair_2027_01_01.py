"""Fourth search repair before 0.12.0 (2027-01-01).

A date in a query is read word by word. In ranked order on a small store a
limit above one pass reads on past rows that hold only common words."""
import sibyl_memory_client.client as C
import sibyl_memory_client.multi_record as M
from sibyl_memory_client import MemoryClient
from sibyl_memory_client.multi_record import multi_record_search
from sibyl_memory_client.testing import NullEntitlementGate


def _client(path):
    return MemoryClient.local(str(path), tenant_id="t1", entitlement_gate=NullEntitlementGate(),
                              tier="pro", telemetry=False)


def names(rows):
    return [h.get("key") or h.get("name") for h in rows]


def test_a_date_in_a_query_is_its_words(tmp_path):
    assert C._sanitize_fts5_query("notes March 13, 2026") == '"notes" "March" "13" "2026"'
    assert C._sanitize_fts5_query("2026-03-13 July 2025") == '"2026" "03" "13" "July" "2025"'
    assert M._significant_tokens("the outage on March 13, 2026") == ["outage", "march", "2026"]
    assert list(C._relaxed_query_variants("what happened on March 13, 2026")) == [
        ("happened march 13 2026", False), ("happened", True), ("march", True),
        ("2026", True), ("13", True)]
    c = _client(tmp_path / "m.db")
    for i in range(30):
        c.set_entity("note", f"x{i}", {"t": f"server backup note {i}"})
    c.set_entity("note", "eu", {"t": "dentist on 13.03.2026 at noon"})
    c.set_entity("note", "iso", {"t": "invoice paid 2026-03-13"})
    c.set_entity("note", "file", {"t": "see budget_July2025.xlsx"})
    assert names(c.search("dentist 2026-03-13", limit=1)) == ["eu"]
    assert names(c.search_entities("dentist 2026-03-13")) == ["eu"]
    assert names(multi_record_search(c, "dentist 2026-03-13", limit=5))[0] == "eu"
    assert names(multi_record_search(c, "July 2025 budget", limit=5)) == ["file"]


def test_a_limit_above_one_pass_reads_past_rows_under_the_floor(tmp_path):
    """451 rows hold "report" (past the depth of 200: ranked order), 150 of
    them also "falcon"; the rows with "report" alone are under the floor."""
    c = _client(tmp_path / "m.db")
    c.set_state("s1", {"note": "report of the week"})
    for i in range(150):
        c.set_entity("n", f"falcon-{i:03d}", {"note": f"falcon report number {i} " + "text " * (i % 40)})
    for i in range(300):
        c.set_entity("n", f"r-{i:03d}", {"note": f"weekly report {i}"})
    for i in range(600):
        c.set_entity("z", f"z-{i:03d}", {"note": f"lunch menu {i}"})
    got = {n: names(multi_record_search(c, "falcon report", limit=n)) for n in (10, 50, 60, 200)}
    assert [len(got[n]) for n in (10, 50, 60, 200)] == [10, 50, 60, 150]
    assert all(k.startswith("falcon") for k in got[200])
    assert got[200][:60] == got[60] and got[60][:50] == got[50] and got[50][:10] == got[10]


def test_a_word_hidden_past_a_full_head_is_not_counted(tmp_path, monkeypatch):
    """Rows that hold a word only inside a masked key stay out of the refilled
    head of a one-word query: a right guess at a word of the key reads like a
    wrong one."""
    monkeypatch.setattr(M, "_PER_TOKEN_LIMIT", 20)
    right, wrong = "hjkwqpzmvt", "hjkwqpzmvx"
    c = _client(tmp_path / "m.db")
    for i in range(60):
        c.set_entity("note", f"r{i}", {"text": f"alpha bravo charlie row{i}"})
    for i in range(8):
        c.set_reference(f"victim{i}", "bot credential xox" f"b-123456789012-{right}-kkrrwwqqzz copy{i}")
    for i in range(19):
        for g in (right, wrong):
            c.set_reference(f"d{g[-1]}{i}", f"decoy {g} filler{i}")
    seen = []
    for g in (right, wrong):
        got = multi_record_search(c, g, limit=50)
        seen.append((sorted(k.replace(f"d{g[-1]}", "d") for k in names(got)), got.verdict.candidates))
    assert seen[0] == seen[1] and len(seen[0][0]) == 19
