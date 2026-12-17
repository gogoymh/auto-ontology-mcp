"""Declared partition keys of tables, read once per scan.

A large partitioned table answers fast only when a query filters on its partition key, and the
catalog did not say which columns those are. The idea comes from NVIDIA Auto Ontology #964, which
reads Databricks partition columns; this reads what PostgreSQL, MySQL/MariaDB and Oracle declare.

PostgreSQL also lists every partition as a table of its own (``orders_2024_01`` beside ``orders``).
Those are the same rows as their parent, so the scan folds them into it instead of cataloguing,
profiling and joining near-copies.

The keys are a hint: a backend without partitions, or a read that fails, reports ``None`` and the
scan keeps what it stored before. An empty list means "read, and not partitioned".
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

Key = tuple[str, str]  # (schema, table) as the database spells them


@dataclass
class Partitions:
    """keys: partitioned table -> key parts (a column name, or an expression's SQL).
    children: each partition listed as a table -> the table it belongs to."""

    keys: dict[Key, list[str]] = field(default_factory=dict)
    children: dict[Key, Key] = field(default_factory=dict)


Runner = Callable[[str], list[list[Any]]]


def _literals(names: Iterable[str]) -> str:
    return ", ".join("'" + n.replace("'", "''") + "'" for n in names)


def key_parts(text: str | None, dialect: str) -> list[str]:
    """The parts of a partition key expression list: a plain column by name, anything else as SQL.

    ``"`a`,`b`"`` -> ``["a", "b"]``; ``"YEAR(`created_at`)"`` stays one expression.
    """
    if not text or not text.strip():
        return []
    try:
        select = sqlglot.parse_one(f"SELECT {text}", read=dialect)
    except Exception:  # noqa: BLE001 - an unusual key is still worth showing as written
        return [text.strip()]
    parts = []
    for node in getattr(select, "expressions", None) or []:
        parts.append(node.name if isinstance(node, exp.Column) else node.sql(dialect=dialect))
    return parts or [text.strip()]


def _postgres(run: Runner, schemas: list[str]) -> Partitions:
    where = f"WHERE n.nspname IN ({_literals(schemas)})"
    found = Partitions()
    for schema, table, columns, exprs in run(
        "SELECT n.nspname, c.relname, "
        "ARRAY(SELECT a.attname::text FROM unnest(p.partattrs::int2[]) WITH ORDINALITY AS k(attnum, ord) "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum ORDER BY k.ord), "
        "pg_get_expr(p.partexprs, p.partrelid) "
        "FROM pg_partitioned_table p JOIN pg_class c ON c.oid = p.partrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace {where}"
    ):
        found.keys[schema, table] = [*(columns or []), *key_parts(exprs, "postgres")]
    for schema, table, parent_schema, parent in run(
        "SELECT n.nspname, c.relname, pn.nspname, pc.relname FROM pg_inherits i "
        "JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_class pc ON pc.oid = i.inhparent JOIN pg_namespace pn ON pn.oid = pc.relnamespace "
        f"{where} AND c.relispartition"
    ):
        found.children[schema, table] = (parent_schema, parent)
    # A partition that is itself partitioned belongs to the top table, not to a middle level.
    for child, parent in found.children.items():
        while parent in found.children:
            parent = found.children[parent]
        found.children[child] = parent
    return found


def _mysql(run: Runner, schemas: list[str]) -> Partitions:
    found = Partitions()
    for schema, table, expression in run(
        "SELECT DISTINCT TABLE_SCHEMA, TABLE_NAME, PARTITION_EXPRESSION FROM information_schema.PARTITIONS "
        f"WHERE PARTITION_NAME IS NOT NULL AND TABLE_SCHEMA IN ({_literals(schemas)})"
    ):
        found.keys[schema, table] = key_parts(expression, "mysql")
    return found


def _oracle(run: Runner, schemas: list[str]) -> Partitions:
    found = Partitions()
    for owner, table, column in run(
        "SELECT OWNER, NAME, COLUMN_NAME FROM ALL_PART_KEY_COLUMNS "
        f"WHERE OBJECT_TYPE = 'TABLE' AND OWNER IN ({_literals(schemas)}) ORDER BY OWNER, NAME, COLUMN_POSITION"
    ):
        found.keys.setdefault((owner, table), []).append(column)
    return found


_READERS: dict[str, Callable[[Runner, list[str]], Partitions]] = {
    "postgresql": _postgres,
    "mysql": _mysql,
    "mariadb": _mysql,
    "oracle": _oracle,
}


def read(backend: str, run: Runner, schemas: list[str]) -> Partitions | None:
    """The partition keys and partitions of *schemas*, or None when *backend* declares none or the
    read failed (the scan then keeps what it stored)."""
    reader = _READERS.get(backend)
    if reader is None or not schemas:
        return None
    try:
        found = reader(run, schemas)
    except Exception as exc:  # noqa: BLE001 - a hint must not stop the scan
        logger.warning("Partition keys not read (%s): %s; keeping what is stored", backend, type(exc).__name__)
        return None
    logger.info(
        "Partition keys read (%s): %d partitioned table(s), %d partition(s) folded into them",
        backend, len(found.keys), len(found.children),
    )
    return found


def note(parts: list[str]) -> str:
    """What a query writer needs to know about a partitioned table."""
    return (
        f"Partitioned by {', '.join(parts)}: a filter on it reads only the matching partitions. "
        "Add one only when the question limits these values; never invent a filter or guess a value."
    )
