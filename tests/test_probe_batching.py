"""Foreign-key containment probes: folded into a few statements, same answers as one per pair."""

from __future__ import annotations

import copy
import sqlite3
from dataclasses import replace

from auto_ontology_mcp import inference
from auto_ontology_mcp.config import Settings
from auto_ontology_mcp.datasources import qualified_name, quote_ident
from auto_ontology_mcp.service import OntologyService


def _qualified(table):
    return qualified_name(table.get("schema_name"), table["name"])


def _runner(svc, ds, refuse_batch=False):
    calls = []

    def run(sql):
        if refuse_batch and "UNION ALL" in sql.upper():
            calls.append("batch")
            raise RuntimeError("this dialect cannot fold the probes")
        if "COUNT(*) AS total" in sql:
            calls.append("probe")
        return svc._run(ds, sql)

    return run, calls


def _fields(candidate):
    return (candidate.containment, candidate.probe_size, candidate.matched, candidate.trimmed, candidate.reasons)


def _candidates(svc, limit=12):
    ds = svc.ds()
    tables = svc.store.tables(ds["id"])
    columns = {t["id"]: svc.store.columns(t["id"]) for t in tables}
    candidates, _ = inference.candidate_pairs(tables, columns, set())
    return ds, candidates[:limit]


def test_a_batch_answers_what_one_probe_per_candidate_answers(svc):
    ds, candidates = _candidates(svc)
    singles, batched = copy.deepcopy(candidates), copy.deepcopy(candidates)
    run, _ = _runner(svc, ds)

    for candidate in singles:
        inference.probe_containment(candidate, run=run, qualify=_qualified, quote=quote_ident)
    inference.probe_containments(batched, run=run, qualify=_qualified, quote=quote_ident)

    assert [_fields(c) for c in batched] == [_fields(c) for c in singles]
    assert any(c.probe_size for c in singles), "the demo candidates were really probed"


def test_a_batch_the_database_refuses_falls_back_to_single_probes(svc):
    ds, candidates = _candidates(svc)
    singles, batched = copy.deepcopy(candidates), copy.deepcopy(candidates)
    run, calls = _runner(svc, ds, refuse_batch=True)

    for candidate in singles:
        inference.probe_containment(candidate, run=run, qualify=_qualified, quote=quote_ident)
    inference.probe_containments(batched, run=run, qualify=_qualified, quote=quote_ident)

    assert calls.count("batch") == 1, "one folded statement was tried and refused"
    assert [_fields(c) for c in batched] == [_fields(c) for c in singles]


def test_a_trimmed_match_is_found_in_a_batch(tmp_path):
    path = tmp_path / "padded.sqlite"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE parents (code TEXT)")
    con.execute("CREATE TABLE padded (code TEXT)")
    con.execute("CREATE TABLE exact (code TEXT)")
    con.executemany("INSERT INTO parents VALUES (?)", [("C001",), ("C002",)])
    con.executemany("INSERT INTO padded VALUES (?)", [("C001 ",), ("C002",)])
    con.executemany("INSERT INTO exact VALUES (?)", [("C001",), ("C002",)])
    con.commit()
    con.close()

    def run(sql):
        with sqlite3.connect(path) as con:
            return [list(row) for row in con.execute(sql).fetchall()]

    def candidate(table):
        return inference.Candidate(
            source={"id": f"src-{table}", "name": "code", "data_type": "TEXT", "table_id": table, "pii": False,
                    "table": {"id": table, "name": table, "schema_name": None}},
            target={"id": "tgt", "name": "code", "data_type": "TEXT", "table_id": "parents", "pii": False,
                    "table": {"id": "parents", "name": "parents", "schema_name": None}},
            name_score=0.9,
            role=None,
        )

    padded, exact, single = candidate("padded"), candidate("exact"), candidate("padded")
    inference.probe_containment(single, run=run, qualify=_qualified, quote=quote_ident)
    # One batch, two branches, and only the padded candidate needs the trimmed retry.
    inference.probe_containments([padded, exact], run=run, qualify=_qualified, quote=quote_ident)

    assert (padded.containment, padded.matched, padded.trimmed) == (1.0, 2, True)
    assert "2/2 sampled distinct values exist in the target" in padded.reasons
    assert not any("1/2" in reason for reason in padded.reasons), "the pre-trim count is replaced"
    assert _fields(padded) == _fields(single)
    assert (exact.containment, exact.matched, exact.trimmed) == (1.0, 2, False)
    assert exact.reasons == ["2/2 sampled distinct values exist in the target"]


def test_batch_zero_probes_one_candidate_per_statement(svc):
    ds, candidates = _candidates(svc, limit=3)
    calls = []
    real, _ = _runner(svc, ds)

    def run(sql):
        calls.append(sql)
        return real(sql)

    inference.probe_containments(candidates, run=run, qualify=_qualified, quote=quote_ident, batch=0)

    assert len([sql for sql in calls if "COUNT(*) AS total" in sql]) >= 3
    assert all("UNION ALL" not in sql.upper() for sql in calls if "COUNT(*) AS total" in sql)


def _scan_with(tmp_path, demo_path, name, batch, monkeypatch):
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    settings = replace(Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None)
    svc = OntologyService(settings)
    seen = []
    real = svc.connections.run_readonly

    def run(ds, sql, **kw):
        if "COUNT(*) AS total" in sql:
            seen.append(sql)
        return real(ds, sql, **kw)

    svc.connections.run_readonly = run
    monkeypatch.setattr(inference, "PROBE_BATCH", batch)
    svc.add_datasource("demo", f"sqlite:///{demo_path}")
    return svc, seen


def _relationships(svc):
    return sorted(
        (r["source"], r["target"], r["status"], r["confidence"], r["role"])
        for r in svc.list_relationships(status="all")["relationships"]
    )


def test_a_folded_scan_infers_the_same_relationships_with_fewer_queries(tmp_path, demo_path, monkeypatch):
    one, single_probes = _scan_with(tmp_path, demo_path, "single", 1, monkeypatch)
    folded, folded_probes = _scan_with(tmp_path, demo_path, "folded", 25, monkeypatch)

    assert _relationships(folded) == _relationships(one)
    assert len(single_probes) > 1, "the single-probe scan really probed"
    assert len(folded_probes) < len(single_probes)
    assert all("UNION ALL" in sql.upper() for sql in folded_probes), "every probe went out folded"


def test_a_failed_batch_keeps_a_pii_error_masked(svc):
    ds, candidates = _candidates(svc, limit=2)
    candidate = candidates[0]
    candidate.source["pii"] = True
    candidate.source["table"]["pii"] = True
    secret = "SSN-123-45-6789"

    def run(sql):
        raise RuntimeError(f'near "{secret}": syntax error')

    inference.probe_containments([candidate], run=run, qualify=_qualified, quote=quote_ident)

    reasons = " ".join(candidate.reasons)
    assert "[pii]" in reasons
    assert secret not in reasons


def test_no_candidates_sends_no_statement(svc):
    calls = []
    inference.probe_containments([], run=lambda sql: calls.append(sql) or [], qualify=_qualified, quote=quote_ident)
    assert calls == []
