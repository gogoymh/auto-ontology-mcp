"""Who wrote which row while a staging is open, and how to keep the rows of everyone but the stager.

``install`` puts triggers on every base table of one store file. Each changed row leaves its key in a
journal table of the same file, so a write and its journal entry commit together, whichever method,
tool or process made it. Just before a transaction commits, ``stamp`` says whose rows they were and
keeps the values another session wrote. Outside a staging neither the triggers nor the tables exist.

``Replay`` builds the rolled-back stores aside: the snapshot plus the other sessions' rows. The caller
swaps the files in, so a failure here leaves the live stores untouched.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
from typing import Any, Iterator

from .errors import OntologyError

logger = logging.getLogger(__name__)

ONTOLOGY = "ontology"
KNOWLEDGE = "knowledge"
JOURNAL = "_aom_staging_journal"
REGISTRY = "_aom_staging_tables"
JOURNAL_TABLES = frozenset({JOURNAL, REGISTRY})
_TRIGGER = "_aom_staging_trg_"

# Rebuilt from other rows, so never journaled: the write counter, and the copy of the Terms that the
# knowledge file keeps for SQL.
MIRRORS = {"terms": "term", "term_relations": "term_relation", "term_sources": "term_source"}
_DERIVED = {ONTOLOGY: frozenset({"meta"}), KNOWLEDGE: frozenset(MIRRORS)}
# Written by reading tools too: an exclusive staging lets them pass.
LOG_TABLES = frozenset({"query_log", "changelog"})
# What a scan reads back from the database. Two sessions refreshing it is no disagreement, except in
# the columns a person decides.
_SCANNED = frozenset({"catalog_table", "catalog_column", "catalog_column_value"})
_DECIDED = frozenset({"description", "pii"})
# Columns of other tables that a scan works out again on its own.
_RECOMPUTED = frozenset({"updated_at", "cardinality"})
# References SQLite does not declare: (store, table, column) -> (store, table, column).
_SOFT_REFS = {
    (ONTOLOGY, "term_source", "source_id"): (KNOWLEDGE, "sources", "id"),
    (ONTOLOGY, "term_relation", "source_id"): (KNOWLEDGE, "sources", "id"),
    (KNOWLEDGE, "passage_terms", "term_id"): (ONTOLOGY, "term", "id"),
}
# Unique indexes over expressions, which PRAGMA index_info cannot name.
_EXPRESSION_KEYS = {"glossary": (("datasource_id", "name"),)}
_DDL = re.compile(r"\s*(CREATE|ALTER|DROP)\b", re.IGNORECASE)
_IF_NOT_EXISTS = re.compile(
    r"\s*CREATE\s+(?:UNIQUE\s+|VIRTUAL\s+)*(?:TABLE|INDEX|TRIGGER|VIEW)\s+IF\s+NOT\s+EXISTS\s+[\"`\[]?([^\s\"`\](]+)", re.IGNORECASE
)


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


class StagedConnection(sqlite3.Connection):
    """The connection of every store operation while a staging is open.

    Python runs CREATE, ALTER and DROP outside a transaction. Here they open one, so a schema change
    commits (or is refused) together with its journal entry.
    """

    wrote_schema = False

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:  # type: ignore[override]
        if _DDL.match(sql):
            named = _IF_NOT_EXISTS.match(sql)
            exists = named and super().execute("SELECT 1 FROM sqlite_master WHERE name = ?", (named[1],)).fetchone()
            if not exists:
                self.wrote_schema = True
                if not self.in_transaction:
                    super().execute("BEGIN IMMEDIATE")
        return super().execute(sql, *args)

    def executescript(self, script: str) -> sqlite3.Cursor:  # type: ignore[override]
        self.wrote_schema = True
        return super().executescript(script)


# -------------------------------------------------------------------------------- schema of one store
def base_tables(con: sqlite3.Connection, store: str) -> dict[str, tuple[list[str], list[str], str]]:
    """Journaled tables: name -> (columns, key columns, CREATE statement)."""
    rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' AND sql IS NOT NULL").fetchall()
    virtual = tuple(f"{r[0]}_" for r in rows if r[1].upper().startswith("CREATE VIRTUAL"))
    out: dict[str, tuple[list[str], list[str], str]] = {}
    for name, sql in rows:
        if (
            name.startswith("sqlite_") or name in JOURNAL_TABLES or name in _DERIVED[store]
            or sql.upper().startswith("CREATE VIRTUAL") or (virtual and name.startswith(virtual))
        ):
            continue
        info = con.execute(f"PRAGMA table_info({q(name)})").fetchall()
        keys = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])] or ["rowid"]
        out[name] = ([r[1] for r in info], keys, sql)
    return out


def installed(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (JOURNAL,)).fetchone() is not None


def _key_sql(prefix: str, keys: list[str]) -> str:
    return f"json_array({', '.join(f'{prefix}.{q(k)}' for k in keys)})"


def _add_triggers(con: sqlite3.Connection, table: str, columns: list[str], keys: list[str]) -> None:
    name, t = table, _lit(table)
    for op in ("i", "d", "u"):
        con.execute(f"DROP TRIGGER IF EXISTS {q(f'{_TRIGGER}{op}_{name}')}")
    new, old = _key_sql("new", keys), _key_sql("old", keys)
    con.execute(
        f"CREATE TRIGGER {q(f'{_TRIGGER}i_{name}')} AFTER INSERT ON {q(table)} BEGIN "
        f"INSERT INTO {JOURNAL} (tbl, key, op) VALUES ({t}, {new}, 'I'); END"
    )
    con.execute(
        f"CREATE TRIGGER {q(f'{_TRIGGER}d_{name}')} AFTER DELETE ON {q(table)} BEGIN "
        f"INSERT INTO {JOURNAL} (tbl, key, op) VALUES ({t}, {old}, 'D'); END"
    )
    changed = " || ".join(f"CASE WHEN old.{q(c)} IS NOT new.{q(c)} THEN {_lit(c + chr(10))} ELSE '' END" for c in columns)
    con.execute(
        f"CREATE TRIGGER {q(f'{_TRIGGER}u_{name}')} AFTER UPDATE ON {q(table)} "
        f"WHEN {' OR '.join(f'old.{q(c)} IS NOT new.{q(c)}' for c in columns)} BEGIN "
        f"INSERT INTO {JOURNAL} (tbl, key, op) SELECT {t}, {old}, 'D' WHERE {old} IS NOT {new}; "
        f"INSERT INTO {JOURNAL} (tbl, key, op, cols) VALUES ({t}, {new}, CASE WHEN {old} IS NOT {new} THEN 'I' ELSE 'U' END, {changed}); END"
    )


def install(con: sqlite3.Connection, store: str, new_file: bool = False) -> None:
    """Start journaling this file (in the caller's transaction).

    ``new_file``: the file did not exist at begin, so ``pending`` then journals all that is in it."""
    con.execute(
        f"CREATE TABLE {JOURNAL} (seq INTEGER PRIMARY KEY, tbl TEXT NOT NULL, key TEXT, op TEXT NOT NULL, "
        "cols TEXT, own INTEGER, batch TEXT, image TEXT)"
    )
    con.execute(f"CREATE TABLE {REGISTRY} (tbl TEXT PRIMARY KEY, cols TEXT NOT NULL)")
    if new_file:
        return
    for table, (columns, keys, _) in base_tables(con, store).items():
        _add_triggers(con, table, columns, keys)
        con.execute(f"INSERT INTO {REGISTRY} (tbl, cols) VALUES (?, ?)", (table, json.dumps(columns)))


def uninstall(con: sqlite3.Connection) -> None:
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
        if name.startswith(_TRIGGER):
            con.execute(f"DROP TRIGGER {q(name)}")
    for table in JOURNAL_TABLES:
        con.execute(f"DROP TABLE IF EXISTS {table}")


def _sync_schema(con: sqlite3.Connection, store: str) -> None:
    """Journal tables and columns that came or went since the last transaction, and cover new ones."""
    known = {t: json.loads(c) for t, c in con.execute(f"SELECT tbl, cols FROM {REGISTRY}").fetchall()}
    live = base_tables(con, store)
    for table in known.keys() - live.keys():
        con.execute(f"INSERT INTO {JOURNAL} (tbl, op) VALUES (?, 'X')", (table,))
        con.execute(f"DELETE FROM {REGISTRY} WHERE tbl = ?", (table,))
    for table, (columns, keys, _) in live.items():
        if known.get(table) == columns:
            continue
        if table in known:
            added = [c for c in columns if c not in known[table]]
            con.execute(f"INSERT INTO {JOURNAL} (tbl, op, cols) VALUES (?, 'A', ?)", (table, "\n".join(added)))
        else:
            con.execute(f"INSERT INTO {JOURNAL} (tbl, op) VALUES (?, 'C')", (table,))
            key = f"json_array({', '.join(q(k) for k in keys)})"
            con.execute(f"INSERT INTO {JOURNAL} (tbl, key, op) SELECT {_lit(table)}, {key}, 'I' FROM {q(table)}")
        _add_triggers(con, table, columns, keys)
        con.execute(f"INSERT OR REPLACE INTO {REGISTRY} (tbl, cols) VALUES (?, ?)", (table, json.dumps(columns)))


# ---------------------------------------------------------------------------------------- rows as JSON
def _pack(value: Any) -> Any:
    return {"b64": base64.b64encode(value).decode()} if isinstance(value, bytes) else value


def _unpack(value: Any) -> Any:
    return base64.b64decode(value["b64"]) if isinstance(value, dict) else value


def _where(keys: list[str]) -> str:
    return " AND ".join(f"{q(k)} IS ?" for k in keys)


def _fetch(con: sqlite3.Connection, table: str, keys: list[str], key: list[Any]) -> dict[str, Any] | None:
    cur = con.execute(f"SELECT * FROM {q(table)} WHERE {_where(keys)}", key)
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], tuple(row))) if row is not None else None


def pending(con: sqlite3.Connection, store: str, schema: bool = True) -> set[str]:
    """Tables the open transaction wrote and nobody has been named for yet."""
    if schema:
        _sync_schema(con, store)
    return {r[0] for r in con.execute(f"SELECT DISTINCT tbl FROM {JOURNAL} WHERE own IS NULL")}


def stamp(con: sqlite3.Connection, store: str, own: bool, batch: str) -> None:
    """Name the writer of the open transaction's rows, and keep the values when it is not the stager."""
    if not own:
        tables = base_tables(con, store)
        rows = con.execute(
            f"SELECT tbl, key, MAX(seq) FROM {JOURNAL} WHERE own IS NULL AND op IN ('I', 'U') GROUP BY tbl, key"
        ).fetchall()
        for table, key, seq in rows:
            if table not in tables:
                continue
            row = _fetch(con, table, tables[table][1], json.loads(key))
            if row is not None:
                image = json.dumps({c: _pack(v) for c, v in row.items()}, ensure_ascii=False)
                con.execute(f"UPDATE {JOURNAL} SET image = ? WHERE seq = ?", (image, seq))
    con.execute(f"UPDATE {JOURNAL} SET own = ?, batch = ? WHERE own IS NULL", (int(own), batch))


def counts(con: sqlite3.Connection) -> tuple[int, int]:
    """(rows other sessions wrote, transactions the stager wrote), without logs and scan results."""
    skip = ", ".join(_lit(t) for t in sorted(LOG_TABLES | _SCANNED))
    changed = "COALESCE(cols, '')"
    for c in sorted(_RECOMPUTED):
        changed = f"REPLACE({changed}, {_lit(c + chr(10))}, '')"
    foreign = con.execute(
        f"SELECT COUNT(*) FROM (SELECT DISTINCT tbl, key FROM {JOURNAL} WHERE COALESCE(own, 0) = 0 AND tbl NOT IN ({skip}) "
        f"AND NOT (op = 'U' AND {changed} = ''))"
    ).fetchone()[0]
    own = con.execute(f"SELECT COUNT(DISTINCT batch) FROM {JOURNAL} WHERE own = 1").fetchone()[0]
    return int(foreign), int(own)


# --------------------------------------------------------------------------------------------- replay
class _Side:
    """One store during a replay: its live file (locked by the caller) and the file being rebuilt."""

    def __init__(self, store: str, live: sqlite3.Connection, new: sqlite3.Connection) -> None:
        self.store, self.live, self.new = store, live, new
        self.live_tables = base_tables(live, store)
        # The snapshot was copied with the triggers in it; they must not journal the replay.
        uninstall(new)

    def tables(self) -> dict[str, tuple[list[str], list[str], str]]:
        return base_tables(self.new, self.store)


class Replay:
    """Puts other sessions' rows onto the snapshots, and lists every row it had to decide about."""

    def __init__(self, sides: dict[str, tuple[sqlite3.Connection, sqlite3.Connection]]) -> None:
        self.sides = {name: _Side(name, live, new) for name, (live, new) in sides.items()}
        self.conflicts: list[dict[str, Any]] = []
        self.kept = 0
        self.touched: dict[str, set[str]] = {name: set() for name in sides}
        self._moved: dict[tuple[str, str, Any], Any] = {}
        # References that pointed at nothing before this replay: none of its business.
        self._dangling: set[tuple[Any, ...]] = set()

    def run(self) -> None:
        self._dangling = {(s.store, *rest[:4]) for side in self.sides.values() for s, *rest in self._broken(side)}
        rows = {name: list(self._foreign(side)) for name, side in self.sides.items()}
        for name, side in self.sides.items():
            self._schema(side)
        for name, side in self.sides.items():
            self._move_reused_ids(side, rows[name])
        for name, side in self.sides.items():
            for table, key, change in rows[name]:
                self._apply(side, table, key, change)
        self._settle()
        if KNOWLEDGE in self.sides:
            self._entity_tables()
            self._settle()
        for side in self.sides.values():
            side.new.commit()

    # ---------------------------------------------------------------------------------- reading
    def _foreign(self, side: _Side) -> Iterator[tuple[str, list[Any], dict[str, Any]]]:
        """Each row another session wrote, with its net effect: op D (gone), I (whole row) or U (columns)."""
        own: dict[tuple[str, str], list[tuple[str, int]]] = {}
        for table, key, op, seq in side.live.execute(f"SELECT tbl, key, op, seq FROM {JOURNAL} WHERE own = 1 AND key IS NOT NULL"):
            own.setdefault((table, key), []).append((op, seq))
        net: dict[tuple[str, str], dict[str, Any]] = {}
        for table, key, op, cols, image, seq in side.live.execute(
            f"SELECT tbl, key, op, cols, image, seq FROM {JOURNAL} WHERE COALESCE(own, 0) = 0 AND key IS NOT NULL ORDER BY seq"
        ):
            entry = net.setdefault((table, key), {"op": op, "cols": set(), "image": None, "own": own.get((table, key), []), "seq": seq})
            entry["last"] = seq
            if op == "D":
                entry.update(op="D", image=None, cols=set())
                continue
            if op == "I" or entry["op"] == "D":
                entry["op"] = "I"
            entry["cols"] |= {c for c in (cols or "").split("\n") if c}
            if image:
                entry["image"] = {c: _unpack(v) for c, v in json.loads(image).items()}
        for (table, key), entry in net.items():
            parts = json.loads(key)
            if entry["op"] != "D" and entry["image"] is None:
                # Written by a process that could not stamp it: the live row is the best copy there is.
                if table not in side.live_tables:
                    continue
                entry["image"] = _fetch(side.live, table, side.live_tables[table][1], parts)
                if entry["image"] is None:
                    continue
            yield table, parts, entry

    def _schema(self, side: _Side) -> None:
        """Tables and columns other sessions created or dropped."""
        for table, op, cols in side.live.execute(
            f"SELECT tbl, op, cols FROM {JOURNAL} WHERE COALESCE(own, 0) = 0 AND op IN ('C', 'A', 'X') ORDER BY seq"
        ).fetchall():
            if op == "X":
                if side.live.execute(f"SELECT 1 FROM {JOURNAL} WHERE own = 1 AND tbl = ? LIMIT 1", (table,)).fetchone():
                    self._report(side, table, None, [], "another session dropped a table the staging had written to; it stays dropped")
                side.new.execute(f"DROP TABLE IF EXISTS {q(table)}")
            else:
                self._ensure_table(side, table, [c for c in (cols or "").split("\n") if c])

    def _ensure_table(self, side: _Side, table: str, columns: list[str] | None = None) -> bool:
        if table not in side.live_tables:
            return False
        have = side.tables()
        if table not in have:
            side.new.execute(side.live_tables[table][2])
            for (sql,) in side.live.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL", (table,)
            ).fetchall():
                side.new.execute(sql)
            return True
        info = {r[1]: r for r in side.live.execute(f"PRAGMA table_info({q(table)})").fetchall()}
        refs = {r[3]: r for r in side.live.execute(f"PRAGMA foreign_key_list({q(table)})").fetchall()}
        for c in columns or []:
            if c in have[table][0] or c not in info:
                continue
            _, _, ctype, notnull, default, _ = info[c]
            decl = f"{q(c)} {ctype}" + (" NOT NULL" if notnull and default is not None else "")
            decl += f" DEFAULT {default}" if default is not None else ""
            decl += f" REFERENCES {q(refs[c][2])}({q(refs[c][4] or 'id')})" if c in refs else ""
            side.new.execute(f"ALTER TABLE {q(table)} ADD COLUMN {decl}")
        return False

    # ---------------------------------------------------------------------------------- references
    def _refs(self, side: _Side, table: str) -> list[tuple[str, str, str, str, str]]:
        """(column, parent store, parent table, parent column, on delete) of every reference *table* makes."""
        out = [
            (r[3], side.store, r[2], r[4] or "id", r[6])
            for r in side.live.execute(f"PRAGMA foreign_key_list({q(table)})").fetchall()
            or side.new.execute(f"PRAGMA foreign_key_list({q(table)})").fetchall()
        ]
        soft = [(c, *to, "NO ACTION") for (s, t, c), to in _SOFT_REFS.items() if (s, t) == (side.store, table)]
        out = [r for r in out if r[0] not in {s[0] for s in soft}] + soft
        if "_superseded_by" in (side.tables().get(table) or ([],))[0]:
            out.append(("_superseded_by", side.store, table, "id", "SET NULL"))
        return out

    def _move_reused_ids(self, side: _Side, rows: list[tuple[str, list[Any], dict[str, Any]]]) -> None:
        """SQLite hands out a deleted highest id again. When the stager deleted that row, the rollback
        brings it back, so the other session's row of the same id moves to a free one."""
        tables = side.tables()
        for table, key, entry in rows:
            if entry["op"] != "I" or table not in tables or len(key) != 1 or not isinstance(key[0], int):
                continue
            if not any(op == "D" and seq < entry["seq"] for op, seq in entry["own"]):
                continue
            if _fetch(side.new, table, tables[table][1], key) is None:
                continue
            pk = q(tables[table][1][0])
            top = max(c.execute(f"SELECT COALESCE(MAX({pk}), 0) FROM {q(table)}").fetchone()[0] for c in (side.live, side.new))
            taken = [v for (s, t, _), v in self._moved.items() if (s, t) == (side.store, table)]
            fresh = max([top, *taken]) + 1
            self._moved[(side.store, table, key[0])] = fresh
            self._report(side, table, key, [], f"its id belongs to a row the rollback restored, so it is now id {fresh}", new_id=fresh)

    def _remap(self, side: _Side, table: str, row: dict[str, Any]) -> dict[str, Any]:
        if not self._moved:
            return row
        out = dict(row)
        for col, store, parent, _, _ in self._refs(side, table):
            out[col] = self._moved.get((store, parent, out.get(col)), out.get(col))
        if table == "conflicts" and "record_id" in out:
            out["record_id"] = self._moved.get((side.store, out.get("table_name"), out["record_id"]), out["record_id"])
        return out

    # ---------------------------------------------------------------------------------- writing
    def _apply(self, side: _Side, table: str, key: list[Any], entry: dict[str, Any]) -> None:
        tables = side.tables()
        op, own_ops = entry["op"], {o for o, _ in entry["own"]}
        self.touched[side.store].add(table)
        if table not in LOG_TABLES | _SCANNED and (op != "U" or entry["cols"] - _RECOMPUTED):
            self.kept += 1
        if op == "D":
            if table in tables:
                side.new.execute(f"DELETE FROM {q(table)} WHERE {_where(tables[table][1])}", key)
            if own_ops - {"D", "I"}:
                self._report(side, table, key, [], "another session deleted a row the staging changed; it stays deleted")
            return
        if table not in tables:
            if not self._ensure_table(side, table):
                return  # the table itself was dropped by the session that wrote the row
            self._report(side, table, None, [], "the staging created this table and another session saved rows in it; the table is kept")
            tables = side.tables()
        columns, keys, _ = tables[table]
        image = self._remap(side, table, entry["image"])
        moved = self._moved.get((side.store, table, key[0])) if len(key) == 1 and op == "I" else None
        if moved is not None:
            key = [moved]
            image[keys[0]] = moved
        missing = [c for c in entry["cols"] if c not in columns]
        if missing:
            self._ensure_table(side, table, missing)
            columns = side.tables()[table][0]
        before = _fetch(side.new, table, keys, key)
        if op == "U" and before is not None:
            changed = sorted(c for c in entry["cols"] if c in columns)
            self._write(side, table, keys, key, {c: image[c] for c in changed}, insert=False)
            if own_ops and set(changed) - _RECOMPUTED:
                self._report(side, table, key, changed, "both sessions changed this row; the other session's values are kept")
            return
        self._write(side, table, keys, key, {c: v for c, v in image.items() if c in columns}, insert=before is None)
        if op == "I" and any(seq > entry["seq"] for _, seq in entry["own"]):
            self._report(side, table, key, [], "the staging changed this row after another session saved it; the other session's values are kept")
        if op == "U":
            self._report(side, table, key, sorted(entry["cols"]), "the staging created this row and another session edited it; the row is kept")

    def _write(self, side: _Side, table: str, keys: list[str], key: list[Any], values: dict[str, Any], insert: bool) -> None:
        if not values:
            return
        names = list(values)
        if insert:
            if keys == ["rowid"]:
                names, values = [*names, "rowid"], {**values, "rowid": key[0]}
            sql = f"INSERT INTO {q(table)} ({', '.join(map(q, names))}) VALUES ({', '.join('?' for _ in names)})"
            params = [values[c] for c in names]
        else:
            sql = f"UPDATE {q(table)} SET {', '.join(f'{q(c)} = ?' for c in names)} WHERE {_where(keys)}"
            params = [*values.values(), *key]
        try:
            side.new.execute(sql, params)
        except sqlite3.IntegrityError:
            full = {**(_fetch(side.new, table, keys, key) or {}), **values}
            if not self._clear_twins(side, table, keys, key, full):
                raise
            side.new.execute(sql, params)

    def _clear_twins(self, side: _Side, table: str, keys: list[str], key: list[Any], row: dict[str, Any]) -> bool:
        """Remove the restored rows that hold the same unique name as *row*, pointing what used them at it."""
        groups = [
            [r[2] for r in side.new.execute(f"PRAGMA index_info({q(idx[1])})").fetchall()]
            for idx in side.new.execute(f"PRAGMA index_list({q(table)})").fetchall() if idx[2]
        ]
        groups = [g for g in groups if g and None not in g and g != keys] + [list(g) for g in _EXPRESSION_KEYS.get(table, ())]
        found = False
        for group in groups:
            if any(row.get(c) is None for c in group) and table not in _EXPRESSION_KEYS:
                continue
            twins = side.new.execute(
                f"SELECT {', '.join(map(q, keys))} FROM {q(table)} WHERE {_where(group)}", [row.get(c) for c in group]
            ).fetchall()
            for twin in (list(t) for t in twins):
                if twin == key:
                    continue
                found = True
                if len(keys) == 1:
                    self._repoint(side, table, twin[0], key[0])
                side.new.execute(f"DELETE FROM {q(table)} WHERE {_where(keys)}", twin)
                self._report(
                    side, table, key, group,
                    f"it has the same {' and '.join(group)} as a row the rollback restored (id {twin[0]}); the other session's row replaces it",
                )
        return found

    def _repoint(self, side: _Side, table: str, old: Any, new: Any) -> None:
        for other in self.sides.values():
            for child in other.tables():
                for col, store, parent, _, _ in self._refs(other, child):
                    if (store, parent) == (side.store, table):
                        other.new.execute(f"UPDATE OR IGNORE {q(child)} SET {q(col)} = ? WHERE {q(col)} IS ?", (new, old))
                        other.new.execute(f"DELETE FROM {q(child)} WHERE {q(col)} IS ?", (old,))

    # ---------------------------------------------------------------------------------- consistency
    def _settle(self) -> None:
        """Every reference of the rebuilt stores must point at a row: bring a missing parent from the live
        store, or, where another session deleted it, follow the reference's own ON DELETE rule."""
        for _ in range(50):
            broken = [b for side in self.sides.values() for b in self._broken(side)]
            if not broken:
                return
            for side, table, rowid, col, value, store, parent, parent_col, on_delete in broken:
                if parent in MIRRORS and store == KNOWLEDGE:
                    continue
                if self._bring(store, parent, parent_col, value, f"{table}.{col}"):
                    continue
                deleted = self.sides[store].live.execute(
                    f"SELECT 1 FROM {JOURNAL} WHERE tbl = ? AND key = json_array(?) AND op = 'D' AND COALESCE(own, 0) = 0 LIMIT 1",
                    (parent, value),
                ).fetchone()
                if deleted is None:  # it pointed at nothing when its session saved it
                    self._dangling.add((side.store, table, rowid, col, value))
                    continue
                if on_delete == "SET NULL" or (store != side.store and table == "term_relation"):
                    side.new.execute(f"UPDATE {q(table)} SET {q(col)} = NULL WHERE rowid = ?", (rowid,))
                    what = "its reference was cleared"
                else:
                    side.new.execute(f"DELETE FROM {q(table)} WHERE rowid = ?", (rowid,))
                    what = "the row went with it"
                self._report(side, table, [rowid], [col], f"another session deleted the {parent} it references; {what}")
        raise OntologyError("the references of the two stores could not be settled")

    def _broken(self, side: _Side) -> list[tuple[Any, ...]]:
        out: list[tuple[Any, ...]] = []
        tables = side.tables()
        for table in tables:
            for col, store, parent, parent_col, on_delete in self._refs(side, table):
                if col not in tables[table][0] or (store == KNOWLEDGE and parent in MIRRORS):
                    continue
                target = self.sides.get(store)
                if target is None:
                    continue
                known: set[Any] = set()
                if parent in target.tables():
                    known = {r[0] for r in target.new.execute(f"SELECT {q(parent_col)} FROM {q(parent)}")}
                for rowid, value in side.new.execute(f"SELECT rowid, {q(col)} FROM {q(table)} WHERE {q(col)} IS NOT NULL").fetchall():
                    if value not in known and (side.store, table, rowid, col, value) not in self._dangling:
                        out.append((side, table, rowid, col, value, store, parent, parent_col, on_delete))
        return out

    def _bring(self, store: str, table: str, column: str, value: Any, needed_by: str) -> bool:
        """Keep a row only the stager made, because another session's row needs it."""
        side = self.sides[store]
        if table not in side.live_tables:
            return False
        cur = side.live.execute(f"SELECT * FROM {q(table)} WHERE {q(column)} IS ?", (value,))
        row = cur.fetchone()
        if row is None:
            return False
        values = dict(zip([d[0] for d in cur.description], tuple(row)))
        self._ensure_table(side, table, list(values))
        keys = side.tables()[table][1]
        self._write(side, table, keys, [values.get(k) for k in keys], values, insert=True)
        self.touched[store].add(table)
        if table not in _SCANNED:
            self._report(side, table, [value], [], f"the staging created it and {needed_by} of another session needs it; it is kept")
        return True

    def _entity_tables(self) -> None:
        """A kept table needs the Term that describes it, and a kept Term the columns it lists."""
        ontology, knowledge = self.sides[ONTOLOGY], self.sides[KNOWLEDGE]
        have = {
            (json.loads(spec) or {}).get("table"): (json.loads(spec) or {})
            for (spec,) in ontology.new.execute("SELECT spec FROM term WHERE spec IS NOT NULL").fetchall()
        }
        tables = knowledge.tables()
        for tid, spec in ontology.live.execute("SELECT id, spec FROM term WHERE spec IS NOT NULL").fetchall():
            parsed = json.loads(spec) or {}
            if parsed.get("table") in tables and parsed.get("table") not in have:
                self._bring(ONTOLOGY, "term", "id", tid, f"the table {parsed['table']}")
                have[parsed["table"]] = parsed
        for table, spec in have.items():
            if not table:
                continue
            if table not in tables and table not in _DERIVED[KNOWLEDGE]:
                if self._ensure_table(knowledge, table):
                    self._report(knowledge, table, None, [], "a Term another session saved describes this table; it is kept")
                continue
            if table in tables:
                self._ensure_table(knowledge, table, [c["name"] for c in spec.get("columns") or []])

    def _report(self, side: _Side, table: str, key: list[Any] | None, columns: list[str], why: str, **extra: Any) -> None:
        if table in LOG_TABLES or (table in _SCANNED and not _DECIDED & set(columns)):
            return
        row: dict[str, Any] = {"store": side.store, "table": table}
        if key is not None:
            row["id"] = key[0] if len(key) == 1 else key
        if columns:
            row["columns"] = columns
        self.conflicts.append({**row, "kept": why, **extra})
        logger.info("staging replay: %s.%s %s: %s", side.store, table, row.get("id", ""), why)
