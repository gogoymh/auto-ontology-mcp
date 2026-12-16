"""A composite foreign key is one join: every column pair in the hint, and a partial join is reported."""

from __future__ import annotations

import re
import sqlite3

import pytest

from auto_ontology_mcp.service import OntologyService

DDL = """
CREATE TABLE pairs (x INTEGER, y INTEGER, PRIMARY KEY (x, y));
CREATE TABLE lines (line_id INTEGER PRIMARY KEY, a INTEGER, b INTEGER,
    FOREIGN KEY (a, b) REFERENCES pairs(x, y));
CREATE TABLE parents (id INTEGER PRIMARY KEY);
CREATE TABLE children (id INTEGER PRIMARY KEY, p INTEGER REFERENCES parents(id));
INSERT INTO pairs VALUES (1, 10), (2, 20);
INSERT INTO lines VALUES (1, 1, 10), (2, 2, 20);
INSERT INTO parents VALUES (1);
INSERT INTO children VALUES (1, 1);
"""


def _service(settings, tmp_path, name, ddl):
    path = tmp_path / f"{name}.sqlite"
    con = sqlite3.connect(path)
    con.executescript(ddl)
    con.commit()
    con.close()
    svc = OntologyService(settings)
    svc.add_datasource(name, f"sqlite:///{path}")
    return svc


def _scan(settings, tmp_path):
    return _service(settings, tmp_path, "c", DDL)


def _rels(svc):
    return {r["source"]: r for r in svc.list_relationships(status="all")["relationships"]}


def _names(row):
    return [member if isinstance(member, str) else member["name"] for member in row.get("constraints") or []]


def test_declared_composite_key_marks_both_pairs_as_one_constraint(settings, tmp_path):
    rels = _rels(_scan(settings, tmp_path))

    assert _names(rels["lines.a"]) == _names(rels["lines.b"])
    name = _names(rels["lines.a"])[0]
    assert "lines(a, b)" in name and "pairs(x, y)" in name
    # A single-column key is one constraint too, so a pair it shares with another key is named twice.
    assert _names(rels["children.p"]) == ["children(p) → parents(id)"]


def test_join_path_emits_every_column_of_the_key(settings, tmp_path):
    svc = _scan(settings, tmp_path)

    hops = svc.find_join_path("lines", "pairs")["hops"]
    assert [h["on"] for h in hops] == ["lines.a = pairs.x AND lines.b = pairs.y"]

    single = svc.find_join_path("children", "parents")["hops"]
    assert [h["on"] for h in single] == ["children.p = parents.id"]


def test_a_partial_composite_join_is_reported(settings, tmp_path):
    svc = _scan(settings, tmp_path)

    complete = "SELECT * FROM lines l JOIN pairs p ON l.a = p.x AND l.b = p.y"
    assert not any("composite" in w for w in svc.validate_sql(complete)["warnings"])

    partial = "SELECT * FROM lines l JOIN pairs p ON l.a = p.x"
    warnings = [w for w in svc.validate_sql(partial)["warnings"] if "composite" in w]
    assert warnings and "lines.b = pairs.y" in warnings[0]


def test_a_rejected_pair_silences_the_composite_warning(settings, tmp_path):
    svc = _scan(settings, tmp_path)
    svc.set_relationship("reject", source="lines.a", target="pairs.x")

    out = svc.validate_sql("SELECT * FROM lines l JOIN pairs p ON l.b = p.y")
    assert not any("composite" in w for w in out["warnings"])


def test_two_composite_keys_on_the_same_columns_stay_two_joins(settings, tmp_path):
    svc = _service(settings, tmp_path, "two", """
        CREATE TABLE pairs (x INTEGER, y INTEGER, PRIMARY KEY (x, y));
        CREATE TABLE pairs_archive (x INTEGER, y INTEGER, PRIMARY KEY (x, y));
        CREATE TABLE lines (line_id INTEGER PRIMARY KEY, a INTEGER, b INTEGER,
            FOREIGN KEY (a, b) REFERENCES pairs(x, y),
            FOREIGN KEY (a, b) REFERENCES pairs_archive(x, y));
        INSERT INTO pairs VALUES (1, 10);
        INSERT INTO pairs_archive VALUES (1, 10);
        INSERT INTO lines VALUES (1, 1, 10);
    """)

    names = {
        name for r in svc.list_relationships(status="all")["relationships"]
        if r["source"].startswith("lines") for name in _names(r)
    }
    assert len(names) == 2

    assert [h["on"] for h in svc.find_join_path("lines", "pairs")["hops"]] == [
        "lines.a = pairs.x AND lines.b = pairs.y"
    ]
    assert [h["on"] for h in svc.find_join_path("lines", "pairs_archive")["hops"]] == [
        "lines.a = pairs_archive.x AND lines.b = pairs_archive.y"
    ]

    partial = "SELECT * FROM lines l JOIN pairs_archive p ON l.a = p.x"
    warnings = [w for w in svc.validate_sql(partial)["warnings"] if "composite" in w]
    assert warnings and "lines.b = pairs_archive.y" in warnings[0]


def test_keys_sharing_a_column_are_both_kept(settings, tmp_path):
    """tenant_id is in both keys: the shared pair belongs to both and both keys are judged."""
    svc = _service(settings, tmp_path, "tenant", """
        CREATE TABLE users (tenant_id INTEGER, id INTEGER, name TEXT, PRIMARY KEY (tenant_id, id));
        CREATE TABLE orders (order_id INTEGER PRIMARY KEY, tenant_id INTEGER, buyer_id INTEGER, seller_id INTEGER,
            FOREIGN KEY (tenant_id, buyer_id) REFERENCES users(tenant_id, id),
            FOREIGN KEY (tenant_id, seller_id) REFERENCES users(tenant_id, id));
        INSERT INTO users VALUES (1,1,'a'),(1,2,'b'),(2,1,'c'),(2,2,'d');
        INSERT INTO orders VALUES (1,1,1,2),(2,2,2,1);
    """)
    rels = _rels(svc)
    assert len(_names(rels["orders.tenant_id"])) == 2
    assert len(_names(rels["orders.buyer_id"])) == 1
    assert len(_names(rels["orders.seller_id"])) == 1
    shared = set(_names(rels["orders.tenant_id"]))
    assert set(_names(rels["orders.buyer_id"])) | set(_names(rels["orders.seller_id"])) == shared

    base = "SELECT * FROM orders o JOIN users u ON "
    for complete in (
        "o.tenant_id = u.tenant_id AND o.buyer_id = u.id",
        "o.tenant_id = u.tenant_id AND o.seller_id = u.id",
    ):
        assert not any("composite" in w for w in svc.validate_sql(base + complete)["warnings"]), complete

    for half, missing in (("o.buyer_id = u.id", "orders.tenant_id = users.tenant_id"),
                          ("o.seller_id = u.id", "orders.tenant_id = users.tenant_id")):
        warnings = [w for w in svc.validate_sql(base + half)["warnings"] if "composite" in w]
        assert warnings and missing in warnings[0], (half, warnings)

    hops = svc.find_join_path("orders", "users")["hops"]
    assert len(hops) == 1
    assert hops[0]["on"] in (
        "orders.tenant_id = users.tenant_id AND orders.buyer_id = users.id",
        "orders.tenant_id = users.tenant_id AND orders.seller_id = users.id",
    )


def test_a_single_column_key_sharing_a_pair_with_a_composite_one(settings, tmp_path):
    svc = _service(settings, tmp_path, "shared", """
        CREATE TABLE p (x INTEGER, y INTEGER, PRIMARY KEY (x, y));
        CREATE TABLE a (id INTEGER PRIMARY KEY, a INTEGER REFERENCES p(x), b INTEGER,
            FOREIGN KEY (a, b) REFERENCES p(x, y));
        INSERT INTO p VALUES (1, 10);
        INSERT INTO a VALUES (1, 1, 10);
    """)
    rels = _rels(svc)
    assert len(_names(rels["a.a"])) == 2
    assert len(_names(rels["a.b"])) == 1

    # Complete for the single-column key, so the query is not warned about the composite one.
    single = svc.validate_sql("SELECT * FROM a JOIN p ON a.a = p.x")
    assert not any("composite" in w for w in single["warnings"])

    # Only the second column: the composite key is half-used and says what is missing.
    partial = svc.validate_sql("SELECT * FROM a JOIN p ON a.b = p.y")
    warnings = [w for w in partial["warnings"] if "composite" in w]
    assert warnings and "a.a = p.x" in warnings[0]


TENANT_DDL = """
    CREATE TABLE users (tenant_id INTEGER, id INTEGER, name TEXT, PRIMARY KEY (tenant_id, id));
    CREATE TABLE orders (order_id INTEGER PRIMARY KEY, tenant_id INTEGER, buyer_id INTEGER, seller_id INTEGER,
        FOREIGN KEY (tenant_id, buyer_id) REFERENCES users(tenant_id, id),
        FOREIGN KEY (tenant_id, seller_id) REFERENCES users(tenant_id, id));
    INSERT INTO users VALUES (1,1,'a'),(1,2,'b'),(2,1,'c'),(2,2,'d');
    INSERT INTO orders VALUES (1,1,1,2),(2,2,2,1);
"""


def test_roles_and_defaults_follow_the_pair_only_their_key_uses(settings, tmp_path):
    svc = _service(settings, tmp_path, "roles", TENANT_DDL)

    def entries():
        group = next(
            g for g in svc.list_relationships(status="accepted")["multi_role_joins"]
            if g["from"] == "orders" and g["to"] == "users"
        )
        return group["relationships"]

    first = entries()
    seller_line = next(line for line in first if "seller_id" in line)
    buyer_line = next(line for line in first if "buyer_id" in line)
    seller_id = re.search(r"\[([^\]]+)\]", seller_line).group(1)
    buyer_id = re.search(r"\[([^\]]+)\]", buyer_line).group(1)
    assert seller_id != buyer_id

    svc.set_relationship("update", relationship_id=seller_id, role="seller", is_default=True)

    second = entries()
    seller_line = next(line for line in second if "seller_id" in line)
    buyer_line = next(line for line in second if "buyer_id" in line)
    assert "role: seller" in seller_line and "DEFAULT" in seller_line
    assert "role: default" in buyer_line and "DEFAULT" not in buyer_line

    hop = svc.find_join_path("orders", "users")["hops"][0]
    assert hop["on"] == "orders.tenant_id = users.tenant_id AND orders.seller_id = users.id"
    assert hop["role"] == "seller"


def test_a_rejected_pair_drops_the_key_with_three_columns(settings, tmp_path):
    svc = _service(settings, tmp_path, "three", """
        CREATE TABLE p (x INTEGER, y INTEGER, z INTEGER, PRIMARY KEY (x, y, z));
        CREATE TABLE l (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, c INTEGER,
            FOREIGN KEY (a, b, c) REFERENCES p(x, y, z));
        INSERT INTO p VALUES (1,2,3);
        INSERT INTO l VALUES (1,1,2,3);
    """)
    svc.set_relationship("reject", source="l.a", target="p.x")

    out = svc.validate_sql("SELECT l.id FROM l JOIN p ON l.b = p.y")
    assert not any("composite" in w for w in out["warnings"])


def test_a_half_join_pinned_to_the_same_literal_is_complete(settings, tmp_path):
    svc = _service(settings, tmp_path, "pinned", TENANT_DDL)

    sql = ("SELECT * FROM orders o JOIN users u ON o.buyer_id = u.id "
           "WHERE o.tenant_id = 1 AND u.tenant_id = 1")
    assert [w for w in svc.validate_sql(sql)["warnings"] if "composite" in w] == []

ACCOUNT_DDL = TENANT_DDL.replace("tenant_id", "account_id")


@pytest.mark.parametrize(
    "where",
    [
        "WHERE o.tenant_id = 1 OR u.tenant_id = 1",
        "WHERE (o.tenant_id = 1 AND u.tenant_id = 1) OR o.order_id = 2",
        "WHERE o.tenant_id = 1 AND u.id IN (SELECT id FROM users WHERE tenant_id = 1)",
    ],
)
def test_a_pin_only_counts_as_a_top_level_and_condition(settings, tmp_path, where):
    svc = _service(settings, tmp_path, "unpinned", TENANT_DDL)

    sql = "SELECT * FROM orders o JOIN users u ON o.buyer_id = u.id " + where
    warnings = [w for w in svc.validate_sql(sql)["warnings"] if "composite" in w]
    assert warnings and "orders.tenant_id = users.tenant_id" in warnings[0]


def test_the_default_is_a_keys_holder_even_when_a_shared_column_sorts_first(settings, tmp_path):
    svc = _service(settings, tmp_path, "account", ACCOUNT_DDL)

    group = next(
        g for g in svc.list_relationships(status="accepted")["multi_role_joins"]
        if g["from"] == "orders" and g["to"] == "users"
    )
    entries = group["relationships"]
    defaults = [line for line in entries if "DEFAULT" in line]
    assert len(defaults) == 1
    assert "account_id, buyer_id" in defaults[0] or "account_id, seller_id" in defaults[0]

    hop = svc.find_join_path("orders", "users")["hops"][0]
    key = defaults[0].split(" (role")[0]
    columns = ", ".join(pair.split(" = ")[0].split(".")[1] for pair in hop["on"].split(" AND "))
    assert columns == key
