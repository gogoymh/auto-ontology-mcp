"""Staging: a snapshot to fall back to while an AI writes mappings, records and schema on its own.

begin copies the ontology store and the knowledge store aside (SQLite's online backup, so a write in
flight is never half copied). The AI then writes through the usual tools. verify runs the golden
queries (representative questions with their expected row counts) against the staged state and
compares the number of disputed facts with the one at begin. commit drops the snapshot; rollback
copies it back, so the stores hold exactly what they held at begin.

Only the two stores are staged: originals copied into the Obsidian vault and the vector index (rebuilt
from the stores) are not. Registered databases are never written, so they need no snapshot.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
# A rise in disputed facts above this many (or half the count at begin, if more) fails verify.
DISPUTED_RISE_FLOOR = 5


def _copy(src: Path, dst: Path) -> None:
    """Copy one SQLite file with the online backup API: consistent even while another writer runs."""
    with sqlite3.connect(src, timeout=30) as a, sqlite3.connect(dst, timeout=30) as b:
        a.backup(b)
    a.close()
    b.close()


def _drop(path: Path) -> None:
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        p.unlink(missing_ok=True)


class Staging:
    def __init__(self, svc: "OntologyService") -> None:
        self.svc = svc
        self.store = svc.store
        self.dir = svc.settings.store_path.parent / "staging"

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
        try:
            guard_readonly(sql, self.svc.dialect(ds))
        except SqlGuardError as exc:
            raise OntologyError(str(exc)) from exc
        values = {"sql": sql.strip(), "expect_rows": expect_rows, "min_rows": min_rows, "max_rows": max_rows}
        with self.store.tx() as con:
            if prev:
                self.store.update("golden_query", prev["id"], values, con)
                gid = prev["id"]
            else:
                gid = new_id("gq")
                self.store.insert("golden_query", {"id": gid, "datasource_id": ds["id"], "name": label, **values, "created_at": now()}, con)
            self.store.log("golden_query", gid, "upsert", {"name": label}, con)
        logger.info("Saved golden query %r of %s", label, ds["name"])
        return {"saved": {"id": gid, "name": label, **values}, "golden_queries": self._count(ds)}

    def _count(self, ds: dict[str, Any]) -> int:
        return int(self.store.scalar("SELECT COUNT(*) FROM golden_query WHERE datasource_id = ?", (ds["id"],)) or 0)

    def run_golden(self) -> list[dict[str, Any]]:
        """Run every golden query; each result says whether it held and, if not, why."""
        out = []
        for g in self.store.all(
            "SELECT g.*, d.name AS datasource FROM golden_query g JOIN datasource d ON d.id = g.datasource_id ORDER BY d.name, g.name"
        ):
            out.append(self._run_one(g))
        return out

    def _run_one(self, g: dict[str, Any]) -> dict[str, Any]:
        res: dict[str, Any] = {"name": g["name"], "datasource": g["datasource"], "passed": False}
        bounds = [v for v in (g.get("expect_rows"), g.get("min_rows"), g.get("max_rows")) if v is not None]
        cap = max(bounds, default=0) + 1  # enough rows to tell every bound apart, never the whole table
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
        problems = []
        if g.get("expect_rows") is not None and (result.truncated or n != g["expect_rows"]):
            problems.append(f"expected {g['expect_rows']} rows, got {res['rows']}")
        if g.get("min_rows") is not None and n < g["min_rows"] and not result.truncated:
            problems.append(f"expected at least {g['min_rows']} rows, got {n}")
        if g.get("max_rows") is not None and (result.truncated or n > g["max_rows"]):
            problems.append(f"expected at most {g['max_rows']} rows, got {res['rows']}")
        if problems:
            res["error"] = "; ".join(problems)
        else:
            res["passed"] = True
        return res

    # ------------------------------------------------------------------- state
    def _state(self) -> dict[str, Any] | None:
        path = self.dir / STATE
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def _save_state(self, state: dict[str, Any]) -> None:
        (self.dir / STATE).write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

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
    def begin(self, label: str | None = None) -> dict[str, Any]:
        if self._state() is not None:
            st = self._state()
            raise OntologyError(
                f"Staging {st['id']} is already open since {st['started_at']}; verify, commit or roll it back first."
            )
        shutil.rmtree(self.dir, ignore_errors=True)  # leftovers of a begin that crashed before its state was written
        self.dir.mkdir(parents=True)
        kpath = self.svc.knowledge.path
        with self.store._lock:
            _copy(self.store.path, self.dir / STORE_COPY)
            if kpath.exists():
                _copy(kpath, self.dir / KNOWLEDGE_COPY)
        state = {
            "id": new_id("stg"), "label": label, "started_at": now(), "knowledge": kpath.exists(),
            "revision": self.store.revision(), "disputed": self.disputed(),
        }
        golden = self.run_golden()
        state["golden_failing_at_begin"] = [g["name"] for g in golden if not g["passed"]]
        self._save_state(state)
        logger.info("Staging %s began (%s): %d golden queries, %d disputed", state["id"], label or "no label", len(golden), state["disputed"])
        out = {"staging": state["id"], "started_at": state["started_at"], "golden_queries": len(golden), "disputed": state["disputed"],
               "next_step": "Apply the changes, then stage_changes(action='finish') to verify and commit or roll back."}
        if state["golden_failing_at_begin"]:
            out["warning"] = f"Golden queries already failing before the changes: {', '.join(state['golden_failing_at_begin'])}."
        if not golden:
            out["note"] = "No golden queries are registered; verify then only checks the disputed count. Add some with save_golden_query."
        return out

    def verify(self, max_disputed_increase: int | None = None) -> dict[str, Any]:
        state = self._active()
        golden = self.run_golden()
        failed = [g for g in golden if not g["passed"]]
        disputed = self.disputed()
        rise = disputed - state["disputed"]
        allowed = max_disputed_increase if max_disputed_increase is not None else max(DISPUTED_RISE_FLOOR, state["disputed"] // 2)
        problems = [f"golden query {g['name']!r} ({g['datasource']}): {g['error']}" for g in failed]
        if rise > allowed:
            problems.append(f"disputed facts rose by {rise} ({state['disputed']} -> {disputed}), more than the {allowed} allowed")
        passed = not problems
        state["verified"] = {"passed": passed, "revision": self.store.revision(), "at": now()}
        self._save_state(state)
        logger.info("Staging %s verify: %s (%d/%d golden, disputed %+d)", state["id"], "passed" if passed else "failed",
                    len(golden) - len(failed), len(golden), rise)
        return {
            "staging": state["id"], "passed": passed, "problems": problems, "golden": golden,
            "disputed": {"at_begin": state["disputed"], "now": disputed, "rise": rise, "allowed_rise": allowed},
            "changes": self.store.revision() - state["revision"],
        }

    def commit(self, force: bool = False) -> dict[str, Any]:
        state = self._active()
        v = state.get("verified")
        if not force:
            if not v:
                raise OntologyError("Verify the staging first (action='verify'), or pass force=true to keep the changes unchecked.")
            if not v["passed"]:
                raise OntologyError("The last verify failed; roll back, or fix the changes and verify again.")
            if v["revision"] != self.store.revision():
                raise OntologyError("The stores changed after the last verify; verify again before committing.")
        changes = self.store.revision() - state["revision"]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.store.log("staging", state["id"], "commit", {"label": state.get("label"), "forced": force and not (v or {}).get("passed")})
        logger.info("Staging %s committed (%d writes)", state["id"], changes)
        return {"staging": state["id"], "committed": True, "changes": changes}

    def rollback(self, reason: str | None = None) -> dict[str, Any]:
        state = self._active()
        kpath = self.svc.knowledge.path
        with self.store._lock:
            live = self.store.revision()
            changes = live - state["revision"]
            _copy(self.dir / STORE_COPY, self.store.path)
            if state["knowledge"]:
                _copy(self.dir / KNOWLEDGE_COPY, kpath)
            else:
                _drop(kpath)
            with self.store.tx() as con:
                # Past every revision a cache may have seen while staged: the restored rows are new to it.
                con.execute("UPDATE meta SET value = ? WHERE key = 'revision'", (live + 1,))
                self.store.log("staging", state["id"], "rollback", {"label": state.get("label"), "reason": reason}, con)
        self._forget_caches()
        shutil.rmtree(self.dir, ignore_errors=True)
        logger.info("Staging %s rolled back %d writes: %s", state["id"], changes, reason or "asked")
        return {"staging": state["id"], "rolled_back": True, "changes_undone": changes, **({"reason": reason} if reason else {})}

    def finish(self, max_disputed_increase: int | None = None) -> dict[str, Any]:
        """Verify, then commit when it passes and roll back when it does not."""
        report = self.verify(max_disputed_increase)
        if report["passed"]:
            report.update(self.commit())
        else:
            report.update(self.rollback("; ".join(report["problems"])))
        return report

    def status(self) -> dict[str, Any]:
        state = self._state()
        golden = int(self.store.scalar("SELECT COUNT(*) FROM golden_query") or 0)
        if state is None:
            return {"open": False, "golden_queries": golden}
        return {"open": True, "staging": state["id"], "label": state.get("label"), "started_at": state["started_at"],
                "changes": self.store.revision() - state["revision"], "golden_queries": golden, "last_verify": state.get("verified")}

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
