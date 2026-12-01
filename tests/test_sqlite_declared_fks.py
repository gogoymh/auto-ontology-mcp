"""SQLite foreign keys declared without a column list, or spelled in another case, and columns
declared without a type."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import sqlalchemy as sa

from auto_ontology_mcp.service import OntologyService


def _scan(settings, tmp_path: Path, ddl: str) -> tuple[OntologyService, dict]:
    path = tmp_path / "fk.sqlite"
    con = sqlite3.connect(path)
    con.executescript(ddl)
    con.commit()
    con.close()
    svc = OntologyService(settings)
    out = svc.add_datasource("fk", f"sqlite:///{path}")
    return svc, out


def _declared(svc: OntologyService) -> set[tuple[str, str]]:
    return {
        (r["source"], r["target"])
        for r in svc.list_relationships(status="all")["relationships"]
        if r["origin"] == "declared"
    }


def _warnings(out: dict) -> list[str]:
    return [w for w in (out.get("scan") or out).get("warnings", []) if "Declared FK" in w]


def test_fk_with_omitted_columns_targets_parent_pk(settings, tmp_path, monkeypatch):
    # SQLAlchemy releases before 2.1 reflect `REFERENCES parent` as referred_columns: [].
    real = sa.engine.reflection.Inspector.get_foreign_keys

    def bare(self, *args, **kwargs):
        return [{**fk, "referred_columns": []} for fk in real(self, *args, **kwargs)]

    monkeypatch.setattr(sa.engine.reflection.Inspector, "get_foreign_keys", bare)
    svc, out = _scan(settings, tmp_path, """
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE orders (order_id INTEGER PRIMARY KEY, cust INTEGER REFERENCES customers);
        CREATE TABLE lines (line_id INTEGER PRIMARY KEY, a INTEGER, b INTEGER,
            FOREIGN KEY (a, b) REFERENCES pairs);
        CREATE TABLE pairs (x INTEGER, y INTEGER, PRIMARY KEY (x, y));
        INSERT INTO customers VALUES (1, 'a');
        INSERT INTO orders VALUES (1, 1);
    """)
    rels = _declared(svc)
    assert ("orders.cust", "customers.id") in rels
    assert ("lines.a", "pairs.x") in rels and ("lines.b", "pairs.y") in rels
    assert not _warnings(out)


def test_fk_in_another_case_matches_catalog_names(settings, tmp_path):
    svc, out = _scan(settings, tmp_path, """
        CREATE TABLE customers (id INTEGER PRIMARY KEY, full TEXT UNIQUE);
        CREATE TABLE orders (order_id INTEGER PRIMARY KEY, cname TEXT REFERENCES CUSTOMERS(Full));
        CREATE TABLE Ünits (id INTEGER PRIMARY KEY);
        CREATE TABLE stock (id INTEGER PRIMARY KEY, u INTEGER REFERENCES üNITS(id));
        INSERT INTO customers VALUES (1, 'a');
        INSERT INTO orders VALUES (1, 'a');
    """)
    rels = _declared(svc)
    assert ("orders.cname", "customers.full") in rels
    assert not [w for w in _warnings(out) if "CUSTOMERS" in w]
    # SQLite folds ASCII letters only: Ü and ü are two names, so this one still points nowhere.
    assert not any(src == "stock.u" for src, _ in rels)


def test_untyped_column_gets_storage_type_from_sample(settings, tmp_path):
    svc, _ = _scan(settings, tmp_path, """
        CREATE TABLE t (id INTEGER PRIMARY KEY, n, s, r, e);
        INSERT INTO t VALUES (1, NULL, 'x', NULL, NULL);
        INSERT INTO t VALUES (2, 7, 'y', 1.5, NULL);
    """)
    cols = {c["column"]: c for c in svc.describe_table("t")["columns"]}
    types = {name: (c.get("data_type") or c.get("type")) for name, c in cols.items()}
    assert types["n"] == "INTEGER"
    assert types["s"] == "TEXT"
    assert types["r"] == "REAL"
    assert types["e"] != "INTEGER"
