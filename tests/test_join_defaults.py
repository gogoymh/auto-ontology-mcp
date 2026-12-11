"""One default join per pair of tables, declared keys first, and value probes that trim padded
keys and count membership with IN (ported from Auto Ontology's semantic_fk join defaults and
containment probe)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlglot

from auto_ontology_mcp import inference
from auto_ontology_mcp.inference import Candidate, containment_sql, default_join_choice
from auto_ontology_mcp.service import OntologyService
from auto_ontology_mcp.validation import Validator


def _svc(settings, tmp_path: Path, ddl: str) -> OntologyService:
    path = tmp_path / "joins.sqlite"
    con = sqlite3.connect(path)
    con.executescript(ddl)
    con.commit()
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource("joins", f"sqlite:///{path}")
    return svc


def _rels(svc: OntologyService) -> dict[tuple[str, str], dict]:
    return {(r["source"], r["target"]): r for r in svc.list_relationships(status="all")["relationships"]}


def _rel(source_table, source_column, target_table, origin, rid):
    return {
        "id": rid, "origin": origin, "source_table": source_table, "source_column": source_column,
        "target_table": target_table, "target_column": "id", "source_table_id": source_table, "target_table_id": target_table,
    }


def test_default_join_choice_prefers_declared_key():
    # The unqualified inferred name would win on names alone; the declared key wins anyway.
    group = [
        _rel("orders", "customer_id", "customers", "inferred", "inferred"),
        _rel("orders", "billing_customer_id", "customers", "declared", "declared"),
    ]
    assert default_join_choice(group) == "declared"
    assert default_join_choice([{**r, "origin": "inferred"} for r in group]) == "inferred"


def test_join_pair_is_unordered():
    a = _rel("orders", "customer_id", "customers", "inferred", "a")
    b = _rel("customers", "last_order_id", "orders", "inferred", "b")
    assert inference.join_pair(a) == inference.join_pair(b)


DDL = """
CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, name TEXT, last_order_id INTEGER);
CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(customer_id), total REAL);
INSERT INTO customers VALUES (1, 'a', 10), (2, 'b', 11), (3, 'c', 12);
INSERT INTO orders VALUES (10, 1, 5.0), (11, 2, 6.0), (12, 3, 7.0), (13, 1, 8.0);
"""


def test_bidirectional_pair_has_one_default_and_declared_wins(settings, tmp_path):
    svc = _svc(settings, tmp_path, DDL)
    svc.set_relationship("add", source="customers.last_order_id", target="orders.order_id")
    rels = _rels(svc)
    declared = rels[("orders.customer_id", "customers.customer_id")]
    reverse = rels[("customers.last_order_id", "orders.order_id")]
    assert declared["origin"] == "declared" and reverse["status"] == "accepted"
    # Both directions join the same two tables: exactly one default, the declared key.
    assert declared["is_default"] is True
    assert reverse["is_default"] is False
    # A reviewed default on the reverse direction moves the default off the declared key.
    svc.set_relationship("update", source="customers.last_order_id", target="orders.order_id", is_default=True)
    rels = _rels(svc)
    assert rels[("customers.last_order_id", "orders.order_id")]["is_default"] is True
    assert rels[("orders.customer_id", "customers.customer_id")]["is_default"] is False


PADDED = """
CREATE TABLE customers (customer_code TEXT PRIMARY KEY, name TEXT);
CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_code TEXT, ref TEXT, total REAL);
INSERT INTO customers VALUES ('C001', 'a'), ('C002', 'b'), ('C003', 'c');
INSERT INTO orders VALUES (1, 'C001 ', ' C002', 5.0), (2, 'C002  ', 'C003 ', 6.0), (3, ' C003', 'C001  ', 7.0);
"""


def test_trimmed_probe_finds_padded_foreign_key(settings, tmp_path):
    svc = _svc(settings, tmp_path, PADDED)
    rel = _rels(svc)[("orders.customer_code", "customers.customer_code")]
    assert rel["containment"] == 1.0
    assert rel.get("trimmed") is True
    assert any("TRIM" in reason for reason in rel["evidence"])
    # A bare join on the padded key is flagged with the TRIM it needs.
    out = svc.validate_sql(
        "SELECT c.name, SUM(o.total) FROM orders o JOIN customers c ON o.customer_code = c.customer_code GROUP BY c.name"
    )
    assert any("TRIM(orders.customer_code)" in w for w in out["warnings"]), out


def test_trimmed_probe_on_unknown_join_in_validate_sql(settings, tmp_path):
    svc = _svc(settings, tmp_path, PADDED)
    out = svc.validate_sql("SELECT c.name FROM orders o JOIN customers c ON o.ref = c.customer_code")
    assert any("whitespace trimmed" in w and "TRIM(orders.ref)" in w for w in out["warnings"]), out
    assert not any("very likely wrong" in e for e in out["errors"]), out


def test_membership_probe_uses_in_not_left_join(tmp_path):
    sql = containment_sql('"orders"', '"customer_code"', '"customers"', '"customer_code"', trim=True)
    assert "LEFT JOIN" not in sql and " IN (SELECT" in sql
    # It runs as written and transpiles to ClickHouse, where an unmatched LEFT JOIN row would
    # carry the type's default (0 or '') instead of NULL and be counted as a hit.
    con = sqlite3.connect(tmp_path / "m.sqlite")
    con.executescript(PADDED)
    assert con.execute(sql).fetchone() == (3, 3)
    plain = containment_sql('"orders"', '"customer_code"', '"customers"', '"customer_code"')
    assert con.execute(plain).fetchone() == (3, 0)
    clickhouse = sqlglot.transpile(sql, read="postgres", write="clickhouse")[0]
    assert "JOIN" not in clickhouse.upper() and " IN (" in clickhouse

    columns = [
        {"id": "a", "name": "ref", "table_name": "orders", "schema_name": None, "data_type": "TEXT"},
        {"id": "b", "name": "customer_code", "table_name": "customers", "schema_name": None, "data_type": "TEXT"},
    ]
    seen: list[str] = []

    def run(q: str):
        seen.append(q)
        return [list(r) for r in con.execute(q).fetchall()]

    v = Validator(dialect="sqlite", catalog_columns=columns, relationships=[], attributes=[], sql_attributes=[], run=run)
    assert v._containment(columns[0], columns[1]) == (1.0, True)
    assert seen and all("LEFT JOIN" not in q.upper() and " IN (" in q for q in seen)


def test_membership_probe_counts_clickhouse_style_defaults_as_misses():
    # A backend that fills unmatched join rows with defaults would answer a LEFT JOIN count with
    # every value held; the IN form asks only for membership, so the reply decides the share.
    candidate = Candidate(
        source={"name": "customer_code", "data_type": "TEXT", "table": {"name": "orders"}},
        target={"name": "customer_code", "data_type": "TEXT", "table": {"name": "customers"}},
        name_score=0.9, role=None,
    )
    calls: list[str] = []

    def run(sql: str):
        calls.append(sql)
        assert "LEFT JOIN" not in sql
        return [[4, 1]] if "TRIM" not in sql else [[4, 4]]

    inference.probe_containment(candidate, run, qualify=lambda t: t["name"], quote=lambda c: c)
    assert len(calls) == 2  # plain first, then trimmed because text values missed
    assert candidate.containment == 1.0 and candidate.trimmed
