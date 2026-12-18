"""Staging: a snapshot to fall back to while an AI writes mappings, records and schema on its own.

begin copies the ontology store and the knowledge store aside (SQLite's online backup, so a write in
flight is never half copied) and starts a journal of changed rows in both files (see journal.py). The
AI then writes through the usual tools. Writes of other sessions are refused when exclusive=True, and
otherwise kept: the journal knows which rows are theirs, whichever tool wrote them.

verify runs the golden queries (row counts, expected values with tolerance, duplicate rates, and
ledger reconciliation) against the staged state and compares the number of disputed facts with the
one at begin (0 new disputes allowed when policy='report'). commit drops the snapshot; rollback
builds the snapshot plus the other sessions' rows aside, swaps it in, reports every row both sides
had changed, and rebuilds the FTS and vector indexes.

Only the two SQLite stores are snapshotted: originals copied into the Obsidian vault and registered
external databases are outside the staging snapshot (reported in recovery_scope).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from . import journal
from .datasources import short_error
from .errors import OntologyError
from .knowledge import q
from .sqlcheck import SqlGuardError, first_statement, guard_readonly, guard_sources
from .store import new_id, now

if TYPE_CHECKING:  # pragma: no cover
    from .service import OntologyService

logger = logging.getLogger(__name__)

STATE = "state.json"
STORE_COPY = "ontology.db"
KNOWLEDGE_COPY = "knowledge.sqlite"
PRE_ROLLBACK = "pre_rollback"
LOCK_FILE = ".store.lock"
# A rise in disputed facts above this many (or half the count at begin, if more) fails verify.
DISPUTED_RISE_FLOOR = 5


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@contextmanager
def file_lock(lock_path: Path, timeout_s: float = 30.0) -> Iterator[None]:
    """Cross-process exclusive advisory file lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise OntologyError(f"Timed out waiting for store lock ({lock_path.name}).")
                    time.sleep(0.02)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _copy(src: Path, dst: Path) -> None:
    """Copy one SQLite file with the online backup API: consistent even while another writer runs."""
    with sqlite3.connect(src, timeout=30) as a, sqlite3.connect(dst, timeout=30) as b:
        a.backup(b)
    a.close()
    b.close()


def _drop(path: Path) -> None:
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        p.unlink(missing_ok=True)


def _as_number(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val)
        except ValueError:
            return None
    return None


def _values_match(actual: Any, expected: Any, tolerance: float | None, rel_tolerance: float | None) -> bool:
    a_num = _as_number(actual)
    e_num = _as_number(expected)
    if a_num is not None and e_num is not None:
        diff = abs(a_num - e_num)
        abs_tol = float(tolerance) if tolerance is not None else 0.0
        rel_tol = abs(e_num) * float(rel_tolerance) if rel_tolerance is not None else 0.0
        return diff <= max(abs_tol, rel_tol)
    return actual == expected


class Staging:
    def __init__(self, svc: "OntologyService") -> None:
        self.svc = svc
        self.store = svc.store
        self.dir = svc.settings.store_path.parent / "staging"
        self.lock_path = svc.settings.store_path.parent / LOCK_FILE
        self._state_path = str(self.dir / STATE)
        self.store.gate = self

    @contextmanager
    def _process_lock(self) -> Iterator[None]:
        with self.store._lock, file_lock(self.lock_path):
            yield

    # ------------------------------------------------------------ who writes
    def open(self) -> bool:
        """Whether a staging is open: one file check, all that a store operation pays outside a staging."""
        return os.path.exists(self._state_path)

    @staticmethod
    def _authenticated() -> str | None:
        """The user the HTTP transport authenticated for this call."""
        from .security import REQUEST_PRINCIPAL  # noqa: PLC0415 (circular import)

        return REQUEST_PRINCIPAL.get()

    def _is_stager(self, state: dict[str, Any]) -> bool:
        """Whether this call belongs to the session that opened the staging.

        HTTP clients share one process and session_id, so the authenticated user tells them apart. The
        owner label is only a name someone typed: it never stands in for an authenticated user.
        """
        user = self._authenticated()
        if user is not None or state.get("authenticated"):
            return bool(state.get("authenticated")) and user == state.get("principal")
        if getattr(self.svc, "session_id", None) == state.get("session_id"):
            return True
        who = getattr(self.svc, "principal", None)
        return who is not None and who == state.get("owner")

    def _locked_by_other(self, state: dict[str, Any] | None) -> bool:
        return bool(state and state.get("exclusive") and _pid_alive(state.get("pid")) and not self._is_stager(state))

    @staticmethod
    def _refuse(state: dict[str, Any]) -> OntologyError:
        return OntologyError(
            f"Store is exclusively locked by staging {state['id']} (owner={state.get('owner')}, pid={state.get('pid')}). "
            "Nothing was saved; try again after it commits or rolls back."
        )

    def check_write_access(self) -> None:
        """Refuse early, before files or rows are touched, when another session staged exclusively."""
        if self.open():
            state = self._state()
            if self._locked_by_other(state):
                raise self._refuse(state)  # type: ignore[arg-type]

    def before_commit(self, con: sqlite3.Connection, store: str) -> None:
        """The gate of every write transaction of both stores: refuse it, or record whose rows it wrote."""
        state = self._state()
        if state is None:
            return
        if not journal.installed(con):
            if store == journal.ONTOLOGY or state["knowledge"]:
                return  # rolled back or committed while this transaction was waiting
            # The knowledge store did not exist at begin: everything in it belongs to its writers.
            journal.install(con, store, new_file=True)
        tables = journal.pending(con, store)
        if not tables:
            return
        if tables - journal.LOG_TABLES and self._locked_by_other(state):
            logger.info("Staging %s: refused a write to %s from another session", state["id"], ", ".join(sorted(tables)))
            raise self._refuse(state)
        journal.stamp(con, store, self._is_stager(state), new_id("w"))

    def _can_manage(self, state: dict[str, Any], owner: str | None = None, recover: bool = False) -> bool:
        if recover or not _pid_alive(state.get("pid")):
            return True
        if self._authenticated() is not None or state.get("authenticated"):
            return self._is_stager(state)
        if state.get("owner") is not None:
            who = owner or getattr(self.svc, "principal", None)
            if who is not None and who != state.get("principal"):
                return who == state.get("owner")
            return who is not None or getattr(self.svc, "session_id", None) == state.get("session_id")
        # No explicit owner set: allow same session or same-PID restart (backwards compatible).
        return getattr(self.svc, "session_id", None) == state.get("session_id") or os.getpid() == state.get("pid")

    def _assert_can_manage(self, state: dict[str, Any], owner: str | None = None, recover: bool = False) -> None:
        if not self._can_manage(state, owner=owner, recover=recover):
            raise OntologyError(
                f"Staging {state['id']} is owned by {state.get('owner') or state.get('session_id')} "
                f"(pid {state.get('pid')}); pass the matching owner or wait until it finishes."
            )

    def _paths(self) -> dict[str, Path]:
        return {journal.ONTOLOGY: self.store.path, journal.KNOWLEDGE: self.svc.knowledge.path}

    def _journal_all(self, action: str) -> None:
        """install or uninstall the journal, or name the writes nobody was named for, in both live files."""
        for store, path in self._paths().items():
            if not path.exists():
                continue
            with closing(sqlite3.connect(path, timeout=30, isolation_level=None)) as con:
                con.execute("BEGIN IMMEDIATE")
                if action == "install":
                    journal.uninstall(con)  # leftovers of a staging that crashed, or of a restored copy
                    journal.install(con, store)
                elif action == "uninstall":
                    journal.uninstall(con)
                elif journal.installed(con):
                    journal.pending(con, store)
                    journal.stamp(con, store, False, new_id("w"))
                con.execute("COMMIT")

    # ------------------------------------------------------------ golden queries
    def save_golden_query(
        self,
        name: str,
        sql: str | None = None,
        expect_rows: int | None = None,
        min_rows: int | None = None,
        max_rows: int | None = None,
        datasource: str | None = None,
        delete: bool = False,
        expected_values: dict[str, Any] | list[dict[str, Any]] | None = None,
        tolerance: float | None = None,
        rel_tolerance: float | None = None,
        max_duplicate_rate: float | None = None,
        duplicate_key_columns: list[str] | None = None,
        ledger_sql: str | None = None,
        reconcile_column: str | None = None,
        reconcile_tolerance: float | None = None,
    ) -> dict[str, Any]:
        ds = self.svc.ds(datasource)
        label = " ".join((name or "").split())
        if not label:
            raise OntologyError("Give the golden query a name, e.g. 'revenue by month'.")
        prev = self.store.one("SELECT * FROM golden_query WHERE datasource_id = ? AND name = ?", (ds["id"], label))
        if delete:
            if not prev:
                raise OntologyError(f"No golden query named {label!r} in {ds['name']}.")
            with self.store.tx() as con:
                con.execute("DELETE FROM golden_query WHERE id = ?", (prev["id"],))
                self.store.log("golden_query", prev["id"], "delete", {"name": label}, con)
            logger.info("Deleted golden query %r of %s", label, ds["name"])
            return {"deleted": label, "golden_queries": self._count(ds)}
        if not (sql or "").strip():
            raise OntologyError("sql is required: a read-only SELECT whose result should hold after every change.")
        for bound, value in (("expect_rows", expect_rows), ("min_rows", min_rows), ("max_rows", max_rows)):
            if value is not None and value < 0:
                raise OntologyError(f"{bound} must be 0 or more.")
        if min_rows is not None and max_rows is not None and min_rows > max_rows:
            raise OntologyError(f"min_rows {min_rows} is above max_rows {max_rows}.")
        if tolerance is not None and tolerance < 0:
            raise OntologyError("tolerance must be 0 or more.")
        if rel_tolerance is not None and rel_tolerance < 0:
            raise OntologyError("rel_tolerance must be 0 or more.")
        if max_duplicate_rate is not None and not (0.0 <= max_duplicate_rate <= 1.0):
            raise OntologyError("max_duplicate_rate must be between 0 and 1.")
        if reconcile_tolerance is not None and reconcile_tolerance < 0:
            raise OntologyError("reconcile_tolerance must be 0 or more.")
        dialect = self.svc.dialect(ds)
        try:
            guard_readonly(sql, dialect)
            if ledger_sql:
                guard_readonly(ledger_sql, dialect)
        except SqlGuardError as exc:
            raise OntologyError(str(exc)) from exc

        assertions: dict[str, Any] = {}
        if expected_values is not None:
            assertions["expected_values"] = expected_values
        if tolerance is not None:
            assertions["tolerance"] = float(tolerance)
        if rel_tolerance is not None:
            assertions["rel_tolerance"] = float(rel_tolerance)
        if max_duplicate_rate is not None:
            assertions["max_duplicate_rate"] = float(max_duplicate_rate)
        if duplicate_key_columns is not None:
            assertions["duplicate_key_columns"] = list(duplicate_key_columns)
        if ledger_sql is not None:
            assertions["ledger_sql"] = ledger_sql.strip()
        if reconcile_column is not None:
            assertions["reconcile_column"] = reconcile_column
        if reconcile_tolerance is not None:
            assertions["reconcile_tolerance"] = float(reconcile_tolerance)

        values: dict[str, Any] = {
            "sql": sql.strip(),
            "expect_rows": expect_rows,
            "min_rows": min_rows,
            "max_rows": max_rows,
            "assertions": assertions or None,
        }
        with self.store.tx() as con:
            if prev:
                self.store.update("golden_query", prev["id"], values, con)
                gid = prev["id"]
            else:
                gid = new_id("gq")
                self.store.insert(
                    "golden_query",
                    {"id": gid, "datasource_id": ds["id"], "name": label, **values, "created_at": now()},
                    con,
                )
            self.store.log("golden_query", gid, "upsert", {"name": label}, con)
        logger.info("Saved golden query %r of %s", label, ds["name"])
        saved_out = {"id": gid, "name": label, "sql": values["sql"], "expect_rows": expect_rows, "min_rows": min_rows, "max_rows": max_rows}
        if assertions:
            saved_out["assertions"] = assertions
        return {"saved": saved_out, "golden_queries": self._count(ds)}

    def _count(self, ds: dict[str, Any]) -> int:
        return int(self.store.scalar("SELECT COUNT(*) FROM golden_query WHERE datasource_id = ?", (ds["id"],)) or 0)

    def run_golden(self, names: list[str] | None = None) -> list[dict[str, Any]]:
        """Run every golden query (or a selected subset by name); each result says whether it held and why."""
        out = []
        name_set = {n.casefold() for n in names} if names else None
        for g in self.store.all(
            "SELECT g.*, d.name AS datasource FROM golden_query g JOIN datasource d ON d.id = g.datasource_id ORDER BY d.name, g.name"
        ):
            if name_set is not None and g["name"].casefold() not in name_set:
                continue
            out.append(self._run_one(g))
        return out

    def _run_one(self, g: dict[str, Any]) -> dict[str, Any]:
        res: dict[str, Any] = {"name": g["name"], "datasource": g["datasource"], "passed": False}
        assertions = g.get("assertions") if isinstance(g.get("assertions"), dict) else {}
        bounds = [v for v in (g.get("expect_rows"), g.get("min_rows"), g.get("max_rows")) if v is not None]
        cap = max(bounds, default=0) + 1  # enough rows to tell every bound apart, never the whole table
        if assertions.get("max_duplicate_rate") is not None:
            cap = max(cap, self.svc.settings.max_rows)
        elif isinstance(assertions.get("expected_values"), list):
            cap = max(cap, len(assertions["expected_values"]) + 1)
        elif assertions.get("expected_values") is not None or assertions.get("ledger_sql"):
            cap = max(cap, 2)
        try:
            ds = self.svc.ds(g["datasource"])
            if self.svc.knowledge.is_knowledge(ds):
                self.svc.knowledge.index.sync()
            dialect = self.svc.dialect(ds)
            tree = guard_readonly(g["sql"], dialect)
            guard_sources(tree, self.svc._catalog_tables(ds))
            result = self.svc.connections.run_readonly(ds, first_statement(g["sql"], dialect), max_rows=cap)
        except (SqlGuardError, OntologyError) as exc:
            res["error"] = str(exc)
            return res
        except Exception as exc:  # noqa: BLE001 - any database error fails the query, not verify
            res["error"] = short_error(exc)
            return res
        n = len(result.rows)
        res["rows"] = f"{n}+" if result.truncated else n
        problems: list[str] = []
        if g.get("expect_rows") is not None and (result.truncated or n != g["expect_rows"]):
            problems.append(f"expected {g['expect_rows']} rows, got {res['rows']}")
        if g.get("min_rows") is not None and n < g["min_rows"] and not result.truncated:
            problems.append(f"expected at least {g['min_rows']} rows, got {n}")
        if g.get("max_rows") is not None and (result.truncated or n > g["max_rows"]):
            problems.append(f"expected at most {g['max_rows']} rows, got {res['rows']}")

        # Extended assertions: expected_values + tolerance / rel_tolerance
        expected_vals = assertions.get("expected_values")
        if expected_vals is not None:
            tol = assertions.get("tolerance")
            rel_tol = assertions.get("rel_tolerance")
            cols = result.columns
            col_idx = {c: i for i, c in enumerate(cols)}
            expected_list = expected_vals if isinstance(expected_vals, list) else [expected_vals]
            if n < len(expected_list):
                problems.append(f"expected at least {len(expected_list)} row(s) for value check, got {n}")
            else:
                for row_i, exp_row in enumerate(expected_list):
                    if not isinstance(exp_row, dict):
                        continue
                    actual_row = result.rows[row_i]
                    for col_name, exp_val in exp_row.items():
                        if col_name not in col_idx:
                            problems.append(f"expected column {col_name!r} missing from result {cols}")
                            continue
                        act_val = actual_row[col_idx[col_name]]
                        if not _values_match(act_val, exp_val, tol, rel_tol):
                            problems.append(
                                f"value mismatch on row {row_i} column {col_name!r}: expected {exp_val!r} "
                                f"(tol={tol or 0}, rel={rel_tol or 0}), got {act_val!r}"
                            )

        # Duplicate rate assertion
        max_dup = assertions.get("max_duplicate_rate")
        if max_dup is not None and n > 0:
            key_cols = assertions.get("duplicate_key_columns")
            cols = result.columns
            if key_cols:
                missing = [c for c in key_cols if c not in cols]
                if missing:
                    problems.append(f"duplicate_key_columns missing from result: {missing}")
                else:
                    idxs = [cols.index(c) for c in key_cols]
                    keys = [tuple(r[i] for i in idxs) for r in result.rows]
                    dup_rate = (len(keys) - len(set(keys))) / len(keys)
                    res["duplicate_rate"] = round(dup_rate, 6)
                    if dup_rate > float(max_dup) + 1e-12:
                        problems.append(f"duplicate rate {dup_rate:.4f} exceeds max_duplicate_rate {float(max_dup):.4f}")
            else:
                keys = [tuple(r) for r in result.rows]
                dup_rate = (len(keys) - len(set(keys))) / len(keys)
                res["duplicate_rate"] = round(dup_rate, 6)
                if dup_rate > float(max_dup) + 1e-12:
                    problems.append(f"duplicate rate {dup_rate:.4f} exceeds max_duplicate_rate {float(max_dup):.4f}")

        # Ledger reconciliation assertion
        ledger_sql = assertions.get("ledger_sql")
        if ledger_sql:
            try:
                ltree = guard_readonly(ledger_sql, dialect)
                guard_sources(ltree, self.svc._catalog_tables(ds))
                lres = self.svc.connections.run_readonly(ds, first_statement(ledger_sql, dialect), max_rows=2)
                if not result.rows or not lres.rows:
                    problems.append("ledger reconciliation failed: query or ledger returned no rows")
                else:
                    rcol = assertions.get("reconcile_column")
                    if rcol:
                        q_idx = result.columns.index(rcol) if rcol in result.columns else 0
                        l_idx = lres.columns.index(rcol) if rcol in lres.columns else 0
                    else:
                        q_idx, l_idx = 0, 0
                    q_val = result.rows[0][q_idx]
                    l_val = lres.rows[0][l_idx]
                    rtol = assertions.get("reconcile_tolerance", 0.0)
                    res["reconciliation"] = {"query_value": q_val, "ledger_value": l_val}
                    if not _values_match(q_val, l_val, rtol, None):
                        problems.append(
                            f"ledger mismatch: query returned {q_val!r} vs ledger {l_val!r} (tol={rtol})"
                        )
            except Exception as exc:  # noqa: BLE001
                problems.append(f"ledger query failed: {short_error(exc)}")

        if problems:
            res["error"] = "; ".join(problems)
        else:
            res["passed"] = True
        return res

    # ------------------------------------------------------------------- state
    def _state(self) -> dict[str, Any] | None:
        path = self.dir / STATE
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _save_state(self, state: dict[str, Any]) -> None:
        tmp = self.dir / f"{STATE}.tmp"
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.dir / STATE)

    def _active(self) -> dict[str, Any]:
        state = self._state()
        if state is None:
            raise OntologyError("No staging is open. Call stage_changes(action='begin') before the changes.")
        return state

    def disputed(self) -> int:
        """Disputed facts in every store: knowledge records and typed relations between Terms."""
        n = int(self.store.scalar("SELECT COUNT(*) FROM term_relation WHERE status = 'disputed'") or 0)
        k = self.svc.knowledge
        ds = k.ds(create=False)
        if ds is None or not k.path.exists():
            return n
        tables = k.fact_tables(ds)
        with k._write() as con:
            for table, status_col in tables.items():
                if table == "term_relations":
                    continue  # mirrors ontology.db's term_relation, already counted above
                try:
                    n += con.execute(f"SELECT COUNT(*) FROM {q(table)} WHERE {q(status_col)} = 'disputed'").fetchone()[0]
                except sqlite3.OperationalError:
                    continue  # a table the changes dropped: its records are no longer disputed
        return n

    # ----------------------------------------------------------------- actions
    def begin(
        self,
        label: str | None = None,
        *,
        owner: str | None = None,
        exclusive: bool = False,
    ) -> dict[str, Any]:
        with self._process_lock():
            existing = self._state()
            if existing is not None:
                alive = _pid_alive(existing.get("pid"))
                if alive:
                    raise OntologyError(
                        f"Staging {existing['id']} is already open since {existing['started_at']} "
                        f"(owner={existing.get('owner') or existing.get('session_id')}, pid={existing.get('pid')}); "
                        "verify, commit or roll it back first."
                    )
                raise OntologyError(
                    f"Staging {existing['id']} was left open by dead process {existing.get('pid')}; "
                    "call stage_changes(action='recover') or rollback(recover=True) first."
                )
            shutil.rmtree(self.dir, ignore_errors=True)  # leftovers of a begin that crashed before its state was written
            self.dir.mkdir(parents=True)
            kpath = self.svc.knowledge.path
            user = self._authenticated()
            principal = user or getattr(self.svc, "principal", None)
            golden = self.run_golden()
            disputed = self.disputed()
            # The journal starts before the copy: a row in both is put back unchanged, a row in neither is lost.
            self._journal_all("install")
            _copy(self.store.path, self.dir / STORE_COPY)
            if kpath.exists():
                _copy(kpath, self.dir / KNOWLEDGE_COPY)
            state = {
                "id": new_id("stg"),
                "label": label,
                "started_at": now(),
                "knowledge": (self.dir / KNOWLEDGE_COPY).exists(),
                "revision": self.store.revision(),
                "disputed": disputed,
                "owner": owner or principal,
                "principal": principal,
                "authenticated": user is not None,
                "session_id": getattr(self.svc, "session_id", None),
                "pid": os.getpid(),
                "exclusive": bool(exclusive),
            }
            state["golden_failing_at_begin"] = [g["name"] for g in golden if not g["passed"]]
            self._save_state(state)
            if not state["knowledge"] and kpath.exists():  # another session created it meanwhile
                self._journal_all("install")
                _copy(kpath, self.dir / KNOWLEDGE_COPY)
                state["knowledge"] = True
                self._save_state(state)
            self._journal_all("stamp")  # writes that committed before the state file showed
        logger.info("Staging %s began (%s): %d golden queries, %d disputed", state["id"], label or "no label", len(golden), state["disputed"])
        out: dict[str, Any] = {
            "staging": state["id"],
            "started_at": state["started_at"],
            "owner": state["owner"] or state["session_id"],
            "pid": state["pid"],
            "exclusive": state["exclusive"],
            "sessions": self._sessions_note(state),
            "golden_queries": len(golden),
            "disputed": state["disputed"],
            "recovery_scope": {
                "snapshotted": ["ontology.db", *(["knowledge.sqlite"] if state["knowledge"] else [])],
                "rebuilt_on_rollback": ["fts_index", "vector_index"],
                "not_in_snapshot": ["vault_originals", "registered_databases"],
            },
            "next_step": "Apply the changes, then stage_changes(action='finish') to verify and commit or roll back.",
        }
        if state["golden_failing_at_begin"]:
            out["warning"] = f"Golden queries already failing before the changes: {', '.join(state['golden_failing_at_begin'])}."
        if not golden:
            out["note"] = "No golden queries are registered; verify then only checks the disputed count. Add some with save_golden_query."
        return out

    def _sessions_note(self, state: dict[str, Any]) -> str:
        """Which writes count as this staging's own, and what cannot be told apart."""
        if state["authenticated"]:
            return (
                f"Every write by the user {state['principal']!r} counts as this staging's own, from any of their "
                "clients; writes by other users are kept on rollback."
            )
        if self.svc.serves_http:
            return (
                "Clients of this HTTP server share one token and cannot be told apart: a rollback also undoes what other "
                "clients of this server write meanwhile. Give each user a token of their own in AUTO_ONTOLOGY_ACCESS_POLICY."
            )
        return "Writes of this session count as the staging's own; writes of other sessions are kept on rollback."

    def verify(
        self,
        max_disputed_increase: int | None = None,
        *,
        policy: str | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        state = self._active()
        self._assert_can_manage(state, owner=owner)
        golden = self.run_golden()
        failed = [g for g in golden if not g["passed"]]
        disputed = self.disputed()
        rise = disputed - state["disputed"]
        if max_disputed_increase is not None:
            allowed = max_disputed_increase
        elif (policy or "").strip().lower() == "report":
            allowed = 0
        else:
            allowed = max(DISPUTED_RISE_FLOOR, state["disputed"] // 2)
        problems = [f"golden query {g['name']!r} ({g['datasource']}): {g['error']}" for g in failed]
        if rise > allowed:
            problems.append(f"disputed facts rose by {rise} ({state['disputed']} -> {disputed}), more than the {allowed} allowed")
        passed = not problems
        state["verified"] = {"passed": passed, "revision": self.store.revision(), "at": now(), "policy": policy or "default"}
        self._save_state(state)
        logger.info("Staging %s verify: %s (%d/%d golden, disputed %+d)", state["id"], "passed" if passed else "failed",
                    len(golden) - len(failed), len(golden), rise)
        return {
            "staging": state["id"],
            "passed": passed,
            "problems": problems,
            "golden": golden,
            "disputed": {"at_begin": state["disputed"], "now": disputed, "rise": rise, "allowed_rise": allowed},
            "changes": self.store.revision() - state["revision"],
        }

    def commit(self, force: bool = False, *, owner: str | None = None) -> dict[str, Any]:
        with self._process_lock():
            state = self._active()
            self._assert_can_manage(state, owner=owner)
            v = state.get("verified")
            if not force:
                if not v:
                    raise OntologyError("Verify the staging first (action='verify'), or pass force=true to keep the changes unchecked.")
                if not v["passed"]:
                    raise OntologyError("The last verify failed; roll back, or fix the changes and verify again.")
                if v["revision"] != self.store.revision():
                    raise OntologyError("The stores changed after the last verify; verify again before committing.")
            changes = self.store.revision() - state["revision"]
            (self.dir / STATE).unlink()  # first: from here on writes are not journaled
            self._journal_all("uninstall")
            shutil.rmtree(self.dir, ignore_errors=True)
            self.store.log("staging", state["id"], "commit", {"label": state.get("label"), "forced": force and not (v or {}).get("passed")})
        logger.info("Staging %s committed (%d writes)", state["id"], changes)
        return {"staging": state["id"], "committed": True, "changes": changes}

    def rollback(
        self,
        reason: str | None = None,
        *,
        owner: str | None = None,
        recover: bool = False,
    ) -> dict[str, Any]:
        with self._process_lock():
            state = self._active()
            self._assert_can_manage(state, owner=owner, recover=recover)
            try:
                replay, changes, live = self._restore(state)
            except Exception as exc:
                logger.error("Staging %s could not be rolled back: %s", state["id"], short_error(exc), exc_info=True)
                raise OntologyError(
                    f"Rollback failed and nothing was undone ({short_error(exc)}). Every session's writes are still in "
                    f"{self.store.path} and {self.svc.knowledge.path}, with the journal in their table {journal.JOURNAL}; "
                    f"the snapshot of begin and the files from before this rollback are in {self.dir}. "
                    "Roll back again, or commit with force=true to keep the changes."
                ) from exc
            (self.dir / STATE).unlink()
            kept = replay.kept if replay else 0
            conflicts = replay.conflicts if replay else []
            with self.store.tx() as con:
                # Past every revision a cache may have seen while staged: the restored rows are new to it.
                con.execute("UPDATE meta SET value = ? WHERE key = 'revision'", (live + 1,))
                if replay and replay.touched[journal.ONTOLOGY] & {"catalog_column", "datasource"}:
                    # Another session may have tagged personal data: look through the restored text again.
                    self.store.mark_mask(con)
                    self.store.mark_scrub(con)
                self.store.log(
                    "staging",
                    state["id"],
                    "rollback",
                    {"label": state.get("label"), "reason": reason, "recovered": recover,
                     "preserved_external_writes": kept, "conflicts": len(conflicts)},
                    con,
                )
            if replay:
                self._refresh_after(replay)
            self._forget_caches()
            shutil.rmtree(self.dir, ignore_errors=True)
        logger.info(
            "Staging %s rolled back %d writes (preserved %d external rows, %d conflicts): %s",
            state["id"], changes, kept, len(conflicts), reason or "asked",
        )
        return {
            "staging": state["id"],
            "rolled_back": True,
            "changes_undone": changes,
            "preserved_external_writes": kept,
            "conflicts": conflicts,
            **({"conflicts_note": "Rows both sides touched, or that another session's rows need. Read them and tell the user."} if conflicts else {}),
            "recovery_scope": {
                "restored": ["ontology.db", *(["knowledge.sqlite"] if state["knowledge"] else [])],
                "preserved_external_writes": kept,
                "rebuilt": ["fts_index", "vector_index"],
                "not_in_snapshot": ["vault_originals", "registered_databases"],
            },
            **({"reason": reason} if reason else {}),
            **({"recovered": True} if recover else {}),
        }

    def _restore(self, state: dict[str, Any]) -> tuple[journal.Replay | None, int, int]:
        """Swap in the snapshots plus the other sessions' rows.

        Returns the replay (None when no other session wrote), how many writes were undone, and the
        store's revision just before the swap.

        Both live files stay locked from reading the journal to the swap, so no write slips between. The new
        files are built aside first: any failure leaves the live stores and the journal as they were.
        """
        copies = {journal.ONTOLOGY: self.dir / STORE_COPY, journal.KNOWLEDGE: self.dir / KNOWLEDGE_COPY}
        before = self.dir / PRE_ROLLBACK
        shutil.rmtree(before, ignore_errors=True)
        before.mkdir()
        live: dict[str, sqlite3.Connection] = {}
        new: dict[str, sqlite3.Connection] = {}
        try:
            for store, path in self._paths().items():
                if not path.exists():
                    continue
                con = live[store] = sqlite3.connect(path, timeout=30, isolation_level=None)
                con.execute("PRAGMA locking_mode = EXCLUSIVE").fetchall()
                con.execute("BEGIN EXCLUSIVE")
                con.execute("COMMIT")  # the lock stays with the connection
                if not journal.installed(con):
                    if store == journal.ONTOLOGY or state["knowledge"]:
                        # An earlier rollback swapped this file and stopped before the other one.
                        logger.warning("Staging %s: %s was already restored", state["id"], path.name)
                        con.close()
                        del live[store]
                        continue
                    journal.install(con, store, new_file=True)
                journal.pending(con, store)
                journal.stamp(con, store, False, new_id("w"))
            foreign = changes = 0
            revision = None
            if journal.ONTOLOGY in live:
                revision = live[journal.ONTOLOGY].execute("SELECT value FROM meta WHERE key = 'revision'").fetchone()[0]
            for store, con in live.items():
                f, own = journal.counts(con)
                foreign, changes = foreign + f, changes + own
                new[store] = sqlite3.connect(self.dir / f"new_{store}.sqlite")
                if copies[store].exists():
                    with closing(sqlite3.connect(copies[store])) as copy:
                        copy.backup(new[store])
                journal.uninstall(new[store])
                new[store].commit()
                with closing(sqlite3.connect(before / self._paths()[store].name)) as dst:
                    con.backup(dst)
            others = any(
                con.execute(f"SELECT 1 FROM {journal.JOURNAL} WHERE own = 0 LIMIT 1").fetchone() for con in live.values()
            )
            replay = None
            if others:
                logger.info("Staging %s: replaying %d rows of other sessions onto the snapshot", state["id"], foreign)
                replay = journal.Replay({s: (live[s], new[s]) for s in live})
                replay.run()
            swapped: list[str] = []
            try:
                for store in live:
                    swapped.append(store)
                    self._swap(new[store], live[store])
            except BaseException:
                for store in swapped:
                    with closing(sqlite3.connect(before / self._paths()[store].name)) as src:
                        src.backup(live[store])
                raise
            empty = journal.KNOWLEDGE in new and not journal.base_tables(new[journal.KNOWLEDGE], journal.KNOWLEDGE)
        finally:
            for con in (*new.values(), *live.values()):
                con.close()
        if empty and not state["knowledge"]:
            _drop(self.svc.knowledge.path)
        return replay, changes, int(revision) if revision is not None else self.store.revision()

    @staticmethod
    def _swap(src: sqlite3.Connection, dst: sqlite3.Connection) -> None:
        src.backup(dst)

    def _refresh_after(self, replay: journal.Replay) -> None:
        """Bring the knowledge catalog (row counts, samples) in line with the rows that were kept."""
        k = self.svc.knowledge
        k.index._ready = None
        touched = replay.touched.get(journal.KNOWLEDGE) or set()
        if not touched or not k.path.exists():
            return
        ds = k.ds(create=False)
        if ds is not None:
            k._refresh(ds, tuple(sorted(touched)))
            if k._find_term(ds, "Source") is None:  # the stager had created the store's built-in Terms
                k._ensure_source_term(ds)

    def recover(self, reason: str | None = None, *, force: bool = False) -> dict[str, Any]:
        """Recover a staging session left behind by an abnormal termination (dead PID)."""
        state = self._active()
        alive = _pid_alive(state.get("pid"))
        if alive and not force:
            raise OntologyError(
                f"Staging {state['id']} owner process {state.get('pid')} is still alive; "
                "pass force=True only if you are sure the session is abandoned."
            )
        return self.rollback(reason or "recovered after abnormal termination", recover=True)

    def finish(
        self,
        max_disputed_increase: int | None = None,
        *,
        policy: str | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        """Verify, then commit when it passes and roll back when it does not."""
        report = self.verify(max_disputed_increase, policy=policy, owner=owner)
        if report["passed"]:
            report.update(self.commit(owner=owner))
        else:
            report.update(self.rollback("; ".join(report["problems"]), owner=owner))
        return report

    def status(self) -> dict[str, Any]:
        state = self._state()
        golden = int(self.store.scalar("SELECT COUNT(*) FROM golden_query") or 0)
        if state is None:
            return {"open": False, "golden_queries": golden}
        alive = _pid_alive(state.get("pid"))
        ext_count = 0
        for path in self._paths().values():
            if path.exists():
                with closing(sqlite3.connect(path, timeout=30)) as con:
                    if journal.installed(con):
                        ext_count += journal.counts(con)[0]
        return {
            "open": True,
            "staging": state["id"],
            "label": state.get("label"),
            "started_at": state["started_at"],
            "owner": state.get("owner") or state.get("session_id"),
            "pid": state.get("pid"),
            "owner_alive": alive,
            "stale": not alive,
            "exclusive": bool(state.get("exclusive")),
            "external_writes": ext_count,
            "changes": self.store.revision() - state["revision"],
            "golden_queries": golden,
            "last_verify": state.get("verified"),
        }

    def _forget_caches(self) -> None:
        svc = self.svc
        svc._docs_cache.clear()
        svc._synced_docs.clear()
        svc._synced_ontology_digest.clear()
        svc._noise.clear()
        svc._missed.clear()
        svc.knowledge.index._ready = None
        if svc.knowledge.path.exists() and svc.knowledge.ds(create=False):
            svc.knowledge.index.sync(force=True)
        try:
            _drop(svc.vectors.path)
        except Exception:  # noqa: BLE001
            pass
