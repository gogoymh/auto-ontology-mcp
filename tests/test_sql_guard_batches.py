"""Read-only guard holes the parser hides: MySQL executable comments and semicolon-free batches (AOM-322).

sqlglot drops ``/*! ... */`` as a comment, yet MySQL and MariaDB run its body. It also folds the first
keyword of a second, semicolon-free statement into an alias without AS (``SELECT 1 DELETE FROM t``
reads as ``SELECT 1 AS DELETE FROM t``), while SQL Server runs the two statements one after another.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from auto_ontology_mcp import cross_source
from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.service import OntologyService
from auto_ontology_mcp.sqlcheck import SqlGuardError, guard_readonly

_EXECUTABLE_COMMENTS = [
    "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */",
    "SELECT id /*!, password */ FROM users",
    "SELECT 1 /*!50000 UNION SELECT user FROM mysql.user */",
    "SELECT id /*M!100100 , password */ FROM users",
    "SELECT id /* ' */ /*!, password */ FROM users",
    "SELECT id --1\n/*!, password */ FROM users",
]


@pytest.mark.parametrize("dialect", ["mysql", None])
@pytest.mark.parametrize("sql", _EXECUTABLE_COMMENTS)
def test_mysql_executable_comments_are_refused(sql, dialect):
    with pytest.raises(SqlGuardError, match="executable comment"):
        guard_readonly(sql, dialect)


def test_mysql_executable_comment_markers_elsewhere_pass():
    guard_readonly("SELECT '/*!' AS marker", "postgres")
    guard_readonly("SELECT /*+ MAX_EXECUTION_TIME(1000) */ id FROM users", "mysql")


_BATCHES = [
    "SELECT 1\nDELETE FROM orders",
    "SELECT 1 DELETE FROM orders COMMIT",
    "SELECT * FROM t EXEC ('DROP TABLE x')",
    "SELECT * FROM t\nSHUTDOWN",
    "SELECT * FROM t CHECKPOINT",
    "SELECT 1 FROM t COMMIT",
    "SELECT 1 TRUNCATE FROM t",
    "SELECT 1 FROM t REVERT",
    "SELECT 1 KILL",
    "SELECT * FROM t WAITFOR",
]


@pytest.mark.parametrize("dialect", ["tsql", None, "postgres"])
@pytest.mark.parametrize("sql", _BATCHES)
def test_statement_keyword_after_query_without_as_is_refused(sql, dialect):
    with pytest.raises(SqlGuardError, match="without AS"):
        guard_readonly(sql, dialect)


def test_run_sql_refuses_semicolon_free_write_batch(svc):
    before = svc.run_sql("SELECT COUNT(*) AS n FROM orders")["rows"]
    with pytest.raises(OntologyError, match="without AS"):
        svc.run_sql("SELECT 1 DELETE FROM orders")
    assert svc.run_sql("SELECT COUNT(*) AS n FROM orders")["rows"] == before == [[3200]]


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT a AS delete FROM t", None),
        ("SELECT a FROM t AS merge", None),
        ("SELECT c.commit, c.merge FROM commits c", None),
        ("SELECT commit FROM commits", None),
        ('SELECT "delete" FROM t', None),
        ('SELECT a "delete" FROM t', "postgres"),
        ("SELECT insert('a', 1, 1, 'b'), replace(x, 'a', 'b') FROM t", "mysql"),
        ("SELECT * FROM t USE INDEX (i)", "mysql"),
        ("SELECT a FROM t UNION SELECT a FROM u OPTION (MERGE UNION)", "tsql"),
        ("WITH merge AS (SELECT 1 AS x) SELECT * FROM merge", None),
        ("SELECT o.id FROM orders o JOIN items i ON i.order_id = o.id", "tsql"),
    ],
)
def test_keyword_named_columns_and_explicit_aliases_pass(sql, dialect):
    guard_readonly(sql, dialect)


def _sqlite(path: Path, script: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(script)
        con.commit()
    finally:
        con.close()


def test_cross_source_refuses_executable_comments(settings, tmp_path: Path):
    route = cross_source.Route(
        kind="cross",
        sql="SELECT s.state FROM sales_states s /*!, s.revenue */",
        original="SELECT s.state FROM sales.states s /*!, s.revenue */",
    )
    with pytest.raises(SqlGuardError, match="executable comment"):
        cross_source._guard_cross_route(route, [])

    sales, goals = tmp_path / "sales.sqlite", tmp_path / "goals.sqlite"
    _sqlite(sales, "CREATE TABLE states (state TEXT PRIMARY KEY, revenue INTEGER); INSERT INTO states VALUES ('CA', 10);")
    _sqlite(goals, "CREATE TABLE goals (state TEXT PRIMARY KEY, goal INTEGER); INSERT INTO goals VALUES ('CA', 100);")
    svc = OntologyService(settings)
    svc.add_datasource("sales", f"sqlite:///{sales}")
    svc.add_datasource("goals", f"sqlite:///{goals}")
    sql = "SELECT s.state /*!, g.goal */ FROM sales.states s JOIN goals.goals g ON g.state = s.state"
    with pytest.raises(OntologyError, match="executable comment"):
        svc.run_sql(sql, datasource="sales")
