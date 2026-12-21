"""Validate a query against the ontology and, with read-only probes, the data.

Ports the deterministic checks of Auto Ontology's text-to-SQL repair path
(``retrieval/text_to_sql/db_probe``, Apache-2.0, NVIDIA): near-miss string
literals, percent-vs-fraction thresholds, joins that the semantic model does
not know, plus a fan-out check for aggregates over a one-to-many join. The checks
that need only the parsed query are in ``structure.py``.
"""

from __future__ import annotations

import difflib
import json
import logging
import numbers
import re
from dataclasses import dataclass
from typing import Any, Callable

import sqlglot
from sqlglot import exp

from . import fanout_fix, pitfalls, provenance, structure
from .naming import compact
from .sqlcheck import (
    Analysis, PhysicalColumn, SqlGuardError, analyze, guard_readonly, guard_sources, pinned_literal_scopes,
)

log = logging.getLogger(__name__)

CLOSE_MATCH_CUTOFF = 0.6
LOW_CARD_THRESHOLD = 200
_MAX_EMPTY_RESULT_FILTERS = 4
_EMPTY_RESULT_SAMPLE_LIMIT = 10
_MAX_VALUE_CHARS = 60
_EMPTY_EQUALITY = (exp.EQ, exp.In)
_EMPTY_RANGE = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)
_EMPTY_PATTERN = (exp.Like, exp.ILike)
_NOT_PROBED_ALONE = (exp.AggFunc, exp.Window, exp.Subquery, exp.Select)
# "0.18%", "12.5 percent", "30 퍼센트": a percentage written in the question.
_QUESTION_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent\b|per cent\b|퍼센트|프로\b)", re.IGNORECASE)


@dataclass
class _EmptyResultFilter:
    """A WHERE/HAVING comparison of one catalog table's column expression with literal values."""

    predicate: exp.Expression
    subject: exp.Expression
    literals: list[exp.Expression]
    table_expr: exp.Table
    table_name: str
    bare_column: str | None


def qtable(schema: str | None, name: str) -> exp.Table:
    return exp.table_(exp.to_identifier(name, quoted=True), db=exp.to_identifier(schema, quoted=True) if schema else None)


def qcol(name: str) -> exp.Column:
    return exp.column(exp.to_identifier(name, quoted=True))


def literal(value: Any) -> exp.Expression:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, (int, float)):
        return exp.Literal.number(value)
    return exp.Literal.string(str(value))


def limited(tree: exp.Expression, n: int, dialect: str | None) -> exp.Expression:
    """*tree* with at most *n* rows, for dry runs and probes.

    Usually ``SELECT * FROM (<query>) aoq`` with a row limit. Oracle, MySQL and SQL Server
    refuse that wrap when two output columns share a name (ORA-00918, as in ``SELECT o.id,
    c.id``), so there the limit goes on the statement itself: sqlglot renders it as
    ``FETCH FIRST`` / ``LIMIT`` / ``TOP``, also after an ORDER BY or a UNION.
    """
    if dialect in ("oracle", "mysql", "tsql") and isinstance(tree, (exp.Select, exp.SetOperation)):
        return tree.copy().limit(n)
    return exp.select("*").from_(tree.copy().subquery("aoq")).limit(n)


class Validator:
    def __init__(
        self,
        *,
        dialect: str | None,
        catalog_columns: list[dict[str, Any]],
        relationships: list[dict[str, Any]],
        attributes: list[dict[str, Any]],
        sql_attributes: list[dict[str, Any]],
        run: Callable[[str], list[list[Any]]],
        example_queries: list[dict[str, Any]] | None = None,
        builtin_tables: list[tuple[str, str]] | None = None,
        history: Callable[[str], Any] | None = None,
        cross_source: bool = False,
    ) -> None:
        self.dialect = dialect
        self.cross_source = cross_source
        # The knowledge store's retired-row counts per table (one probe each, cached per call).
        self.history = history
        self._distinct_now: dict[tuple[str, str], bool] = {}
        self.catalog_columns = catalog_columns
        self.cols = {
            ((c.get("schema_name") or "").casefold(), c["table_name"].casefold(), c["name"].casefold()): c
            for c in catalog_columns
        }
        self.tables = {}
        for c in catalog_columns:
            self.tables[((c.get("schema_name") or "").casefold(), c["table_name"].casefold())] = (
                c.get("schema_name") or "",
                c["table_name"],
            )
        # Engine pseudo-tables such as Oracle's DUAL: readable, but not catalog tables.
        for schema, name in builtin_tables or []:
            self.tables.setdefault((schema.casefold(), name.casefold()), (schema, name))
        self.rels = relationships
        self.attributes = attributes
        self.rel_columns = {r["source_column_id"] for r in relationships} | {r["target_column_id"] for r in relationships}
        self.attr_by_column: dict[str, list[dict[str, Any]]] = {}
        for a in attributes:
            self.attr_by_column.setdefault(a["column_id"], []).append(a)
        self.sql_attributes = sql_attributes
        self.example_queries = example_queries or []
        self.table_name_by_id = {c["table_id"]: c["table_name"] for c in catalog_columns if c.get("table_id")}
        self.run = run
        self._attribute_joins: dict[frozenset, dict[str, Any]] | None = None
        self._ranges: dict[str, tuple[Any, Any] | None] = {}

    def attribute_joins(self) -> dict[frozenset, dict[str, Any]]:
        """Column pairs joined by a join SQL attribute, keyed like _check_joins keys them."""
        if self._attribute_joins is None:
            self._attribute_joins = {}
            for s in self.sql_attributes:
                if s.get("kind") != "join" or not s.get("expression") or s.get("status") == "deprecated":
                    continue
                try:
                    found = analyze(s["expression"], self.catalog_columns, self.dialect)
                except Exception:  # noqa: BLE001
                    continue
                for a, b, _origin in found.joins:
                    key = frozenset({(a.table.casefold(), a.column.casefold()), (b.table.casefold(), b.column.casefold())})
                    self._attribute_joins.setdefault(key, s)
        return self._attribute_joins

    # ---------------------------------------------------------------- helpers
    def _col(self, p: PhysicalColumn) -> dict[str, Any] | None:
        key = (p.schema.casefold(), p.table.casefold(), p.column.casefold())
        hit = self.cols.get(key)
        if hit is None and not p.schema:
            matches = [c for k, c in self.cols.items() if k[1:] == key[1:]]
            hit = matches[0] if len(matches) == 1 else None
        return hit

    def _table_expr(self, c: dict[str, Any]) -> exp.Table:
        return qtable(c.get("schema_name") or None, c["table_name"])

    def _probe(self, query: exp.Expression) -> list[list[Any]]:
        return self.run(query.sql(dialect=self.dialect))

    def _rel_between(self, a: dict[str, Any], b: dict[str, Any]) -> tuple[dict[str, Any], bool] | None:
        """Relationship joining columns a and b; bool says whether a is the FK source."""
        for r in self.rels:
            if r["source_column_id"] == a["id"] and r["target_column_id"] == b["id"]:
                return r, True
            if r["source_column_id"] == b["id"] and r["target_column_id"] == a["id"]:
                return r, False
        return None

    def _join_hint(self, first: str, second: str) -> str | None:
        """A relationship between two tables, as the example condition a warning suggests."""
        pair = {first.casefold(), second.casefold()}
        columns = {c["id"]: c for c in self.catalog_columns}
        for rel in self.rels:
            a = columns.get(rel["source_column_id"])
            b = columns.get(rel["target_column_id"])
            if a is None or b is None or {a["table_name"].casefold(), b["table_name"].casefold()} != pair:
                continue
            members = rel.get("constraints") or []
            if not members:
                return f"{a['table_name']}.{a['name']} = {b['table_name']}.{b['name']}"
            # The whole declared key the pair belongs to, in its column order.
            name = members[0]["name"]
            entries = [
                (member.get("position") or 0, row)
                for row in self.rels
                if {row["source_table"].casefold(), row["target_table"].casefold()} == pair
                for member in row.get("constraints") or []
                if member["name"] == name
            ]
            entries.sort(key=lambda item: item[0])
            conditions = []
            for _, row in entries:
                ra = columns.get(row["source_column_id"])
                rb = columns.get(row["target_column_id"])
                if ra is not None and rb is not None:
                    conditions.append(f"{ra['table_name']}.{ra['name']} = {rb['table_name']}.{rb['name']}")
            return " AND ".join(conditions) if conditions else None
        return None

    # ------------------------------------------------------------------- main
    def validate(
        self, sql: str, *, probe: bool = True, scale: bool = False, question: str | None = None, current: bool = False,
        correct: bool = True,
    ) -> dict[str, Any]:
        """Check *sql*. probe runs every data probe (literals, scale, dry run); scale runs only the
        min/max probes behind the percent-vs-fraction checks; question lets those checks compare the
        percentages the question states with the numbers in the query, and warns when the query
        shows no sign of a year, window, top-N, ordering, share, scale or distinctness it states.
        current says the query will run on current facts only, so superseded and retracted
        knowledge rows are not warned about. correct adds corrected_sql and corrections when a
        direct fan-out has a rule-based rewrite that validates clean (see fanout_fix)."""
        errors: list[str] = []
        warnings: list[str] = []
        notes: list[str] = []
        try:
            tree = guard_readonly(sql, self.dialect)
            guard_sources(tree, self.tables.values())
        except SqlGuardError as exc:
            return {"valid": False, "errors": [str(exc)], "warnings": [], "notes": [], "grounding": {}}

        # Unquoted mixed-case names fail to resolve once the dialect folds them. Report the quoted
        # spelling and keep checking the corrected query, so its other problems surface in the same call.
        fixed, quoted = structure.quote_mixed_case(tree, self.dialect, self.catalog_columns)
        if quoted:
            errors.append(
                f"Unquoted names are folded to lowercase in this dialect, so they no longer match the stored "
                f"spelling: {', '.join(quoted[:12])}. Write them in double quotes with the exact case. Corrected "
                f"query: {fixed.sql(dialect=self.dialect)}"
            )
            tree = fixed
        placeholder = structure.degenerate(tree)
        if placeholder:
            errors.append(placeholder)
        grouped_agg = structure.grouped_aggregate_only(tree, self.dialect)
        if grouped_agg:
            warnings.append(grouped_agg)

        analysis = analyze(tree, self.catalog_columns, self.dialect)
        if analysis.error:
            errors.append(self._explain_qualify_error(analysis.error))

        for schema, table in analysis.tables:
            if (schema.casefold(), table.casefold()) not in self.tables and not any(
                k[1] == table.casefold() for k in self.tables
            ):
                errors.append(f"Table {schema + '.' if schema else ''}{table} is not in the catalog.")

        fanned = self._check_joins(analysis, errors, warnings, notes, probe)
        flagged = self._check_fanout(analysis, fanned, warnings)
        direct_fanout = sum(1 for w in warnings if w.startswith("Fan-out"))
        self._check_branch_fanout(analysis, fanned, warnings)
        self._check_list_columns(analysis, warnings)
        if analysis.qualified:
            warnings += structure.cartesian_products(analysis.tree, self._col, self._join_hint)
            warnings += structure.outer_join_filters(analysis.tree, self._col, self.dialect)
            warnings += structure.integer_divisions(analysis.tree, self.dialect, self._col)
            warnings += structure.vacuous_group_by(analysis.tree, self.dialect, self._col)
            null_errors, null_warnings = structure.null_semantics(analysis.tree, self.dialect, self._col)
            errors += null_errors
            warnings += null_warnings
            warnings += structure.missing_aggregation(
                analysis.tree, self.dialect, {(one[1].casefold(), many[1].casefold()) for one, many in fanned}
            )
            found = pitfalls.check(pitfalls.Query(
                analysis.tree, self.dialect, self._col, question or "",
                probe=self._probe if probe else None, hint=self._join_hint,
                history=None if current else self.history, raw=tree,
                columns=self.catalog_columns, relations=[r for r in self.rels if r.get("status") != "rejected"],
                knowledge=self.history is not None,
            ))
            errors += found[0]
            warnings += found[1]
        if probe:
            self._check_string_literals(analysis, warnings)
        if probe or scale:
            self._check_numeric_scale(analysis, warnings)
            if question:
                self._check_question_percents(analysis, question, warnings)
        if question:
            warnings += structure.unmet_requirements(tree, question)
        if probe and not errors:
            self._dry_run(tree, errors)

        grounding = self.grounding(analysis, sql)
        if grounding["draft_terms"]:
            notes.append(
                "Uses Terms that are not certified yet: " + ", ".join(grounding["draft_terms"]) + ". Mention this when you answer."
            )
        if grounding["unmodeled_columns"]:
            notes.append(
                "Columns outside the semantic layer (no Term maps them): " + ", ".join(grounding["unmodeled_columns"][:10])
            )
        result = {
            "valid": not errors,
            "errors": errors,
            "warnings": warnings,
            "notes": notes,
            "grounding": grounding,
        }
        # Only the plain fan-out _check_fanout reports has a rewrite: any other Fan-out warning
        # (sibling branch, nested) means the query keeps its warning and no corrected_sql.
        if correct and flagged and not errors and analysis.qualified and not self.cross_source and (
            sum(1 for w in warnings if w.startswith("Fan-out")) == direct_fanout
        ):
            self._add_correction(analysis, flagged, result, probe=probe)
        return result

    def _add_correction(
        self, analysis: Analysis, flagged: list[tuple[exp.Expression, tuple[str, str]]], result: dict[str, Any], *, probe: bool
    ) -> None:
        """Put the fan-out rewrite in *result* when it validates without errors and without any
        Fan-out warning (and, with *probe*, passes the dry run that validation runs)."""

        def columns_of(schema: str, table: str) -> list[dict[str, Any]]:
            rows = [c for k, c in self.cols.items() if k[1] == table.casefold() and (not schema or k[0] == schema.casefold())]
            return rows or [c for k, c in self.cols.items() if k[1] == table.casefold()]

        try:
            fixed = fanout_fix.correct(analysis.tree, flagged, columns_of, self.dialect)
        except Exception as exc:  # noqa: BLE001 - a failed rewrite only means no corrected_sql
            log.warning("fanout_fix: rewrite failed: %s", exc)
            return
        if fixed is None:
            return
        tree, applied = fixed
        sql = tree.sql(dialect=self.dialect)
        again = self.validate(sql, probe=probe, correct=False)
        if not again["valid"] or any(w.startswith("Fan-out") for w in again["warnings"]):
            log.info("fanout_fix: corrected SQL rejected on re-validation: %s", again["errors"] or again["warnings"])
            return
        log.info("fanout_fix: corrected SQL with %s", ", ".join(a["rule"] for a in applied))
        result["corrected_sql"] = sql
        result["corrections"] = applied

    def _explain_qualify_error(self, message: str) -> str:
        names = sorted({c["name"] for c in self.catalog_columns})
        hint = ""
        if "Column '" in message:
            missing = message.split("Column '")[1].split("'")[0]
            close = difflib.get_close_matches(missing, names, n=4, cutoff=0.6)
            if close:
                hint = f" Did you mean: {', '.join(close)}?"
            key = compact(missing)
            mapped = [
                a for a in self.attributes
                if compact(a["display_name"]) == key or compact(a["display_name"]).endswith(key) and len(key) >= 4
            ]
            if mapped:
                hint += " In the ontology, " + "; ".join(
                    f"'{a['display_name']}' ({a['term_name']}) is {a['table_name']}.{a['column_name']}" for a in mapped[:4]
                ) + "."
        elif "Table" in message or "table" in message:
            tables = sorted({t for _, t in self.tables.values()})
            hint = f" Known tables: {', '.join(tables[:40])}."
        return f"{message}.{hint}"

    # ------------------------------------------------------------------ joins
    def _check_joins(
        self, analysis: Analysis, errors: list[str], warnings: list[str], notes: list[str], probe: bool
    ) -> set[tuple[str, str]]:
        """Check join predicates; return (one_side_table_key, many_side_table_key) fan-out pairs."""
        fanned: set[tuple[str, str]] = set()
        seen: set[frozenset] = set()
        used_pairs: set[tuple[str, str, str, str]] = set()

        def pair_key(row: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
            return (
                (row.get("source_schema") or "").casefold(), row["source_table"].casefold(),
                row["source_column"].casefold(), (row.get("target_schema") or "").casefold(),
                row["target_table"].casefold(), row["target_column"].casefold(),
            )

        for a, b, _origin in analysis.joins:
            key = frozenset({
                (a.schema.casefold(), a.table.casefold(), a.column.casefold()),
                (b.schema.casefold(), b.table.casefold(), b.column.casefold()),
            })
            if key in seen:
                continue
            seen.add(key)
            ca, cb = self._col(a), self._col(b)
            label = f"{a.table}.{a.column} = {b.table}.{b.column}"
            if not ca or not cb:
                continue
            if self.cross_source and (ca.get("schema_name") or "").casefold() != (cb.get("schema_name") or "").casefold():
                ca_u = bool(ca.get("is_unique")) or structure._is_single_key(ca)
                cb_u = bool(cb.get("is_unique")) or structure._is_single_key(cb)
                if ca_u and not cb_u:
                    fanned.add(((ca.get("schema_name") or "", ca["table_name"]), (cb.get("schema_name") or "", cb["table_name"])))
                elif cb_u and not ca_u:
                    fanned.add(((cb.get("schema_name") or "", cb["table_name"]), (ca.get("schema_name") or "", ca["table_name"])))
                continue
            from_attribute = self.attribute_joins().get(
                frozenset({(a.table.casefold(), a.column.casefold()), (b.table.casefold(), b.column.casefold())})
            )
            if from_attribute and not self._rel_between(ca, cb):
                # A join the semantic layer defines as a SQL attribute is known, not a guess: no warning,
                # no containment probe. It can still fan out.
                notes.append(
                    f"Join {label} comes from the SQL attribute '{from_attribute['name']}' ({from_attribute['term_name']}, "
                    f"{from_attribute.get('status') or 'draft'})."
                )
                if ca.get("is_unique") and not cb.get("is_unique"):
                    fanned.add(((ca.get("schema_name") or "", ca["table_name"]), (cb.get("schema_name") or "", cb["table_name"])))
                elif cb.get("is_unique") and not ca.get("is_unique"):
                    fanned.add(((cb.get("schema_name") or "", cb["table_name"]), (ca.get("schema_name") or "", ca["table_name"])))
                continue
            found = self._rel_between(ca, cb)
            if found:
                rel, a_is_source = found
                used_pairs.add(pair_key(rel))
                src, tgt = (ca, cb) if a_is_source else (cb, ca)
                if rel["status"] == "rejected":
                    errors.append(f"Join {label} was reviewed and rejected in the ontology.")
                elif rel["status"] == "proposed":
                    warnings.append(f"Join {label} is only a proposed (unreviewed) relationship.")
                if (rel.get("evidence") or {}).get("trimmed"):
                    warnings.append(
                        f"Join {label}: the key values match only with surrounding whitespace trimmed; "
                        f"compare TRIM({a.table}.{a.column}) = TRIM({b.table}.{b.column})."
                    )
                if rel.get("role") and not rel.get("is_default"):
                    notes.append(f"Join {label} uses the '{rel['role']}' role, not the default relationship.")
                if rel.get("cardinality") != "one_to_one":
                    fanned.add(((tgt.get("schema_name") or "", tgt["table_name"]), (src.get("schema_name") or "", src["table_name"])))
                continue

            # Unknown join: is there a known relationship between these tables on other columns?
            known = [
                r for r in self.rels
                if r["status"] == "accepted"
                and {r["source_table_id"], r["target_table_id"]} == {ca["table_id"], cb["table_id"]}
            ]
            if known:
                alts = "; ".join(f"{r['source_table']}.{r['source_column']} = {r['target_table']}.{r['target_column']}" for r in known)
                errors.append(
                    f"Join {label} is not how the ontology joins these tables ({alts}). Matching values between "
                    "unrelated surrogate keys are a coincidence; use the known relationship unless the user asked for this one."
                )
            else:
                warnings.append(f"Join {label} is not a relationship in the ontology.")
            if self._family(ca) != self._family(cb):
                errors.append(f"Join {label} compares {ca.get('data_type')} with {cb.get('data_type')}.")
                continue
            if probe:
                found_ratio = self._containment(ca, cb)
                if found_ratio is not None:
                    ratio, trimmed = found_ratio
                    if trimmed and ratio >= 0.5:
                        warnings.append(
                            f"Join {label}: {ratio:.0%} of sampled values match only with surrounding whitespace "
                            f"trimmed; compare TRIM({a.table}.{a.column}) = TRIM({b.table}.{b.column})."
                        )
                    elif ratio < 0.5:
                        errors.append(f"Join {label}: only {ratio:.0%} of {a.table}.{a.column} values exist in {b.table}.{b.column}; this join is very likely wrong.")
                    else:
                        notes.append(f"Join {label}: {ratio:.0%} of sampled values match.")
            if ca.get("is_unique") and not cb.get("is_unique"):
                fanned.add(((ca.get("schema_name") or "", ca["table_name"]), (cb.get("schema_name") or "", cb["table_name"])))
            elif cb.get("is_unique") and not ca.get("is_unique"):
                fanned.add(((cb.get("schema_name") or "", cb["table_name"]), (ca.get("schema_name") or "", ca["table_name"])))
        # Columns one SELECT's top-level AND conjuncts fix to the same literal join those rows too
        # (tenant_id = 1 in WHERE, common in multi-tenant queries). Conditions under OR or NOT, in
        # another scope, or on a function of the column do not count.
        scopes = [
            {
                (column.schema.casefold(), column.table.casefold(), column.column.casefold()): value
                for column, value in pinned.items()
            }
            for pinned in pinned_literal_scopes(analysis.tree)
        ]
        effective = set(used_pairs)
        if scopes:
            for row in self.rels:
                if row["status"] != "accepted":
                    continue
                source_column = (
                    (row.get("source_schema") or "").casefold(), row["source_table"].casefold(),
                    row["source_column"].casefold(),
                )
                target_column = (
                    (row.get("target_schema") or "").casefold(), row["target_table"].casefold(),
                    row["target_column"].casefold(),
                )
                for pinned in scopes:
                    if (source_column in pinned and target_column in pinned
                            and pinned[source_column] == pinned[target_column]):
                        effective.add(pair_key(row))
                        break
        if effective:
            # Every declared key, with its pairs in the key's order. A pair shared by two keys
            # (tenant_id in a multi-tenant schema) is in both, and each key is judged on its own.
            keys: dict[str, list[tuple[int, dict[str, Any]]]] = {}
            for row in self.rels:
                if row["status"] not in ("accepted", "rejected"):
                    continue
                for member in row.get("constraints") or []:
                    keys.setdefault(member["name"], []).append((member.get("position") or 0, row))
            rejected = {pair_key(row) for row in self.rels if row["status"] == "rejected"}
            # A key with a reviewed-and-rejected pair is not suggested; the others are judged on
            # their accepted pairs.
            usable = {
                name: [(pos, row) for pos, row in entries if row["status"] == "accepted"]
                for name, entries in keys.items()
            }
            usable = {
                name: entries for name, entries in usable.items()
                if entries and not ({pair_key(row) for _, row in keys[name]} & rejected)
            }
            complete = {
                name for name, entries in usable.items()
                if {pair_key(row) for _, row in entries} <= effective
            }
            covered: set[tuple[str, str, str, str, str, str]] = set()
            for name in complete:
                covered |= {pair_key(row) for _, row in usable[name]}
            for name, entries in usable.items():
                if name in complete or len(entries) < 2:
                    continue
                entries.sort(key=lambda item: item[0])
                pairs = [pair_key(row) for _, row in entries]
                used_here = [p for p in pairs if p in effective]
                if not used_here:
                    continue
                if all(p in covered for p in used_here):
                    continue  # what the query does use is a complete key of its own
                missing = [row for (_, row), p in zip(entries, pairs) if p not in effective]
                columns_txt = ", ".join(row["source_column"] for _, row in entries)
                condition = " AND ".join(
                    f"{row['source_table']}.{row['source_column']} = {row['target_table']}.{row['target_column']}"
                    for row in missing
                )
                warnings.append(
                    f"The join uses only part of the composite foreign key {entries[0][1]['source_table']}"
                    f"({columns_txt}) → {entries[0][1]['target_table']}: it also needs {condition}, or a row "
                    "can match a row that is not its own."
                )
        return fanned

    @staticmethod
    def _family(c: dict[str, Any]) -> str:
        from .sqlcheck import _coarse_type

        t = _coarse_type(c.get("data_type"))
        return "number" if t in ("BIGINT", "DOUBLE") else ("text" if t == "TEXT" else t)

    def _containment_query(self, a: dict[str, Any], b: dict[str, Any], trim: bool) -> exp.Expression:
        """Distinct sampled values of *a*, and how many of them *b* holds.

        Membership is an ``IN``, not a ``LEFT JOIN``: ClickHouse fills an unmatched join row with
        the type's default instead of NULL, which would count every value as held. With *trim*,
        both sides compare as text without surrounding whitespace.
        """

        def side(c: dict[str, Any]) -> exp.Expression:
            return exp.Trim(this=exp.cast(qcol(c["name"]), "TEXT")) if trim else qcol(c["name"])

        def present(c: dict[str, Any]) -> exp.Expression:
            return exp.Not(this=exp.Is(this=qcol(c["name"]), expression=exp.Null()))

        src = (
            exp.select(side(a).as_("v")).distinct().from_(self._table_expr(a)).where(present(a)).limit(300).subquery("s")
        )
        held = exp.select(side(b)).from_(self._table_expr(b)).where(present(b))
        hit = exp.Case().when(exp.column("v", table="s").isin(query=held), exp.Literal.number(1)).else_(exp.Literal.number(0))
        return exp.select(exp.Count(this=exp.Star()).as_("total"), exp.Sum(this=hit).as_("hits")).from_(src)

    def _containment(self, a: dict[str, Any], b: dict[str, Any]) -> tuple[float, bool] | None:
        """Share of *a*'s sampled values that *b* holds, and whether they match only trimmed."""
        best: tuple[float, bool] | None = None
        texty = "text" in (self._family(a), self._family(b))
        for trim in (False, True) if texty else (False,):
            try:
                rows = self._probe(self._containment_query(a, b, trim))
            except Exception:  # noqa: BLE001
                continue
            total, hits = rows[0][0] or 0, rows[0][1] or 0
            if not total:
                return best
            ratio = hits / total
            if best is None or ratio > best[0]:
                best = (ratio, trim)
            if ratio >= 1:
                break
        return best

    # ---------------------------------------------------------------- fan-out
    def _check_fanout(
        self, analysis: Analysis, fanned: set[tuple[tuple[str, str], tuple[str, str]]], warnings: list[str]
    ) -> list[tuple[exp.Expression, tuple[str, str]]]:
        """Warn about aggregates of one-side columns under a one-to-many join; return each warned
        aggregate's AST node with its one-side table, for the rewrite in fanout_fix."""
        flagged: list[tuple[exp.Expression, tuple[str, str]]] = []
        if not fanned:
            return flagged
        for agg in analysis.aggregates:
            if agg["distinct"]:
                continue
            if not agg["columns"]:
                self._check_bridge_count(analysis, agg, fanned, warnings, flagged)
                continue
            scope = {(s.casefold(), t.casefold()) for s, t in agg["scope_tables"]}
            # What is summed or averaged; with only constants (COUNT(CASE WHEN … THEN 1 END)) the
            # condition columns decide which rows are counted, so they stand in for the value.
            values = agg.get("value_columns") or agg["columns"]
            for col in values:
                for one_side, many_side in fanned:
                    if any(
                        v.table.casefold() == many_side[1].casefold()
                        and (not v.schema or not many_side[0] or v.schema.casefold() == many_side[0].casefold())
                        for v in values
                    ):
                        continue  # the value is computed per row of the many side (qty * unit_cost): no fan-out
                    if self._one_row_per_key(analysis, agg, many_side[1], one_side[1]):
                        continue  # WHERE line_no = 1 keeps one many-side row per join key
                    one_key = (one_side[0].casefold(), one_side[1].casefold())
                    many_key = (many_side[0].casefold(), many_side[1].casefold())
                    same_table = col.table.casefold() == one_side[1].casefold() and (
                        not col.schema or not one_side[0] or col.schema.casefold() == one_side[0].casefold()
                    )
                    if one_side[0] and many_side[0]:
                        in_scope = (one_key in scope) and (many_key in scope)
                    else:
                        in_scope = (one_key in scope or one_side[1].casefold() in {t for _, t in scope}) and (
                            many_key in scope or many_side[1].casefold() in {t for _, t in scope}
                        )
                    if same_table and in_scope:
                        if self.cross_source and one_side[0].casefold() != many_side[0].casefold():
                            warnings.append(
                                f"Fan-out: {agg['sql']} aggregates {one_side[1]}.{col.column}, and {one_side[1]} rows repeat "
                                f"for each {many_side[1]} row under this join. Aggregate {many_side[1]} first, then join."
                            )
                        else:
                            warnings.append(
                                f"Fan-out: {agg['sql']} aggregates {one_side[1]}.{col.column}, but {one_side[1]} is joined "
                                f"one-to-many to {many_side[1]}, so each {one_side[1]} row is counted once per matching "
                                f"{many_side[1]} row. Aggregate {many_side[1]} first (subquery/CTE) or aggregate at "
                                f"{one_side[1]} grain."
                            )
                        if agg.get("node") is not None:
                            flagged.append((agg["node"], one_side))
        return flagged

    def _check_branch_fanout(
        self, analysis: Analysis, fanned: set[tuple[tuple[str, str], tuple[str, str]]], warnings: list[str]
    ) -> None:
        """Fan-out from a sibling branch: rows aggregated from one table repeat once per row of
        another table that hangs one-to-many from a table they share (a chasm trap). Summing a
        product's order lines while also joining its product tags repeats each line once per tag.

        _check_fanout covers aggregating the one side itself; this walks from the aggregated
        table up its many-to-one joins and flags every one-to-many join that leaves the walk.
        """
        if not fanned:
            return
        one_to_many = {(one[1].casefold(), many[1].casefold()) for one, many in fanned}
        names = {t.casefold(): t for _, t in analysis.tables}
        edges: dict[str, set[str]] = {}
        for a, b, _origin in analysis.joins:
            ta, tb = a.table.casefold(), b.table.casefold()
            if ta != tb:
                edges.setdefault(ta, set()).add(tb)
                edges.setdefault(tb, set()).add(ta)
        reported: set[str] = set()
        for agg in analysis.aggregates:
            if agg["distinct"] or not agg["columns"] or agg["sql"] in reported:
                continue
            scope = {t.casefold() for _, t in agg["scope_tables"]}
            start = {v.table.casefold() for v in (agg.get("value_columns") or agg["columns"])}
            if not start or not start <= scope:
                continue
            grouped = {t.casefold() for _, t in agg.get("group_tables") or []}
            branches: dict[str, list[str]] = {}
            reached, queue = set(start), list(start)
            while queue:
                u = queue.pop()
                for v in sorted(edges.get(u, ())):
                    if v not in scope or v in reached:
                        continue
                    if (u, v) not in one_to_many or self._one_row_per_key(analysis, agg, v, u):
                        reached.add(v)  # many-to-one (or one-to-one): one row per aggregated row
                        queue.append(v)
                        continue
                    if u in start:
                        continue  # aggregating the one side itself: _check_fanout reports it
                    if self._branch(edges, v, u, scope) & grouped:
                        continue  # grouped by the branch (revenue by tag): one row per pair is the point
                    if v not in branches.setdefault(u, []):
                        branches[u].append(v)
            if not branches:
                continue
            reported.add(agg["sql"])
            agg_tables = ", ".join(sorted(names.get(t, t) for t in start))
            for u, vs in branches.items():
                parent = names.get(u, u)
                listed = " and ".join(names.get(v, v) for v in vs)
                warnings.append(
                    f"Fan-out: {agg['sql']} aggregates {agg_tables} rows, but {parent} is also joined one-to-many "
                    f"to {listed}, so each {agg_tables} row is repeated for every matching row of {listed}. "
                    f"{agg_tables} and {listed} are related only through {parent}: aggregate each one-to-many "
                    f"branch in its own subquery or CTE, then join the results on {parent}."
                )

    def _table_pk(self, table_cf: str) -> list[str]:
        rows = [c for k, c in self.cols.items() if k[1] == table_cf]
        pk = next((c.get("table_pk") for c in rows if c.get("table_pk")), None)
        if isinstance(pk, str):
            try:
                pk = json.loads(pk)
            except ValueError:
                pk = None
        return [str(k).casefold() for k in pk] if isinstance(pk, list) else []

    def _identifies(self, table_cf: str, column_cf: str) -> bool:
        """A unique column of the table, or its single-column primary key. In the knowledge store a
        column the profile has no verdict on (the Term mirror) is counted when its values are distinct now."""
        if self._table_pk(table_cf) == [column_cf]:
            return True
        rows = [c for k, c in self.cols.items() if k[1] == table_cf and c["name"].casefold() == column_cf]
        if any(c.get("is_unique") for c in rows):
            return True
        if self.history is None or not rows or rows[0].get("is_unique") is not None:
            return False
        key = (table_cf, column_cf)
        if key not in self._distinct_now:
            name, table = exp.to_identifier(rows[0]["name"]), exp.to_identifier(rows[0]["table_name"])
            probe = exp.select(
                exp.EQ(this=exp.Count(this=exp.Star()), expression=exp.Count(this=exp.Distinct(expressions=[exp.column(name)])))
            ).from_(exp.Table(this=table))
            try:
                found = self._probe(probe)
                self._distinct_now[key] = bool(found and found[0] and found[0][0])
            except Exception:  # noqa: BLE001 - an unreadable probe is no evidence
                self._distinct_now[key] = False
        return self._distinct_now[key]

    def _one_row_per_key(self, analysis: Analysis, agg: dict[str, Any], many: str, one: str) -> bool:
        """Whether the aggregate's own scope fixes table *many* to at most one row per join key with
        *one*: a unique column of *many*, or every column of its composite primary key other than the
        join columns, set to a single literal (``= 1`` or ``IN (1)``), grouped by, or joined to a table
        that the scope fixes to one row (``t.name = 'X'`` or GROUP BY t.id over a link table)."""
        many_cf, one_cf = many.casefold(), one.casefold()
        pinned_all = list(agg.get("pinned") or [])
        grouped = list(agg.get("group_columns") or [])
        fixed = pinned_all + grouped
        pinned = {p.column.casefold() for p in fixed if p.table.casefold() == many_cf}
        single = {p.table.casefold() for p in fixed if self._identifies(p.table.casefold(), p.column.casefold())}
        for a, b, _origin in analysis.joins:
            for x, y in ((a, b), (b, a)):
                y_table = y.table.casefold()
                if x.table.casefold() == many_cf and y_table not in (many_cf, one_cf) and (
                    y_table in single or any(g.table.casefold() == y_table and g.column.casefold() == y.column.casefold() for g in grouped)
                ):
                    pinned.add(x.column.casefold())
        if not pinned:
            return False
        rows = [c for k, c in self.cols.items() if k[1] == many_cf]
        if any(c.get("is_unique") and c["name"].casefold() in pinned for c in rows):
            return True
        pk = self._table_pk(many_cf)
        if len(pk) < 2:
            return False
        joined = set()
        for a, b, _origin in analysis.joins:
            for x, y in ((a, b), (b, a)):
                if x.table.casefold() == many_cf and y.table.casefold() == one_cf:
                    joined.add(x.column.casefold())
        rest = {str(k).casefold() for k in pk} - joined
        return bool(joined) and bool(rest) and rest <= pinned

    def _check_bridge_count(
        self,
        analysis: Analysis,
        agg: dict[str, Any],
        fanned: set[tuple[tuple[str, str], tuple[str, str]]],
        warnings: list[str],
        flagged: list[tuple[exp.Expression, tuple[str, str]]],
    ) -> None:
        """COUNT(*) over a knowledge table joined to a link table (passage_terms, term_sources): each
        row counts once per link, so a passage about two concepts counts twice. Only in the knowledge
        store, where a link table is always a many-to-many bridge and COUNT(*) means its entities."""
        node = agg.get("node")
        if self.history is None or agg["function"] != "COUNT" or node is None or not isinstance(node.this, exp.Star):
            return
        select = node.find_ancestor(exp.Select)
        if select is None:
            return
        scope = {t.casefold() for _, t in agg["scope_tables"]}
        links = [(one, many) for one, many in sorted(fanned)
                 if many[1].casefold() in scope and one[1].casefold() in scope and len(self._table_pk(many[1].casefold())) >= 2]
        if not links:
            return
        tables = {t.name.casefold(): t for t in select.find_all(exp.Table) if t.find_ancestor(exp.Select) is select}
        first = select.args.get("from_")
        counted = first.this.name.casefold() if first is not None and isinstance(first.this, exp.Table) else ""
        if counted not in {one[1].casefold() for one, _ in links}:
            # FROM the link table itself: the rows counted are those of the one parent no condition narrows.
            narrowed = {p.table.casefold() for p in agg.get("pinned") or []} | {
                f["column"].table.casefold() for f in analysis.string_filters + analysis.numeric_filters}
            free = {one[1].casefold() for one, _ in links} - narrowed
            if len(free) != 1:
                return
            counted = free.pop()
        for one_side, many_side in links:
            if one_side[1].casefold() != counted or self._one_row_per_key(analysis, agg, many_side[1], one_side[1]):
                continue
            key = self._table_pk(counted)
            alias = tables[counted].alias_or_name if counted in tables else one_side[1]
            fix = f" Count each {one_side[1]} row once: COUNT(DISTINCT {alias}.{key[0]})." if len(key) == 1 else ""
            log.info("validate: COUNT(*) over %s repeats per %s link row", one_side[1], many_side[1])
            warnings.append(
                f"Fan-out: COUNT(*) counts {one_side[1]} rows, but {one_side[1]} is joined one-to-many to the link table "
                f"{many_side[1]}, so each {one_side[1]} row is counted once per matching {many_side[1]} row.{fix}"
            )
            flagged.append((node, one_side))
            return

    @staticmethod
    def _branch(edges: dict[str, set[str]], start: str, parent: str, scope: set[str]) -> set[str]:
        """Tables reachable from *start* without going back through *parent*."""
        seen, queue = {start}, [start]
        while queue:
            for nxt in edges.get(queue.pop(), ()):
                if nxt != parent and nxt in scope and nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        return seen

    # --------------------------------------------------------------- literals
    def _check_string_literals(self, analysis: Analysis, warnings: list[str]) -> None:
        checked: set[tuple[str, str, str]] = set()
        for f in analysis.string_filters:
            col = self._col(f["column"])
            if not col or col.get("pii"):
                continue  # a PII column's values are never probed: a match would confirm one
            for value in f["values"][:10]:
                key = (col["id"], f["op"], value, bool(f.get("negated")))
                if key in checked:
                    continue
                checked.add(key)
                if f["op"] in ("LIKE", "ILIKE"):
                    if not f.get("negated"):
                        self._check_like(col, value, f["op"], warnings)
                elif f["op"] in ("EQ", "IN", "NEQ"):
                    # x <> 'VOID' where only 'void' is stored excludes nothing, as x = 'VOID' matches nothing.
                    self._check_equals(col, value, warnings, negated=bool(f.get("negated")) or f["op"] == "NEQ")

    def _check_list_columns(self, analysis: Analysis, warnings: list[str]) -> None:
        """= or IN against a column whose values are lists ('vegan, nut-free') only matches whole lists."""
        seen: set[str] = set()
        for f in analysis.string_filters:
            col = self._col(f["column"])
            if not col or not col.get("list_separator") or f["op"] not in ("EQ", "IN") or col["id"] in seen:
                continue
            seen.add(col["id"])
            sep = col["list_separator"]
            name = f"{col['table_name']}.{col['name']}"
            item = (f["values"] or ["item"])[0]
            warnings.append(
                f"{name} holds '{sep}'-separated lists, so {name} = '{item}' only matches rows whose whole list is "
                f"'{item}'. To match the item inside lists, use instr('{sep}' || replace({col['name']}, ' ', '') || "
                f"'{sep}', '{sep}{item.replace(' ', '')}{sep}') > 0."
            )

    def _check_equals(self, col: dict[str, Any], value: str, warnings: list[str], *, negated: bool = False) -> None:
        where = exp.EQ(this=qcol(col["name"]), expression=literal(value))
        try:
            if self._probe(exp.select(exp.Literal.number(1)).from_(self._table_expr(col)).where(where).limit(1)):
                return
        except Exception:  # noqa: BLE001
            return
        suggestions = self._near_values(col, value)
        name = f"{col['table_name']}.{col['name']}"
        if suggestions:
            note = " They are stored as numbers: compare without quotes." if all(_is_number(s) for s in suggestions) else ""
            warnings.append(f"No row has {name} = '{value}'. Close real values: {', '.join(repr(s) for s in suggestions)}.{note}")
        elif not negated:
            warnings.append(f"No row has {name} = '{value}', and no similar value was found. An empty result may be correct; use lookup_values to check.")

    def _check_like(self, col: dict[str, Any], pattern: str, op: str, warnings: list[str]) -> None:
        node = exp.Like if op == "LIKE" else exp.ILike
        where = node(this=qcol(col["name"]), expression=literal(pattern))
        try:
            if self._probe(exp.select(exp.Literal.number(1)).from_(self._table_expr(col)).where(where).limit(1)):
                return
        except Exception:  # noqa: BLE001
            return
        lowered = exp.Like(
            this=exp.Lower(this=exp.cast(qcol(col["name"]), "TEXT")), expression=literal(pattern.lower())
        )
        try:
            rows = self._probe(exp.select(qcol(col["name"])).distinct().from_(self._table_expr(col)).where(lowered).limit(5))
        except Exception:  # noqa: BLE001
            rows = []
        name = f"{col['table_name']}.{col['name']}"
        if rows:
            warnings.append(f"{name} {op} '{pattern}' matches nothing, but it matches case-insensitively: {', '.join(repr(r[0]) for r in rows)}.")
        else:
            warnings.append(f"{name} {op} '{pattern}' matches no rows.")

    def _near_values(self, col: dict[str, Any], value: str) -> list[Any]:
        table = self._table_expr(col)
        try:
            rows = self._probe(
                exp.select(qcol(col["name"])).distinct().from_(table)
                .where(exp.Not(this=exp.Is(this=qcol(col["name"]), expression=exp.Null())))
                .limit(LOW_CARD_THRESHOLD + 1)
            )
        except Exception:  # noqa: BLE001
            rows = []
        values = [r[0] for r in rows if isinstance(r[0], str)]
        if values and len(rows) <= LOW_CARD_THRESHOLD:
            lower_map = {v.casefold().strip(): v for v in values}
            if value.casefold().strip() in lower_map:
                return [lower_map[value.casefold().strip()]]
            words = re.findall(r"\w+", value.casefold())
            if words:
                containing = [v for v in values if all(w in v.casefold() for w in words)]
                if containing:
                    return containing[:3]
            close = difflib.get_close_matches(value, values, n=3, cutoff=CLOSE_MATCH_CUTOFF)
            if close:
                return close
            contains = [v for v in values if value.casefold() in v.casefold()]
            return contains[:3]
        # High cardinality: point-probe case/whitespace variants only.
        normalized = exp.EQ(
            this=exp.Lower(this=exp.Trim(this=exp.cast(qcol(col["name"]), "TEXT"))),
            expression=literal(value.strip().lower()),
        )
        try:
            rows = self._probe(exp.select(qcol(col["name"])).distinct().from_(table).where(normalized).limit(3))
            if rows:
                return [r[0] for r in rows]
            like = exp.Like(
                this=exp.Lower(this=exp.cast(qcol(col["name"]), "TEXT")), expression=literal(f"%{value.strip().lower()}%")
            )
            rows = self._probe(exp.select(qcol(col["name"])).distinct().from_(table).where(like).limit(3))
            return [r[0] for r in rows]
        except Exception:  # noqa: BLE001
            return []

    def _check_numeric_scale(self, analysis: Analysis, warnings: list[str]) -> None:
        seen: set[str] = set()
        for f in analysis.numeric_filters:
            if f["op"] not in ("GT", "GTE", "LT", "LTE", "BETWEEN"):
                continue
            col = self._col(f["column"])
            if not col or col["id"] in seen:
                continue
            seen.add(col["id"])
            rng = self._range(col)
            if rng is None:
                continue
            lo, hi = rng
            for v in f["values"]:
                if lo <= v <= hi:
                    continue
                if lo <= v / 100 <= hi and hi <= 1.5:
                    warnings.append(
                        f"{f['sql']}: {col['table_name']}.{col['name']} ranges {lo}–{hi}, so {v} looks like a percent "
                        f"against a 0–1 fraction. Did you mean {v / 100:g}?"
                    )
                elif lo <= v * 100 <= hi and hi > 1.5 and v < 1:
                    warnings.append(
                        f"{f['sql']}: {col['table_name']}.{col['name']} ranges {lo}–{hi}, so {v} looks like a fraction "
                        f"against a percent column. Did you mean {v * 100:g}?"
                    )
                else:
                    warnings.append(f"{f['sql']}: the value {v} is outside the column's range {lo}–{hi}.")

    def _range(self, col: dict[str, Any]) -> tuple[float, float] | None:
        """The column's numeric min and max in the data, probed once per validation."""
        if col.get("pii"):
            return None
        if col["id"] not in self._ranges:
            try:
                rows = self._probe(
                    exp.select(exp.Min(this=qcol(col["name"])), exp.Max(this=qcol(col["name"]))).from_(self._table_expr(col))
                )
                lo, hi = rows[0] if rows else (None, None)
            except Exception:  # noqa: BLE001
                lo = hi = None
            ok = all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (lo, hi))
            self._ranges[col["id"]] = (lo, hi) if ok else None
        return self._ranges[col["id"]]

    def _check_question_percents(self, analysis: Analysis, question: str, warnings: list[str]) -> None:
        """A percentage in the question compared at the wrong scale, where the value still fits the column.

        "below 0.18%" written as `rate < 0.18` against a 0-1 fraction column passes the range check
        (0.18 is a valid fraction) but means 18%. Likewise "18%" written as 0.18 against a column that
        stores percents. The range check above catches the values that fall outside the column.
        """
        percents = {float(m.group(1)) for m in _QUESTION_PERCENT.finditer(question)}
        percents.discard(0.0)
        if not percents:
            return
        done: set[tuple[str, float]] = set()
        for f in analysis.numeric_filters:
            col = self._col(f["column"])
            rng = self._range(col) if col else None
            if rng is None:
                continue
            lo, hi = rng
            name = f"{col['table_name']}.{col['name']}"
            fraction = lo >= 0 and hi <= 1.5
            percent_named = any(k in col["name"].casefold() for k in ("pct", "percent", "%"))
            for v in f["values"]:
                if not isinstance(v, (int, float)) or not lo <= v <= hi or (col["id"], v) in done:
                    continue
                for p in percents:
                    if fraction and _same(v, p) and not _same(v, p / 100):
                        done.add((col["id"], v))
                        warnings.append(
                            f"{f['sql']}: the question says {p:g}%, but {name} holds fractions from {lo:g} to {hi:g}, "
                            f"so {p:g}% is {p / 100:g}. Did you mean {p / 100:g}?"
                        )
                    elif percent_named and not fraction and hi <= 100 and _same(v, p / 100) and not _same(v, p):
                        done.add((col["id"], v))
                        warnings.append(
                            f"{f['sql']}: the question says {p:g}%, but {name} holds percents from {lo:g} to {hi:g}, "
                            f"so {p:g}% is {p:g}. Did you mean {p:g}?"
                        )

    def _dry_run(self, tree: exp.Expression, errors: list[str]) -> None:
        try:
            self.run(limited(tree, 0, self.dialect).sql(dialect=self.dialect))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"The database rejected the query: {str(getattr(exc, 'orig', None) or exc).splitlines()[0][:400]}")

    # ----------------------------------------------------------- empty result
    def diagnose_empty_result(
        self,
        tree: exp.Expression,
        *,
        aggregate: bool = False,
        existing_warnings: list[str] | None = None,
    ) -> list[str]:
        """Probe single-table WHERE/HAVING literal filters alone when a query returns 0 rows
        (or an ungrouped aggregate over 0 rows).

        Adapts Auto Ontology's ``empty_result`` diagnostics: catches out-of-range dates/strings,
        unmatched numeric equalities, expression-wrapped filters (e.g. ``strftime``), and
        literal-vs-column type mismatches while skipping PII columns and negated/multi-table
        predicates. For an aggregate over 0 rows, emits warnings only when at least one filter
        matches 0 rows on its own.
        """
        filters = self._extract_empty_result_filters(tree)[:_MAX_EMPTY_RESULT_FILTERS]
        if not filters:
            return []
        prior = existing_warnings or []
        zero_warnings: list[str] = []
        matched_alone: list[str] = []
        for f in filters:
            shown = f.predicate.sql(dialect=self.dialect)
            alone_query = exp.select(exp.Literal.number(1)).from_(f.table_expr.copy()).where(f.predicate.copy()).limit(1)
            try:
                alone_rows = self._probe(alone_query)
            except Exception:  # noqa: BLE001
                continue
            if alone_rows:
                matched_alone.append(shown)
                continue
            if self._already_diagnosed(f, shown, prior):
                continue
            warning = self._diagnose_unmatched_filter(f, shown)
            if warning:
                zero_warnings.append(warning)
        if zero_warnings:
            return zero_warnings
        if not aggregate and matched_alone and not any(self._mentions_filter_miss(w) for w in prior):
            return [
                f"Each filter matches rows on its own ({'; '.join(matched_alone)}), "
                "so the rows drop out where the filters or joins meet."
            ]
        return []

    def _extract_empty_result_filters(self, tree: exp.Expression) -> list[_EmptyResultFilter]:
        derived = {cte.alias_or_name.casefold() for cte in tree.find_all(exp.CTE) if cte.alias_or_name}
        seen: set[int] = set()
        out: list[_EmptyResultFilter] = []
        for clause in tree.find_all(exp.Where, exp.Having):
            for node in clause.find_all(*_EMPTY_EQUALITY, *_EMPTY_RANGE, *_EMPTY_PATTERN, bfs=False):
                if id(node) in seen or _is_negated(node):
                    continue
                seen.add(id(node))
                sides = _split_filter(node)
                if sides is None:
                    continue
                subject, literals = sides
                if subject.find(exp.Column) is None or subject.find(*_NOT_PROBED_ALONE):
                    continue
                if _reads_output_alias(subject, node):
                    continue
                resolved = self._resolve_filter_table(subject, node, derived)
                if resolved is None:
                    continue
                schema, table_name, probe_table = resolved
                if self._subject_reads_pii(subject, schema, table_name):
                    continue
                bare_col = subject.name if isinstance(subject, exp.Column) else None
                out.append(
                    _EmptyResultFilter(
                        predicate=node,
                        subject=subject,
                        literals=literals,
                        table_expr=probe_table,
                        table_name=table_name,
                        bare_column=bare_col,
                    )
                )
        return out

    def _resolve_filter_table(
        self,
        subject: exp.Expression,
        predicate: exp.Expression,
        derived: set[str],
    ) -> tuple[str, str, exp.Table] | None:
        select = predicate.find_ancestor(exp.Select)
        if select is None:
            return None
        from_ = select.args.get("from_") or select.args.get("from")
        sources = [from_.this] if from_ is not None else []
        sources += [join.this for join in select.args.get("joins") or []]
        tables = [
            s for s in sources if isinstance(s, exp.Table) and s.name and s.name.casefold() not in derived
        ]
        by_alias = {t.alias_or_name.casefold(): t for t in tables}
        owners: set[int] = set()
        owner: exp.Table | None = None
        for col in subject.find_all(exp.Column):
            if col.table:
                found = by_alias.get(col.table.casefold())
            elif len(sources) == 1 and len(tables) == 1:
                found = tables[0]
            else:
                having = [t for t in tables if self._table_has_column(t, col.name)]
                found = having[0] if len(having) == 1 else None
            if found is None:
                return None
            owners.add(id(found))
            owner = found
        if owner is None or len(owners) != 1:
            return None
        resolved = self._lookup_catalog_table(owner)
        if resolved is None:
            return None
        schema, table_name = resolved
        probe_table = qtable(schema or None, table_name)
        if owner.alias:
            alias_ident = owner.args.get("alias")
            quoted = bool(alias_ident is not None and getattr(alias_ident.this, "quoted", False))
            probe_table = probe_table.as_(exp.to_identifier(owner.alias, quoted=quoted))
        return schema, table_name, probe_table

    def _lookup_catalog_table(self, table: exp.Table) -> tuple[str, str] | None:
        schema_cf = (table.db or "").casefold()
        name_cf = table.name.casefold()
        hit = self.tables.get((schema_cf, name_cf))
        if hit is not None:
            return hit
        if not schema_cf:
            matches = [v for k, v in self.tables.items() if k[1] == name_cf]
            if len(matches) == 1:
                return matches[0]
        return None

    def _table_has_column(self, table: exp.Table, column_name: str) -> bool:
        resolved = self._lookup_catalog_table(table)
        if resolved is None:
            return False
        schema, table_name = resolved
        return (schema.casefold(), table_name.casefold(), column_name.casefold()) in self.cols

    def _subject_reads_pii(self, subject: exp.Expression, schema: str, table_name: str) -> bool:
        schema_cf, table_cf = schema.casefold(), table_name.casefold()
        for col in subject.find_all(exp.Column):
            meta = self.cols.get((schema_cf, table_cf, col.name.casefold()))
            if meta is None and not schema_cf:
                matches = [c for k, c in self.cols.items() if k[1] == table_cf and k[2] == col.name.casefold()]
                meta = matches[0] if len(matches) == 1 else None
            if meta and meta.get("pii"):
                return True
        return False

    def _already_diagnosed(self, f: _EmptyResultFilter, shown: str, prior: list[str]) -> bool:
        if f.bare_column is None or not prior:
            return False
        col_ref = f"{f.table_name}.{f.bare_column}"
        if isinstance(f.predicate, _EMPTY_RANGE):
            return any(w.startswith(f"{shown}:") for w in prior)
        if isinstance(f.predicate, _EMPTY_PATTERN):
            return any(col_ref in w and ("matches case-insensitively:" in w or "matches no rows." in w) for w in prior)
        if isinstance(f.predicate, _EMPTY_EQUALITY) and all(
            isinstance(v, exp.Literal) and v.is_string for v in f.literals
        ):
            return any(f"No row has {col_ref} =" in w and "Close real values:" in w for w in prior)
        return False

    @staticmethod
    def _mentions_filter_miss(warning: str) -> bool:
        return (
            warning.startswith("No row has ")
            or "matches no rows." in warning
            or "matches case-insensitively:" in warning
            or "is outside the column's range" in warning
        )

    def _diagnose_unmatched_filter(self, f: _EmptyResultFilter, shown: str) -> str:
        head = f"Filter {shown} matches no row of {f.table_name} on its own."
        subject = f.subject.copy()
        plain = all(isinstance(v, exp.Literal) for v in f.literals)
        if isinstance(f.predicate, _EMPTY_EQUALITY) and plain:
            texts = [exp.Literal.string(str(v.this).strip().lower()) for v in f.literals]
            as_text = exp.Lower(this=exp.Trim(this=exp.cast(subject.copy(), "TEXT")))
            q = (
                exp.select(subject.copy())
                .distinct()
                .from_(f.table_expr.copy())
                .where(exp.In(this=as_text, expressions=texts))
                .limit(_EMPTY_RESULT_SAMPLE_LIMIT + 1)
            )
            try:
                rows = self._probe(q)
            except Exception:  # noqa: BLE001
                rows = []
            values = [r[0] for r in rows if r]
            if values:
                return (
                    f"{head} Stored values equal to it as text, ignoring case: "
                    f"{_render_values(values)}.{_type_mismatch_note(f.literals, values)}"
                )
        if isinstance(f.predicate, _EMPTY_RANGE):
            q = (
                exp.select(exp.Min(this=subject.copy()), exp.Max(this=subject.copy()))
                .from_(f.table_expr.copy())
                .where(exp.Not(this=exp.Is(this=subject.copy(), expression=exp.Null())))
                .limit(1)
            )
            try:
                rows = self._probe(q)
            except Exception:  # noqa: BLE001
                return f"{head} Its stored range could not be read."
            lo, hi = (rows[0][0], rows[0][1]) if rows and len(rows[0]) >= 2 else (None, None)
            if lo is None:
                return f"{head} It has no stored non-NULL values."
            note = _type_mismatch_note(f.literals, [lo, hi])
            return f"{head} Stored range: {_format_value(lo)} to {_format_value(hi)}.{note}"
        q = (
            exp.select(subject.copy())
            .distinct()
            .from_(f.table_expr.copy())
            .where(exp.Not(this=exp.Is(this=subject.copy(), expression=exp.Null())))
            .limit(_EMPTY_RESULT_SAMPLE_LIMIT + 1)
        )
        try:
            rows = self._probe(q)
        except Exception:  # noqa: BLE001
            return f"{head} Its stored values could not be read."
        values = [r[0] for r in rows if r]
        if not values:
            return f"{head} It has no stored non-NULL values."
        return f"{head} Stored values: {_render_values(values)}.{_type_mismatch_note(f.literals, values)}"

    # -------------------------------------------------------------- grounding
    def grounding(self, analysis: Analysis, sql: str) -> dict[str, Any]:
        terms: dict[str, dict[str, Any]] = {}
        unmodeled = []
        for p in analysis.columns:
            col = self._col(p)
            if not col or col.get("pseudo"):
                continue
            attrs = self.attr_by_column.get(col["id"], [])
            if not attrs and col["id"] not in self.rel_columns and not col["name"].startswith("_"):
                unmodeled.append(f"{col['table_name']}.{col['name']}")
            for a in attrs:
                # Two datasources can each have a Term of the same name with its own review status:
                # key by the Term itself, never by its name alone.
                key = a.get("term_id") or (a.get("schema_name") or "", a["term_name"])
                t = terms.get(key)
                if t is None:
                    t = {"term": a["term_name"], "status": a["term_status"], "attributes": []}
                    if self.cross_source and a.get("schema_name"):
                        t["datasource"] = a["schema_name"]
                    terms[key] = t
                if a["display_name"] not in t["attributes"]:
                    t["attributes"].append(a["display_name"])
        normalized = " ".join(sql.split()).casefold()
        read = {(p.table.casefold(), p.column.casefold()) for p in analysis.columns}
        used_sql_attrs = []
        for s in self.sql_attributes:
            expr = " ".join((s["expression"] or "").split()).casefold()
            if s["kind"] in ("measure", "filter", "dimension") and expr and not self._reads_attribute_source(s, analysis):
                log.debug("grounding: %s.%s skipped, the query does not read it from %s", s["term_name"], s["name"], s.get("schema_name"))
                continue
            if s["kind"] in ("measure", "filter", "dimension") and expr and expr in normalized:
                used_sql_attrs.append({"term": s["term_name"], "name": s["name"], "status": s["status"]})
            elif s["kind"] in ("measure", "filter", "dimension") and expr:
                bare = _strip_qualifiers(s["expression"], self.dialect)
                # The same text with aliases instead of table names only counts when the query reads the
                # attribute's own columns: COUNT(DISTINCT a.user_id) over another table is not this measure.
                columns = self._attribute_columns(s)
                if bare and columns and columns <= read and bare in _strip_qualifiers(sql, self.dialect, whole=True):
                    used_sql_attrs.append({"term": s["term_name"], "name": s["name"], "status": s["status"]})
        candidates: list[dict[str, Any]] = []
        for s in self.sql_attributes:
            if s.get("kind") == "query" and s.get("status") != "deprecated" and (s.get("expression") or "").strip():
                candidates.append(
                    {
                        "id": s.get("id") or f"{s['term_name']}:{s['name']}",
                        "source": "sql_attribute",
                        "term": s["term_name"],
                        "name": s["name"],
                        "status": s.get("status") or "draft",
                        "sql": s["expression"],
                    }
                )
        for ex in self.example_queries:
            if (ex.get("sql") or "").strip():
                candidates.append(
                    {
                        "id": ex.get("id") or ex.get("question") or "",
                        "source": "example_query",
                        "name": ex.get("question") or ex.get("name") or "",
                        "sql": ex["sql"],
                    }
                )
        saved_queries = provenance.classify_saved_queries(sql, candidates, self.dialect, include_retrieved=False)
        for sq in saved_queries:
            if sq.get("source") == "sql_attribute":
                used_sql_attrs.append(
                    {
                        "term": sq["term"],
                        "name": sq["name"],
                        "status": sq["status"],
                        "stage": sq["stage"],
                        "fingerprint": sq["fingerprint"],
                    }
                )
        return {
            "terms": list(terms.values()),
            "draft_terms": sorted({t["term"] for t in terms.values() if t["status"] != "certified"}),
            "sql_attributes": used_sql_attrs,
            "saved_queries": saved_queries,
            "unmodeled_columns": sorted(set(unmodeled)),
        }


    def _reads_attribute_source(self, s: dict[str, Any], analysis: Analysis) -> bool:
        """Cross-source only: whether the query reads the SQL attribute's columns from the attribute's
        own datasource, so a measure on baseline.ledger never grounds a sum over forecast.ledger."""
        source = (s.get("schema_name") or "").casefold()
        if not self.cross_source or not source:
            return True
        read = {(p.schema.casefold(), p.table.casefold(), p.column.casefold()) for p in analysis.columns}
        columns = self._attribute_columns(s)
        if columns:
            return all((source, table, column) in read for table, column in columns)
        return any(p.schema.casefold() == source for p in analysis.columns)

    def _attribute_columns(self, s: dict[str, Any]) -> set[tuple[str, str]]:
        """(table, column) pairs a measure, filter or dimension reads; unqualified columns belong to its Term's table."""
        try:
            tree = sqlglot.parse_one(f"SELECT {s['expression']}", read=self.dialect)
        except Exception:  # noqa: BLE001
            return set()
        own = self.table_name_by_id.get(s.get("primary_table_id"))
        out = set()
        for col in tree.find_all(exp.Column):
            table = col.table or own
            if not table:
                return set()
            out.add((table.casefold(), col.name.casefold()))
        return out


def _strip_qualifiers(sql: str, dialect: str | None, whole: bool = False) -> str:
    """Expression text with table qualifiers removed, for loose matching."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect) if whole else sqlglot.parse_one(f"SELECT {sql}", read=dialect)
    except Exception:
        return ""
    tree = tree.copy()
    for col in tree.find_all(exp.Column):
        col.set("table", None)
    text = tree.sql(dialect=dialect)
    if not whole and text.upper().startswith("SELECT "):
        text = text[7:]
    return " ".join(text.split()).casefold()


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def _is_number(value: Any) -> bool:
    return isinstance(value, numbers.Number) and not isinstance(value, bool)


def _is_value_expr(node: exp.Expression | None) -> bool:
    return (
        node is not None
        and not isinstance(node, exp.Null)
        and not node.find(exp.Column, *_NOT_PROBED_ALONE)
    )


def _is_negated(node: exp.Expression) -> bool:
    if node.args.get("negate"):
        return True
    parent = node.parent
    while parent is not None and not isinstance(parent, (exp.Where, exp.Having)):
        if isinstance(parent, exp.Not):
            return True
        parent = parent.parent
    return False


def _reads_output_alias(subject: exp.Expression, predicate: exp.Expression) -> bool:
    select = predicate.find_ancestor(exp.Select)
    if select is None:
        return False
    outputs = {
        e.alias.casefold()
        for e in select.expressions
        if e.alias and not (isinstance(e.this, exp.Column) and e.this.name.casefold() == e.alias.casefold())
    }
    return any(not col.table and col.name.casefold() in outputs for col in subject.find_all(exp.Column))


def _split_filter(node: exp.Expression) -> tuple[exp.Expression, list[exp.Expression]] | None:
    if isinstance(node, (exp.In, exp.Between)) and _is_value_expr(node.this):
        return None
    if isinstance(node, exp.In):
        values = list(node.expressions or [])
        if node.args.get("query") or not values or not all(_is_value_expr(v) for v in values):
            return None
        return node.this, values
    if isinstance(node, exp.Between):
        low, high = node.args.get("low"), node.args.get("high")
        return (node.this, [low, high]) if _is_value_expr(low) and _is_value_expr(high) else None
    left, right = node.this, node.expression
    if _is_value_expr(right) and not _is_value_expr(left):
        return left, [right]
    if _is_value_expr(left) and right is not None and not _is_value_expr(right):
        return right, [left]
    return None


def _format_value(value: Any) -> str:
    if isinstance(value, str):
        text = "'" + value.replace("'", "''") + "'"
    else:
        text = "NULL" if value is None else str(value)
    return text if len(text) <= _MAX_VALUE_CHARS else text[: _MAX_VALUE_CHARS - 1] + "…"


def _render_values(values: list[Any]) -> str:
    shown = ", ".join(_format_value(v) for v in values[:_EMPTY_RESULT_SAMPLE_LIMIT])
    return shown + (", …" if len(values) > _EMPTY_RESULT_SAMPLE_LIMIT else "")


def _type_mismatch_note(literals: list[exp.Expression], values: list[Any]) -> str:
    plain = [v for v in literals if isinstance(v, exp.Literal)]
    if not values or len(plain) != len(literals):
        return ""
    if all(v.is_string for v in plain) and all(_is_number(v) for v in values):
        return " They are stored as numbers: compare without quotes."
    if not any(v.is_string for v in plain) and all(isinstance(v, str) for v in values):
        return " They are stored as text: quote the value."
    return ""
