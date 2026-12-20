"""SQL that runs and answers wrongly: the benchmark's runner, its baseline, and the checks' edges."""

from __future__ import annotations

import importlib.util
import json
import logging
import re
import sys
from pathlib import Path

import pytest
import sqlglot

from auto_ontology_mcp import pitfalls

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("sql_pitfalls", ROOT / "benchmarks" / "sql_pitfalls.py")
bench = importlib.util.module_from_spec(_spec)
sys.modules["sql_pitfalls"] = bench
_spec.loader.exec_module(bench)
SETS = json.loads(bench.ITEMS_PATH.read_text(encoding="utf-8"))["sets"]


@pytest.mark.parametrize(("name", "least"), [
    ("dev", 1.0), ("holdout", 1.0), ("blind", 0.8), ("blind2", 0.7), ("blind3", 0.8), ("blind4", 0.7),
    ("blind5", 0.88),
    ("blind6", 1.0),
    ("blind7", 0.75),
])
def test_the_baseline_holds_without_a_false_alarm(name, least):
    report = bench.run_set(name, SETS[name])
    assert report.broken == [] and report.false_alarms == []
    assert report.recall >= least, report.missed


@pytest.mark.parametrize("name", ["blind5", "blind6", "blind7"])
def test_a_blind_set_never_falls_below_its_first_contact(name):
    first = SETS[name]["first_contact"]
    report = bench.run_set(name, SETS[name])
    assert first["false_alarms"] == 0 and report.false_alarms == []
    assert report.caught >= first["caught"], report.missed


def test_the_sets_are_as_large_as_promised():
    assert len(SETS["dev"]["pairs"]) == 33 and len(SETS["holdout"]["pairs"]) >= 20
    assert sum(len(s["clean"]) for s in SETS.values()) >= 40
    assert SETS["dev"]["database"] != SETS["holdout"]["database"]
    assert len(SETS["blind"]["pairs"]) >= 17 and len(SETS["blind2"]["pairs"]) >= 15
    assert len(SETS["blind3"]["pairs"]) >= 20 and len(SETS["blind4"]["pairs"]) >= 20
    assert len(SETS["blind5"]["pairs"]) >= 15 and SETS["blind5"]["first_contact"]["pairs"] >= 15
    assert len(SETS["blind6"]["pairs"]) >= 6 and SETS["blind6"]["first_contact"]["pairs"] >= 6
    assert SETS["blind6"]["first_contact"]["false_alarms"] == 0
    blind7 = SETS["blind7"]
    assert len(blind7["pairs"]) >= 15 and len(blind7["clean"]) >= 15
    assert blind7["first_contact"]["pairs"] >= 15 and blind7["first_contact"]["commit"]
    assert set(bench.SETS) == set(SETS)


def test_no_blind_item_is_written_into_the_source():
    """A check that names a blind item, or matches its SQL, knows the item and not the mistake."""
    source = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.py"))
    leaks = []
    for name in ("blind", "blind2", "blind3", "blind4", "blind5", "blind6", "blind7"):
        for pair in SETS[name]["pairs"]:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(pair['id'])}(?![A-Za-z0-9_])", source):
                leaks.append(f"{name} id {pair['id']}")
            leaks += [f"{name} {pair['id']} {side} SQL" for side in ("wrong", "right") if pair[side] in source]
        leaks += [f"{name} clean {c['id']} SQL" for c in SETS[name]["clean"] if c["sql"] in source]
    assert leaks == []


def test_the_runner_fails_on_equal_results_low_recall_and_false_alarms(tmp_path, capsys):
    same = "SELECT COUNT(*) FROM orders"
    pair = {"id": "equal", "kind": "x", "question": "How many orders?", "wrong": same, "right": same}
    missed = {**pair, "id": "missed", "wrong": "SELECT COUNT(*) - 1 FROM orders"}
    flagged = {"id": "flagged", "question": "How many orders?", "sql": "SELECT COUNT(*) FROM orders WHERE status = NULL"}

    def run(pairs, clean, *options):
        path = tmp_path / "items.json"
        path.write_text(json.dumps({"sets": {"dev": {"database": "demo", "pairs": pairs, "clean": clean}}}), encoding="utf-8")
        return bench.main(["--set", "dev", "--items", str(path), *options]), capsys.readouterr()

    code, out = run([pair], [])
    assert code == 1 and "same result" in out.out
    assert run([missed], [])[0] == 0  # thresholds are opt-in
    code, out = run([missed], [], "--min-recall", "0.5")
    assert code == 1 and "missed: missed" in out.out and "recall" in out.err
    code, out = run([], [flagged], "--max-false-positives", "0")
    assert code == 1 and "false alarm" in out.err
    assert run([], [flagged], "--max-mean-ms", "0.0001")[0] == 1


def test_a_wrong_query_gets_one_message_per_mistake_with_a_fix(svc):
    result = svc.validate_sql("SELECT COUNT(*) FROM orders WHERE status = NULL")
    found = result["errors"] + result["warnings"]
    assert len(found) == 1 and "IS NULL" in found[0]


def _check(sql, dialect, question=""):
    tree = sqlglot.parse_one(sql, read=dialect)
    return pitfalls.check(pitfalls.Query(tree, dialect, lambda *_: None, question))


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "duckdb", "oracle", "tsql", "snowflake", "bigquery"])
def test_checks_run_on_every_dialect_without_a_profile(dialect, caplog):
    with caplog.at_level(logging.WARNING):
        errors, _ = _check("SELECT a FROM t WHERE a = NULL", dialect)
        assert errors
        assert _check("SELECT a, SUM(b) FROM t WHERE a = 1 OR a = 2 GROUP BY a", dialect) == ([], [])
    assert "failed" not in caplog.text


def test_logs_name_the_kind_and_not_the_literal(svc, caplog):
    with caplog.at_level(logging.INFO, logger="auto_ontology_mcp"):
        svc.validate_sql("SELECT COUNT(*) FROM orders WHERE status = 'Top-Secret' AND status = 'Other'")
    assert re.search(r"sql pitfalls found: .*contradiction", caplog.text)
    assert "Top-Secret" not in caplog.text


def test_ci_runs_the_benchmark_with_thresholds():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for name in bench.SETS:  # each set its own gate: one overfit score cannot hide in a combined run
        assert re.search(rf"sql_pitfalls.py --set {name} .*--min-recall .*--max-false-positives 0", ci), name


def test_ci_keeps_the_blind5_recall_floor():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert re.search(
        r"^\s*run: uv run python benchmarks/sql_pitfalls\.py --set blind5 "
        r"--min-recall 0\.88 --max-false-positives 0 --max-mean-ms 50$",
        ci,
        re.MULTILINE,
    )


CLINIC_SCHEMA = """
CREATE TABLE regions (region_id INTEGER PRIMARY KEY, region_name TEXT NOT NULL, parent_region_id INTEGER REFERENCES regions(region_id));
CREATE TABLE clinics (clinic_id INTEGER PRIMARY KEY, clinic_name TEXT NOT NULL, region_id INTEGER NOT NULL REFERENCES regions(region_id));
CREATE TABLE visits (
    visit_id INTEGER PRIMARY KEY, clinic_id INTEGER NOT NULL REFERENCES clinics(clinic_id), visited_at TEXT NOT NULL,
    outcome TEXT NOT NULL, score INTEGER
);
CREATE TABLE bills (
    bill_id INTEGER PRIMARY KEY, visit_id INTEGER NOT NULL REFERENCES visits(visit_id), units INTEGER NOT NULL,
    rate REAL NOT NULL, total REAL NOT NULL
);
"""


@pytest.fixture()
def clinic(settings, tmp_path):
    """A schema no benchmark item uses: the checks must know the mistakes, not the items."""
    import random
    import sqlite3

    from auto_ontology_mcp.service import OntologyService

    rng = random.Random(5)
    path = tmp_path / "clinic.sqlite"
    con = sqlite3.connect(path)
    con.executescript(CLINIC_SCHEMA)
    con.executemany("INSERT INTO regions VALUES (?,?,?)", [(1, "North", None), (2, "South", None), (3, "Harbor", 1), (4, "Hills", 1), (5, "Bay", 2)])
    con.executemany("INSERT INTO clinics VALUES (?,?,?)", [(i, f"Clinic {i}", rng.choice([3, 4, 5])) for i in range(1, 13)])
    visits, bills = [], []
    for i in range(1, 401):
        visits.append((i, rng.randint(1, 12), f"2024-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d} {rng.randint(0, 23):02d}:15:00",
                       rng.choice(["Completed", "Completed", "Missed", "Cancelled"]), rng.randint(1, 5) if rng.random() < 0.6 else None))
        units, rate = rng.randint(1, 6), rng.choice([20.0, 35.5, 50.0])
        bills.append((i, i, units, rate, units * rate))
    con.executemany("INSERT INTO visits VALUES (?,?,?,?,?)", visits)
    con.executemany("INSERT INTO bills VALUES (?,?,?,?,?)", bills)
    con.commit()
    con.close()
    service = OntologyService(settings)
    service.add_datasource("clinic", f"sqlite:///{path}")
    return service


@pytest.mark.parametrize(("question", "sql", "fix"), [
    ("Visits in March", "SELECT COUNT(*) FROM visits WHERE strftime('%m', visited_at) = 3", "'03'"),
    ("Visits in March 2024", "SELECT COUNT(*) FROM visits WHERE visited_at BETWEEN '2024-03-01' AND '2024-03-31'", "< '2024-04-01'"),
    ("Clinics in the North region", "SELECT COUNT(*) FROM clinics WHERE region_id = 1", "WITH RECURSIVE"),
    ("Billed amount", "SELECT SUM(total * units) FROM bills", "as it is"),
    ("Average score of completed visits", "SELECT AVG(score) FROM visits", "outcome = 'Completed'"),
    ("Average score", "SELECT AVG(COALESCE(score, 0)) FROM visits", "AVG(visits.score)"),
    ("Visit label", "SELECT clinic_name || ' / ' || score FROM visits JOIN clinics USING (clinic_id)", "COALESCE"),
    ("How many clinics had visits?", "SELECT COUNT(clinic_id) FROM visits", "COUNT(DISTINCT"),
])
def test_new_checks_catch_their_mistake_on_an_unseen_schema(clinic, question, sql, fix):
    result = clinic.validate_sql(sql, datasource="clinic", question=question)
    found = result["errors"] + result["warnings"]
    assert any(fix in message for message in found), found


@pytest.mark.parametrize(("question", "sql"), [
    ("Visits in March", "SELECT COUNT(*) FROM visits WHERE strftime('%m', visited_at) = '03'"),
    ("Visits in March 2024", "SELECT COUNT(*) FROM visits WHERE visited_at >= '2024-03-01' AND visited_at < '2024-04-01'"),
    ("Clinics in the Harbor region", "SELECT COUNT(*) FROM clinics WHERE region_id = 3"),
    ("Billed amount", "SELECT SUM(total) FROM bills"),
    ("Billed amount, recomputed", "SELECT SUM(units * rate) FROM bills"),
    ("Average score of completed visits", "SELECT AVG(score) FROM visits WHERE outcome = 'Completed'"),
    ("Visits per clinic", "SELECT v.clinic_id, c.clinic_name, COUNT(*) FROM visits v JOIN clinics c ON c.clinic_id = v.clinic_id GROUP BY v.clinic_id"),
    ("How many visits?", "SELECT COUNT(visit_id) FROM visits"),
])
def test_new_checks_stay_silent_on_right_sql_of_an_unseen_schema(clinic, question, sql):
    result = clinic.validate_sql(sql, datasource="clinic", question=question)
    assert result["errors"] + result["warnings"] == []
