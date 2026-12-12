"""A foreign key whose values mostly miss is still proposed when it matches far more often than
chance (ported from Auto Ontology's semantic_fk ``_beats_chance``, #764): integers are compared with
themselves shifted by a few, text with unrelated key columns of similar length."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from auto_ontology_mcp import inference
from auto_ontology_mcp.inference import Candidate, decoy_keys, names_share_a_word, probe_chance
from auto_ontology_mcp.service import OntologyService


def _svc(settings, tmp_path: Path, rows) -> OntologyService:
    path = tmp_path / "chance.sqlite"
    con = sqlite3.connect(path)
    con.executescript(rows)
    con.commit()
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource("chance", f"sqlite:///{path}")
    return svc


def _rels(svc: OntologyService) -> dict[tuple[str, str], dict]:
    return {(r["source"], r["target"]): r for r in svc.list_relationships(status="all")["relationships"]}


def _ddl(parent_keys, child_keys) -> str:
    sql = [
        "CREATE TABLE collisions (case_id INTEGER PRIMARY KEY, county TEXT);",
        "CREATE TABLE parties (party_id INTEGER PRIMARY KEY, case_id INTEGER, age INTEGER);",
    ]
    sql += [f"INSERT INTO collisions VALUES ({k}, 'c');" for k in parent_keys]
    sql += [f"INSERT INTO parties VALUES ({i}, {k}, 30);" for i, k in enumerate(child_keys, 1)]
    return "\n".join(sql)


def test_sampled_parents_still_propose_the_join(settings, tmp_path):
    # Only 20 of 100 cases kept their collision row: 20% containment, while the same values shifted
    # by 1..5 land in no key at all. Far above chance, so the join is proposed for review.
    svc = _svc(settings, tmp_path, _ddl([10 * k for k in range(1, 21)], [10 * k for k in range(1, 101)]))
    rel = _rels(svc)[("parties.case_id", "collisions.case_id")]
    assert rel["status"] == "proposed"
    assert rel["containment"] == 0.2
    assert rel["chance"] == 0.0
    assert any("above chance" in reason for reason in rel["evidence"])


def test_dense_key_coincidence_is_dropped(settings, tmp_path):
    # A dense key 1..300 holds about 10% of sparse values up to 3000 whatever they mean; shifted
    # values hit just as often, so the low share is chance and no join is proposed.
    svc = _svc(settings, tmp_path, _ddl(range(1, 301), range(7, 3000, 7)))
    assert ("parties.case_id", "collisions.case_id") not in _rels(svc)


def test_names_must_share_a_word():
    assert names_share_a_word("case_id", "case_id", "collisions")
    assert names_share_a_word("customer_id", "id", "customers")
    assert not names_share_a_word("prod_category_id", "cust_id", "customers")
    # The check never runs a query when the names share nothing.
    cand = Candidate(
        source={"name": "prod_category_id", "data_type": "INTEGER", "table": {"name": "products"}},
        target={"name": "cust_id", "data_type": "INTEGER", "table": {"name": "customers"}},
        name_score=0.6, role=None, containment=0.2, matched=20,
    )
    assert not probe_chance(cand, run=lambda sql: (_ for _ in ()).throw(AssertionError(sql)), qualify=lambda t: t["name"], quote=lambda c: c)
    assert inference.decide(cand) is None


def _text_candidate(share: float) -> Candidate:
    return Candidate(
        source={"name": "case_code", "data_type": "TEXT", "sample_values": ["CA-0001", "CA-0002"], "table": {"id": "p", "name": "parties"}},
        target={"name": "case_code", "data_type": "TEXT", "table": {"id": "c", "name": "collisions"}},
        name_score=0.95, role=None, containment=share, matched=int(share * 100),
    )


def test_text_compared_with_unrelated_keys_of_similar_length():
    keys = [
        {"name": "case_code", "data_type": "TEXT", "sample_values": ["CA-0009"], "table": {"id": "c", "name": "collisions"}},
        {"name": "vin", "data_type": "TEXT", "sample_values": ["VN-12345"], "table": {"id": "v", "name": "vehicles"}},
        {"name": "sku", "data_type": "TEXT", "sample_values": ["SKU-0000000000001"], "table": {"id": "s", "name": "skus"}},
        {"name": "case_ref", "data_type": "TEXT", "sample_values": ["CR-0001"], "table": {"id": "r", "name": "refs"}},
        {"name": "badge_no", "data_type": "INTEGER", "sample_values": [1234567], "table": {"id": "o", "name": "officers"}},
    ]
    # The target itself, a too-long key, a key sharing 'case' and an integer key are no decoys.
    assert [k["name"] for k in decoy_keys(_text_candidate(0.2), keys)] == ["vin"]
    decoys = decoy_keys(_text_candidate(0.2), keys)
    sqls: list[str] = []

    def run(sql: str):
        sqls.append(sql)
        return [[100, 10]]  # the decoy holds 10% of the codes

    cand = _text_candidate(0.2)
    assert not probe_chance(cand, run, qualify=lambda t: t["name"], quote=lambda c: c, decoys=decoys)
    assert cand.chance == 0.1 and "vehicles" in sqls[0]
    cand = _text_candidate(0.4)
    assert probe_chance(cand, run, qualify=lambda t: t["name"], quote=lambda c: c, decoys=decoys)
    assert inference.decide(cand)[0] == "proposed"
    # No decoy to compare with: chance cannot be measured, so the candidate is not taken.
    cand = _text_candidate(0.4)
    assert not probe_chance(cand, run, qualify=lambda t: t["name"], quote=lambda c: c, decoys=[])
    assert inference.decide(cand) is None


def test_too_few_matches_never_beat_chance():
    cand = _text_candidate(0.02)  # two matched values may be typos or shared sentinels
    assert not probe_chance(cand, run=lambda sql: [[100, 0]], qualify=lambda t: t["name"], quote=lambda c: c, decoys=[{"name": "vin", "table": {"name": "vehicles"}}])


def test_shifted_probe_sql_runs():
    sql = inference.containment_sql('"parties"', '"case_id"', '"collisions"', '"case_id"', offset=-3)
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE parties (case_id INTEGER); CREATE TABLE collisions (case_id INTEGER);"
                      "INSERT INTO parties VALUES (4), (5); INSERT INTO collisions VALUES (1), (9);")
    assert con.execute(sql).fetchall() == [(2, 1)]
