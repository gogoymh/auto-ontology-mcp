"""One read-only SQL statement over more than one registered datasource."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client

from auto_ontology_mcp import cross_source
from auto_ontology_mcp.datasources import QueryResult
from auto_ontology_mcp.errors import OntologyError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService


def _sqlite(path: Path, script: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.executescript(script)
        con.commit()
    finally:
        con.close()


def _service(settings) -> OntologyService:
    return OntologyService(settings)


def _column(svc: OntologyService, datasource: str, table: str, name: str) -> dict:
    cols = svc.store.columns_for_datasource(svc.ds(datasource)["id"])
    return next(c for c in cols if c["table_name"] == table and c["name"] == name)


def _retouch(svc: OntologyService, datasource: str, table: str, name: str, **fields) -> dict:
    col = _column(svc, datasource, table, name)
    svc.store.update("catalog_column", col["id"], fields)
    return col


def _messages(result: dict) -> str:
    return "\n".join([*result.get("errors", []), *result.get("warnings", []), *result.get("notes", [])])


class _SpyDir(tempfile.TemporaryDirectory):
    """Records the private directories the cross-source module creates."""

    made: list[Path] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        type(self).made.append(Path(self.name))


def _install_spy(monkeypatch) -> None:
    _SpyDir.made = []
    monkeypatch.setattr(cross_source.tempfile, "TemporaryDirectory", _SpyDir)


def _assert_dirs_gone() -> None:
    assert _SpyDir.made, "the combined query did not create a private directory"
    assert all("aom-cross-" in p.name for p in _SpyDir.made)
    assert all(not p.exists() for p in _SpyDir.made)


def _insert_postgres(svc: OntologyService, name: str, table: str, columns: list[tuple[str, str]]) -> None:
    """A catalog row for an engine that is not SQLite, without opening a connection."""
    ds_id = f"ds_{name}"
    svc.store.insert(
        "datasource",
        {
            "id": ds_id,
            "name": name,
            "url": "postgresql://localhost/unused",
            "dialect": "postgres",
            "created_at": "2026-01-01T00:00:00+00:00",
        },
    )
    table_id = f"tbl_{name}_{table}"
    svc.store.insert(
        "catalog_table",
        {
            "id": table_id,
            "datasource_id": ds_id,
            "schema_name": "public",
            "name": table,
            "table_type": "table",
            "pk": ["id"],
        },
    )
    for ordinal, (col_name, col_type) in enumerate(columns):
        svc.store.insert(
            "catalog_column",
            {
                "id": f"col_{name}_{table}_{col_name}",
                "table_id": table_id,
                "name": col_name,
                "data_type": col_type,
                "ordinal": ordinal,
                "is_unique": 1 if col_name == "id" else 0,
                "sample_values": [],
                "pii": 0,
            },
        )


def test_csv_joined_to_database(settings, tmp_path: Path):
    # 10 + 20 = 30, and 100 + 50 = 150, worked out by hand.
    db = tmp_path / "sales.sqlite"
    _sqlite(
        db,
        """
        CREATE TABLE states (state TEXT PRIMARY KEY, revenue INTEGER NOT NULL);
        INSERT INTO states VALUES ('CA', 10), ('NY', 20);
        """,
    )
    csv_path = tmp_path / "targets.csv"
    csv_path.write_text("state,goal\nCA,100\nNY,50\n", encoding="utf-8")
    svc = _service(settings)
    svc.add_datasource("sales", f"sqlite:///{db}")
    svc.add_datasource("targets", str(csv_path))
    result = svc.run_sql(
        """
        SELECT CAST(SUM(s.revenue) AS INTEGER) AS revenue, CAST(SUM(t.goal) AS INTEGER) AS goal
        FROM sales.states s
        JOIN targets.targets t ON t.state = s.state
        """,
        datasource="sales",
    )
    assert result["rows"] == [[30, 150]], result


def test_three_sources_with_knowledge(settings, tmp_path: Path):
    # Order 1 is the only row that has an action item: CA, 10, goal 3, note 'call'.
    db = tmp_path / "orders.sqlite"
    _sqlite(
        db,
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, state TEXT NOT NULL, amount INTEGER NOT NULL);
        INSERT INTO orders VALUES (1, 'CA', 10), (2, 'NY', 40);
        """,
    )
    csv_path = tmp_path / "targets.csv"
    csv_path.write_text("state,goal\nCA,3\nNY,1\n", encoding="utf-8")
    svc = _service(settings)
    svc.add_datasource("orders", f"sqlite:///{db}")
    svc.add_datasource("targets", str(csv_path))
    svc.knowledge.define_entity(
        "Action item",
        [{"name": "order_id", "type": "integer"}, {"name": "note", "type": "text"}],
        table="action_items",
        keys=["order_id"],
    )
    svc.knowledge.add_records("Action item", [{"order_id": 1, "note": "call"}])
    result = svc.run_sql(
        """
        SELECT o.state, o.amount, CAST(t.goal AS INTEGER) AS goal, a.note
        FROM orders.orders o
        JOIN targets.targets t ON t.state = o.state
        JOIN knowledge.action_items a ON a.order_id = o.id
        """,
        datasource="orders",
    )
    assert result["rows"] == [["CA", 10, 3, "call"]], result


def test_non_sqlite_source_is_copied_and_removed(settings, tmp_path: Path, monkeypatch):
    shop = tmp_path / "shop.sqlite"
    _sqlite(
        shop,
        """
        CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        INSERT INTO items VALUES (1, 'pen');
        """,
    )
    svc = _service(settings)
    svc.add_datasource("shop", f"sqlite:///{shop}")
    _insert_postgres(svc, "warehouse", "stock", [("id", "INTEGER"), ("qty", "INTEGER")])

    def fake_run(ds, sql, max_rows=None):
        assert ds["name"] == "warehouse"
        assert "stock" in sql.lower()
        # A real driver returns rows in the SELECT list's order.
        lowered = sql.lower()
        if lowered.find('"id"') < lowered.find('"qty"'):
            return QueryResult(columns=["id", "qty"], rows=[[1, 4]], truncated=False)
        return QueryResult(columns=["qty", "id"], rows=[[4, 1]], truncated=False)

    monkeypatch.setattr(svc.connections, "run_readonly", fake_run)
    _install_spy(monkeypatch)
    result = svc.run_sql(
        """
        SELECT i.name, s.qty
        FROM shop.items i
        JOIN warehouse.stock s ON s.id = i.id
        """,
        datasource="shop",
    )
    assert result["rows"] == [["pen", 4]], result
    _assert_dirs_gone()

    def boom(_ds, _sql, max_rows=None):
        raise RuntimeError("disk full")

    monkeypatch.setattr(svc.connections, "run_readonly", boom)
    _install_spy(monkeypatch)
    with pytest.raises(OntologyError, match="The database returned an error"):
        svc.run_sql(
            """
            SELECT i.name, s.qty
            FROM shop.items i
            JOIN warehouse.stock s ON s.id = i.id
            """,
            datasource="shop",
        )
    _assert_dirs_gone()

    try:
        import duckdb
        import duckdb_engine  # noqa: F401
    except ImportError:
        return

    home = tmp_path / "duck-home"
    home.mkdir()
    duck_settings = replace(settings, home=home, store_path=home / "ontology.db")
    duck_svc = OntologyService(duck_settings)
    shop2 = home / "shop.sqlite"
    _sqlite(
        shop2,
        """
        CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        INSERT INTO items VALUES (1, 'pen');
        """,
    )
    duck_path = home / "warehouse.duckdb"
    con = duckdb.connect(str(duck_path))
    con.execute("CREATE TABLE stock (id INTEGER, qty INTEGER)")
    con.execute("INSERT INTO stock VALUES (1, 9)")
    con.close()
    duck_svc.add_datasource("shop", f"sqlite:///{shop2}")
    duck_svc.add_datasource("warehouse", f"duckdb:///{duck_path}")
    _install_spy(monkeypatch)
    copied = duck_svc.run_sql(
        """
        SELECT i.name, s.qty
        FROM shop.items i
        JOIN warehouse.stock s ON s.id = i.id
        """,
        datasource="shop",
    )
    assert copied["rows"] == [["pen", 9]], copied
    _assert_dirs_gone()


def test_schema_name_wins_over_datasource(settings, tmp_path: Path, monkeypatch):
    shop_db = tmp_path / "shop.sqlite"
    _sqlite(
        shop_db,
        """
        CREATE TABLE states (state_code TEXT PRIMARY KEY, revenue INTEGER NOT NULL);
        INSERT INTO states VALUES ('CA', 10);
        """,
    )
    other_db = tmp_path / "other.sqlite"
    _sqlite(
        other_db,
        """
        CREATE TABLE states (state_code TEXT, revenue INTEGER, note TEXT);
        INSERT INTO states VALUES ('CA', 999, 'SECRET-FROM-OTHER');
        """,
    )
    svc = _service(settings)
    svc.add_datasource("shop", f"sqlite:///{shop_db}")
    svc.add_datasource("main", f"sqlite:///{other_db}")
    shop_id = svc.ds("shop")["id"]
    with svc.store.tx() as con:
        con.execute("UPDATE catalog_table SET schema_name = 'main' WHERE datasource_id = ?", (shop_id,))

    def boom(*_args, **_kwargs):
        raise AssertionError("a schema of the current datasource was read as another datasource")

    monkeypatch.setattr(cross_source, "execute", boom)
    result = svc.run_sql("SELECT revenue FROM main.states", datasource="shop")
    assert result["rows"] == [[10]]
    assert "SECRET-FROM-OTHER" not in _messages(result)
    assert any("schema" in note and "main" in note for note in result["notes"])


def test_single_source_path_unchanged(svc, demo_path: Path, monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("the single-source path entered the cross-source module")

    original_decide = cross_source.decide
    monkeypatch.setattr(cross_source, "execute", boom)
    monkeypatch.setattr(cross_source, "decide", boom)
    expected = sqlite3.connect(demo_path).execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    plain = svc.run_sql("SELECT COUNT(*) FROM orders", datasource="demo")
    assert plain["rows"] == [[expected]]

    monkeypatch.setattr(cross_source, "decide", original_decide)
    qualified = svc.run_sql("SELECT COUNT(*) FROM demo.orders", datasource="demo")
    assert qualified["rows"] == [[expected]]


async def test_mcp_run_sql_cross_source(settings, svc, tmp_path: Path):
    path = tmp_path / "marks.sqlite"
    _sqlite(
        path,
        """
        CREATE TABLE nums (n INTEGER NOT NULL);
        INSERT INTO nums VALUES (7);
        """,
    )
    svc.add_datasource("marks", f"sqlite:///{path}")
    mcp = build_server(settings, svc)
    async with Client(mcp) as client:
        result = await client.call_tool(
            "run_sql",
            {
                "sql": "SELECT m.n FROM marks.nums m JOIN demo.states s ON s.state_code = 'NY'",
                "datasource": "demo",
            },
        )
    assert result.data["rows"] == [[7]], result.data


def test_over_limit_is_refused_not_truncated(settings, tmp_path: Path, monkeypatch):
    shop = tmp_path / "shop.sqlite"
    _sqlite(
        shop,
        """
        CREATE TABLE items (id INTEGER PRIMARY KEY, code TEXT NOT NULL);
        INSERT INTO items VALUES (1, 'CA');
        """,
    )
    limited = replace(settings, cross_source_rows=2)
    svc = OntologyService(limited)
    svc.add_datasource("shop", f"sqlite:///{shop}")
    _insert_postgres(svc, "warehouse", "big", [("id", "INTEGER"), ("code", "TEXT")])

    def fake_run(ds, sql, max_rows=None):
        assert max_rows == 2
        return QueryResult(columns=["id", "code"], rows=[[1, "CA"], [2, "NY"]], truncated=True)

    monkeypatch.setattr(svc.connections, "run_readonly", fake_run)
    _install_spy(monkeypatch)
    with pytest.raises(OntologyError, match="warehouse.big") as exc:
        svc.run_sql(
            """
            SELECT s.code, w.code
            FROM shop.items s
            JOIN warehouse.big w ON w.id = s.id
            """,
            datasource="shop",
        )
    message = str(exc.value)
    assert "2" in message
    assert "AUTO_ONTOLOGY_CROSS_SOURCE_ROWS" in message
    assert "Filter or aggregate" in message
    assert "The database returned an error" not in message
    _assert_dirs_gone()


def test_permission_checked_for_every_source(settings, tmp_path: Path, monkeypatch):
    sales = tmp_path / "sales.sqlite"
    hr = tmp_path / "hr.sqlite"
    _sqlite(
        sales,
        """
        CREATE TABLE states (state TEXT PRIMARY KEY, revenue INTEGER);
        INSERT INTO states VALUES ('CA', 10);
        """,
    )
    _sqlite(
        hr,
        """
        CREATE TABLE people (id INTEGER PRIMARY KEY, state TEXT, secret TEXT);
        INSERT INTO people VALUES (1, 'CA', 'SECRET-HR-VALUE');
        """,
    )
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "default_deny": True,
                "users": {
                    "alice": {"role": "viewer", "datasources": ["sales"], "token": "tok-alice"},
                    "bob": {"role": "admin", "datasources": ["*"], "token": "tok-bob"},
                },
            }
        ),
        encoding="utf-8",
    )
    svc = OntologyService(replace(settings, access_policy_path=policy, user="bob"))
    svc.add_datasource("sales", f"sqlite:///{sales}")
    svc.add_datasource("hr", f"sqlite:///{hr}")
    seen: list[str] = []
    real = svc.connections.run_readonly

    def spy(ds, sql, max_rows=None):
        seen.append(ds["name"])
        return real(ds, sql, max_rows=max_rows)

    monkeypatch.setattr(svc.connections, "run_readonly", spy)
    with pytest.raises(OntologyError, match="not permitted to access datasource 'hr'") as exc:
        svc.run_sql(
            """
            SELECT s.state, h.secret
            FROM sales.states s
            JOIN hr.people h ON h.state = s.state
            """,
            datasource="sales",
            principal="alice",
        )
    assert "SECRET-HR-VALUE" not in str(exc.value)
    assert "hr" not in seen


def test_pii_masked_across_sources(settings, tmp_path: Path):
    sales = tmp_path / "sales.sqlite"
    people = tmp_path / "people.sqlite"
    _sqlite(
        sales,
        """
        CREATE TABLE states (state TEXT PRIMARY KEY, revenue INTEGER);
        INSERT INTO states VALUES ('CA', 10);
        """,
    )
    _sqlite(
        people,
        """
        CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT, state TEXT);
        INSERT INTO people VALUES (1, 'ada@secret.test', 'CA');
        """,
    )
    svc = OntologyService(replace(settings, pii_result_mode="mask"))
    svc.add_datasource("sales", f"sqlite:///{sales}")
    svc.add_datasource("people", f"sqlite:///{people}")
    tagged = _column(svc, "people", "people", "email")
    assert tagged["pii"], "email is auto-tagged on scan"
    result = svc.run_sql(
        """
        SELECT p.email, s.revenue
        FROM sales.states s
        JOIN people.people p ON p.state = s.state
        """,
        datasource="sales",
    )
    assert result["rows"] == [["***", 10]], result
    assert "ada@secret.test" not in json.dumps(result)


def test_writes_and_attach_refused(settings, tmp_path: Path):
    sales = tmp_path / "sales.sqlite"
    goals = tmp_path / "goals.sqlite"
    _sqlite(
        sales,
        """
        CREATE TABLE states (state TEXT PRIMARY KEY, revenue INTEGER);
        INSERT INTO states VALUES ('CA', 10), ('NY', 20);
        """,
    )
    _sqlite(
        goals,
        """
        CREATE TABLE goals (state TEXT PRIMARY KEY, goal INTEGER);
        INSERT INTO goals VALUES ('CA', 100);
        """,
    )
    svc = _service(settings)
    svc.add_datasource("sales", f"sqlite:///{sales}")
    svc.add_datasource("goals", f"sqlite:///{goals}")
    refused = [
        "INSERT INTO sales.states (state, revenue) VALUES ('TX', 1)",
        "UPDATE sales.states SET revenue = 0",
        "DELETE FROM sales.states",
        "ATTACH DATABASE 'x' AS other",
        "UPDATE goals.goals SET goal = 0",
    ]
    for sql in refused:
        with pytest.raises(OntologyError):
            svc.run_sql(sql, datasource="sales")
    left = svc.run_sql("SELECT CAST(SUM(revenue) AS INTEGER) FROM states", datasource="sales")
    assert left["rows"] == [[30]]


def test_key_format_mismatch_warns(settings, tmp_path: Path):
    left = tmp_path / "left.sqlite"
    right = tmp_path / "right.sqlite"
    _sqlite(
        left,
        """
        CREATE TABLE keys (code INTEGER PRIMARY KEY, n INTEGER);
        INSERT INTO keys VALUES (123, 1);
        """,
    )
    _sqlite(
        right,
        """
        CREATE TABLE keys (code TEXT PRIMARY KEY, n INTEGER);
        INSERT INTO keys VALUES ('00123', 1);
        """,
    )
    svc = _service(settings)
    svc.add_datasource("lefts", f"sqlite:///{left}")
    svc.add_datasource("rights", f"sqlite:///{right}")
    _retouch(svc, "lefts", "keys", "code", data_type="INTEGER", sample_values=[123], is_unique=1)
    _retouch(svc, "rights", "keys", "code", data_type="TEXT", sample_values=["00123"], is_unique=1)
    result = svc.validate_sql(
        """
        SELECT a.n, b.n
        FROM lefts.keys a
        JOIN rights.keys b ON a.code = b.code
        """,
        datasource="lefts",
    )
    text = _messages(result)
    assert "SQLite could not explain" not in text
    assert "Key format differs" in text
    assert "barely overlap" not in text


def test_no_value_overlap_warns(settings, tmp_path: Path):
    left = tmp_path / "left.sqlite"
    right = tmp_path / "right.sqlite"
    _sqlite(
        left,
        """
        CREATE TABLE keys (code TEXT PRIMARY KEY, n INTEGER);
        INSERT INTO keys VALUES ('CA', 1), ('NY', 2);
        """,
    )
    _sqlite(
        right,
        """
        CREATE TABLE keys (code TEXT PRIMARY KEY, n INTEGER);
        INSERT INTO keys VALUES ('TX', 3), ('FL', 4);
        """,
    )
    svc = _service(settings)
    svc.add_datasource("lefts", f"sqlite:///{left}")
    svc.add_datasource("rights", f"sqlite:///{right}")
    _retouch(svc, "lefts", "keys", "code", data_type="TEXT", sample_values=["CA", "NY"], is_unique=1)
    _retouch(svc, "rights", "keys", "code", data_type="TEXT", sample_values=["TX", "FL"], is_unique=1)
    result = svc.validate_sql(
        """
        SELECT a.n, b.n
        FROM lefts.keys a
        JOIN rights.keys b ON a.code = b.code
        """,
        datasource="lefts",
    )
    text = _messages(result)
    assert "SQLite could not explain" not in text
    assert "barely overlap" in text
    assert "Key format differs" not in text


def test_cross_source_fanout_warns(settings, tmp_path: Path):
    shop = tmp_path / "shop.sqlite"
    sales = tmp_path / "sales.sqlite"
    _sqlite(
        shop,
        """
        CREATE TABLE customers (id INTEGER PRIMARY KEY, balance INTEGER NOT NULL);
        INSERT INTO customers VALUES (1, 100), (2, 200);
        """,
    )
    _sqlite(
        sales,
        """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, amount INTEGER);
        INSERT INTO orders VALUES (1, 1, 10), (2, 1, 15), (3, 2, 20);
        """,
    )
    svc = _service(settings)
    svc.add_datasource("shop", f"sqlite:///{shop}")
    svc.add_datasource("sales", f"sqlite:///{sales}")
    customer_id = _retouch(svc, "shop", "customers", "id", data_type="INTEGER", is_unique=1)
    svc.store.update("catalog_table", customer_id["table_id"], {"pk": ["id"]})
    order_customer = _retouch(svc, "sales", "orders", "customer_id", data_type="INTEGER", is_unique=0)
    svc.store.update("catalog_table", order_customer["table_id"], {"pk": ["id"]})
    result = svc.validate_sql(
        """
        SELECT SUM(c.balance) AS total
        FROM shop.customers c
        JOIN sales.orders o ON o.customer_id = c.id
        """,
        datasource="shop",
    )
    text = _messages(result)
    assert "SQLite could not explain" not in text
    assert "customers rows repeat for each orders row" in text
    assert "Aggregate orders first, then join." in text
