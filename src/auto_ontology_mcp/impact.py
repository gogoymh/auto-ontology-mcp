"""Change detection, deduplication, change history, impact analysis, and selective revalidation.

Detects:
- Document revisions and re-ingestion (SHA-256 content hash deduplication; in-place passage replacement)
- Database schema changes (added/removed/changed tables and columns)
- Metric / Term definition edits (SQL attribute expression or Term definition updates)

Traces impacted facts, saved example queries, golden queries, and saved reports, and selectively
revalidates only the impacted items.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from . import vault
from .errors import OntologyError
from .knowledge import SOURCES_TABLE
from .sqlcheck import SqlGuardError, guard_readonly
from .store import new_id, now
from .textindex import MAX_PASSAGES

if TYPE_CHECKING:  # pragma: no cover
    from .service import OntologyService

logger = logging.getLogger(__name__)


def _content_hash(source: dict[str, Any], passages: list[dict[str, Any]]) -> str:
    payload = {
        "title": source.get("title"),
        "uri": source.get("uri"),
        "original_text": source.get("original_text") or "",
        "content": source.get("content") or "",
        "passages": [
            {"heading": p.get("heading"), "kind": p.get("kind", "quote"), "text": p.get("text"), "locator": p.get("locator")}
            for p in passages
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _record_change_event(
    svc: "OntologyService",
    kind: str,
    target: str,
    summary: str,
    *,
    datasource_id: str | None = None,
    diff: dict[str, Any] | None = None,
    impact: dict[str, Any] | None = None,
) -> str:
    eid = new_id("chg")
    svc.store.insert(
        "change_event",
        {
            "id": eid,
            "kind": kind,
            "datasource_id": datasource_id,
            "target": target,
            "summary": summary,
            "diff": diff or {},
            "impact": impact or {},
            "created_at": now(),
        },
    )
    svc.store.log("change_event", eid, kind, {"target": target, "summary": summary})
    return eid


def list_change_events(svc: "OntologyService", *, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    if kind:
        return svc.store.all(
            "SELECT * FROM change_event WHERE kind = ? ORDER BY created_at DESC LIMIT ?",
            (kind, int(limit)),
        )
    return svc.store.all("SELECT * FROM change_event ORDER BY created_at DESC LIMIT ?", (int(limit),))


def register_report(
    svc: "OntologyService",
    name: str,
    sql: str,
    *,
    datasource: str | None = None,
    question: str | None = None,
    terms: list[str] | None = None,
    policy: str = "report",
) -> dict[str, Any]:
    """Register or update a named report so impact analysis can trace and selectively revalidate it."""
    ds = svc.ds(datasource)
    label = " ".join((name or "").split())
    if not label:
        raise OntologyError("Report name is required.")
    try:
        guard_readonly(sql, svc.dialect(ds))
    except SqlGuardError as exc:
        raise OntologyError(str(exc)) from exc
    prev = svc.store.one(
        "SELECT * FROM saved_report WHERE datasource_id = ? AND name = ?",
        (ds["id"], label),
    )
    ts = now()
    if prev:
        rid = prev["id"]
        svc.store.update(
            "saved_report",
            rid,
            {"question": question, "sql": sql.strip(), "terms": terms or [], "policy": policy, "updated_at": ts},
        )
    else:
        rid = new_id("rpt")
        svc.store.insert(
            "saved_report",
            {
                "id": rid,
                "datasource_id": ds["id"],
                "name": label,
                "question": question,
                "sql": sql.strip(),
                "terms": terms or [],
                "policy": policy,
                "created_at": ts,
                "updated_at": ts,
            },
        )
    return {"id": rid, "name": label, "datasource": ds["name"], "policy": policy}


def _tokens_match(text: str, targets: set[str]) -> bool:
    if not targets or not text:
        return False
    low = text.lower()
    for t in targets:
        if not t:
            continue
        if re.search(rf"(?<![a-z0-9_]){re.escape(t.lower())}(?![a-z0-9_])", low):
            return True
    return False


def analyze_impact(
    svc: "OntologyService",
    *,
    datasource: str | None = None,
    tables: list[str] | None = None,
    columns: list[str] | None = None,
    terms: list[str] | None = None,
    source_id: int | None = None,
) -> dict[str, Any]:
    """Find all facts, example queries, golden queries, and saved reports impacted by a change."""
    ds_filter = svc.ds(datasource) if datasource else None
    table_set = {t.strip().lower() for t in (tables or []) if t and t.strip()}
    col_set = {c.strip().lower() for c in (columns or []) if c and c.strip()}
    term_set = {t.strip().lower() for t in (terms or []) if t and t.strip()}
    sql_tokens = table_set | col_set

    impacted_facts: list[dict[str, Any]] = []
    if source_id is not None and svc.knowledge.ds(create=False) is not None and svc.knowledge.path.exists():
        kds = svc.knowledge.ds(create=False)
        with svc.knowledge._write() as con:
            passages = con.execute(
                "SELECT id, heading, locator FROM passages WHERE source_id = ?", (int(source_id),)
            ).fetchall()
            for p in passages:
                impacted_facts.append({"kind": "passage", "id": p["id"], "heading": p["heading"], "locator": p["locator"]})
            for tbl in svc.knowledge.fact_tables(kds):
                if tbl in ("passages", "term_relations"):
                    continue
                try:
                    rows = con.execute(f'SELECT id FROM "{tbl}" WHERE _source_id = ?', (int(source_id),)).fetchall()
                    for r in rows:
                        impacted_facts.append({"kind": "record", "table": tbl, "id": r["id"]})
                except Exception:  # noqa: BLE001
                    continue
        rels = svc.store.all("SELECT id, relation FROM term_relation WHERE source_id = ?", (int(source_id),))
        for r in rels:
            impacted_facts.append({"kind": "term_relation", "id": r["id"], "relation": r["relation"]})

    # If terms are named, also collect term_relations involving them.
    if term_set:
        all_terms = svc.store.all("SELECT id, name FROM term")
        t_ids = {t["id"] for t in all_terms if t["name"].lower() in term_set}
        if t_ids:
            marks = ",".join("?" for _ in t_ids)
            rels = svc.store.all(
                f"SELECT id, relation FROM term_relation WHERE source_term_id IN ({marks}) OR target_term_id IN ({marks})",
                (*t_ids, *t_ids),
            )
            for r in rels:
                impacted_facts.append({"kind": "term_relation", "id": r["id"], "relation": r["relation"]})

    ds_clause = "WHERE g.datasource_id = ?" if ds_filter else ""
    ds_params = (ds_filter["id"],) if ds_filter else ()

    golden_rows = svc.store.all(
        f"SELECT g.*, d.name AS datasource FROM golden_query g JOIN datasource d ON d.id = g.datasource_id {ds_clause}",
        ds_params,
    )
    impacted_golden = [
        {"id": g["id"], "name": g["name"], "datasource": g["datasource"]}
        for g in golden_rows
        if _tokens_match(g["sql"], sql_tokens | term_set) or _tokens_match(g["name"], term_set)
    ]

    ex_clause = "WHERE e.datasource_id = ?" if ds_filter else ""
    example_rows = svc.store.all(
        f"SELECT e.*, d.name AS datasource FROM example_query e JOIN datasource d ON d.id = e.datasource_id {ex_clause}",
        ds_params,
    )
    impacted_examples = [
        {"id": e["id"], "question": e["question"], "datasource": e["datasource"], "sql": e["sql"]}
        for e in example_rows
        if _tokens_match(e["sql"], sql_tokens | term_set) or _tokens_match(e["question"], term_set)
    ]

    rpt_clause = "WHERE r.datasource_id = ?" if ds_filter else ""
    report_rows = svc.store.all(
        f"SELECT r.*, d.name AS datasource FROM saved_report r JOIN datasource d ON d.id = r.datasource_id {rpt_clause}",
        ds_params,
    )
    impacted_reports = []
    for r in report_rows:
        r_terms = {t.lower() for t in (r.get("terms") or [])}
        if (
            _tokens_match(r["sql"], sql_tokens | term_set)
            or _tokens_match(r.get("question") or "", term_set)
            or bool(r_terms & term_set)
        ):
            impacted_reports.append({
                "id": r["id"],
                "name": r["name"],
                "datasource": r["datasource"],
                "policy": r.get("policy", "report"),
                "sql": r["sql"],
                "question": r.get("question"),
            })

    return {
        "facts": impacted_facts,
        "example_queries": impacted_examples,
        "golden_queries": impacted_golden,
        "reports": impacted_reports,
        "totals": {
            "facts": len(impacted_facts),
            "example_queries": len(impacted_examples),
            "golden_queries": len(impacted_golden),
            "reports": len(impacted_reports),
            "total_reports_registered": len(report_rows),
            "total_golden_registered": len(golden_rows),
        },
    }


def revalidate_impacted(svc: "OntologyService", impact: dict[str, Any]) -> dict[str, Any]:
    """Selectively revalidate ONLY the impacted golden queries, example queries, and reports."""
    golden_names = [g["name"] for g in impact.get("golden_queries", [])]
    golden_results = svc.staging.run_golden(names=golden_names) if golden_names else []

    example_results = []
    for ex in impact.get("example_queries", []):
        chk = svc.validate_sql(ex["sql"], datasource=ex["datasource"], question=ex.get("question"))
        example_results.append({
            "id": ex["id"],
            "question": ex["question"],
            "datasource": ex["datasource"],
            "valid": chk["valid"],
            "errors": chk["errors"],
            "warnings": chk["warnings"],
        })

    report_results = []
    for rpt in impact.get("reports", []):
        res = svc.run_sql(
            rpt["sql"],
            question=rpt.get("question"),
            datasource=rpt["datasource"],
            policy=rpt.get("policy", "report"),
        )
        passed = not res.get("blocked", False)
        status = "ok" if passed else "blocked"
        svc.store.update(
            "saved_report",
            rpt["id"],
            {"last_verified_at": now(), "last_status": status, "updated_at": now()},
        )
        report_results.append({
            "id": rpt["id"],
            "name": rpt["name"],
            "datasource": rpt["datasource"],
            "passed": passed,
            "blocked": res.get("blocked", False),
            "errors": res.get("errors", []),
            "row_count": res.get("row_count", 0),
        })

    totals = impact.get("totals") or {}
    skipped_reports = max(0, int(totals.get("total_reports_registered", len(report_results))) - len(report_results))
    skipped_golden = max(0, int(totals.get("total_golden_registered", len(golden_results))) - len(golden_results))
    all_passed = (
        all(g["passed"] for g in golden_results)
        and all(e["valid"] for e in example_results)
        and all(r["passed"] for r in report_results)
    )
    return {
        "all_passed": all_passed,
        "golden_queries": golden_results,
        "example_queries": example_results,
        "reports": report_results,
        "skipped_unrelated": {"golden_queries": skipped_golden, "reports": skipped_reports},
    }


def require_change_target(
    tables: list[str] | None, columns: list[str] | None, terms: list[str] | None, source_id: int | None
) -> None:
    """Refuse an impact question that names nothing, which would otherwise report an empty impact."""
    has_tables = any(isinstance(t, str) and t.strip() for t in (tables or []))
    has_columns = any(isinstance(c, str) and c.strip() for c in (columns or []))
    has_terms = any(isinstance(t, str) and t.strip() for t in (terms or []))
    if not (has_tables or has_columns or has_terms or source_id is not None):
        raise OntologyError(
            "Name what changed: tables, columns ('table.column'), terms, or the source_id of a revised document."
        )


def revalidate_change(
    svc: "OntologyService",
    *,
    datasource: str | None = None,
    tables: list[str] | None = None,
    columns: list[str] | None = None,
    terms: list[str] | None = None,
    source_id: int | None = None,
) -> dict[str, Any]:
    """analyze_impact for one change, then revalidate only what it found."""
    require_change_target(tables, columns, terms, source_id)
    impact = analyze_impact(svc, datasource=datasource, tables=tables, columns=columns, terms=terms, source_id=source_id)
    result = revalidate_impacted(svc, impact)
    logger.info(
        "impact: revalidated %d golden, %d example, %d report(s); all_passed=%s",
        len(result["golden_queries"]), len(result["example_queries"]), len(result["reports"]), result["all_passed"],
    )
    return {"impact_totals": impact["totals"], **result}


def ingest_document_revision(
    svc: "OntologyService",
    source: dict[str, Any],
    passages: list[dict[str, Any]],
    *,
    entity: str | None = None,
    records: list[dict[str, Any]] | None = None,
    on_conflict: str = "update",
) -> dict[str, Any]:
    """Ingest a document with SHA-256 deduplication, revision diffing, and impact analysis."""
    k = svc.knowledge
    kds = k.ds()
    new_hash = _content_hash(source, passages)
    title = (source.get("title") or "").strip()
    uri = source.get("uri")

    existing_id: int | None = None
    existing_hash: str | None = None
    old_passages: list[dict[str, Any]] = []
    original = source.get("original")
    with k._write() as con:
        k._ensure_source_columns(con)
        if original:
            original = vault.link_existing(k.vault_root, str(original))
        row = k._find_source(con, title, {"uri": uri, "kind": source.get("kind"), "original": original}, any_kind=True) if uri or title else None
        replaced_ids: list[int] = []
        if row is not None:
            existing_id = int(row["id"])
            existing_hash = row["content_hash"]
            replaced_ids.append(existing_id)
            if original and existing_hash == new_hash and row["original"] != original:
                # The same text at a new vault path, or linked for the first time: index_vault looks the path up.
                k._source_id(con, {"id": existing_id, "original": original})
                logger.info("ingest: source %d now links to %s (was %s)", existing_id, original, row["original"])
        if original:  # the copy index_vault made of this note; its next run drops the emptied source
            replaced_ids += [
                int(r["id"]) for r in con.execute(
                    f"SELECT id FROM {SOURCES_TABLE} WHERE original = ? AND kind = ?", (original, vault.INDEXED_NOTE_KIND)
                )
            ]
        if replaced_ids:
            marks = ",".join("?" for _ in replaced_ids)
            old_passages = [
                dict(r) for r in con.execute(f"SELECT id, heading, text FROM passages WHERE source_id IN ({marks})", replaced_ids)
            ]

    if existing_id is not None and existing_hash == new_hash:
        return {
            "status": "unchanged",
            "deduplicated": True,
            "duplicate_count": 0,
            "source_id": existing_id,
            "content_hash": new_hash,
            "change_event_id": None,
        }

    # Save every passage before dropping the old ones, so a refused passage leaves the earlier version as it was.
    sid: int | None = None
    kept: set[int] = set()
    for i in range(0, len(passages), MAX_PASSAGES):
        saved = k.save_passages(passages[i:i + MAX_PASSAGES], source=source if sid is None else sid)
        sid = saved["source_id"]
        kept.update(saved["inserted"], saved["updated"], saved["unchanged"])
    stale = [p["id"] for p in old_passages if p["id"] not in kept]
    for i in range(0, len(stale), MAX_PASSAGES):
        k.save_passages(delete_ids=stale[i:i + MAX_PASSAGES])
    with k._write() as con:
        con.execute(f"UPDATE {SOURCES_TABLE} SET content_hash = ? WHERE id = ?", (new_hash, sid))

    rec_out = None
    if entity and records:
        rec_out = k.add_records(entity, records, source=sid, on_conflict=on_conflict)

    old_texts = {p["text"] for p in old_passages}
    new_texts = {p["text"] for p in passages}
    diff = {
        "is_revision": existing_id is not None,
        "previous_hash": existing_hash,
        "new_hash": new_hash,
        "added_passages": sorted(new_texts - old_texts),
        "removed_passages": sorted(old_texts - new_texts),
    }
    related_terms = sorted({t for p in passages for t in (p.get("terms") or [])})
    if entity:
        related_terms.append(entity)
    impact = analyze_impact(svc, source_id=sid, terms=related_terms)
    status = "updated" if existing_id is not None else "created"
    eid = _record_change_event(
        svc,
        "document_revision",
        uri or title or f"source:{sid}",
        f"Document {title or sid} {status} (+{len(diff['added_passages'])}/-{len(diff['removed_passages'])} passages)",
        datasource_id=kds["id"],
        diff=diff,
        impact=impact["totals"],
    )
    return {
        "status": status,
        "deduplicated": True,
        "duplicate_count": 0,
        "source_id": sid,
        "content_hash": new_hash,
        "change_event_id": eid,
        "diff": diff,
        "impact": impact,
        **({"records": rec_out} if rec_out else {}),
    }


def scan_and_detect_schema_changes(svc: "OntologyService", datasource: str) -> dict[str, Any]:
    """Re-scan *datasource*, compute schema diff (tables & columns), record a change event, and return impact."""
    ds = svc.ds(datasource)
    before_tables = {t["name"]: t["id"] for t in svc.store.tables(ds["id"])}
    before_cols: dict[str, set[str]] = {}
    for c in svc.store.columns_for_datasource(ds["id"]):
        before_cols.setdefault(c["table_name"], set()).add(c["name"])

    scan_out = svc.scan_datasource(datasource)

    after_tables = {t["name"]: t["id"] for t in svc.store.tables(ds["id"])}
    after_cols: dict[str, set[str]] = {}
    for c in svc.store.columns_for_datasource(ds["id"]):
        after_cols.setdefault(c["table_name"], set()).add(c["name"])

    added_tables = sorted(set(after_tables) - set(before_tables))
    removed_tables = sorted(set(before_tables) - set(after_tables))
    added_cols: list[str] = []
    removed_cols: list[str] = []
    changed_tables: set[str] = set(added_tables) | set(removed_tables)

    for tbl in sorted(set(before_tables) & set(after_tables)):
        bset = before_cols.get(tbl, set())
        aset = after_cols.get(tbl, set())
        for c in sorted(aset - bset):
            added_cols.append(f"{tbl}.{c}")
            changed_tables.add(tbl)
        for c in sorted(bset - aset):
            removed_cols.append(f"{tbl}.{c}")
            changed_tables.add(tbl)

    diff = {
        "added_tables": added_tables,
        "removed_tables": removed_tables,
        "added_columns": added_cols,
        "removed_columns": removed_cols,
    }
    bare_cols = [c.split(".", 1)[1] for c in added_cols + removed_cols]
    impact = analyze_impact(svc, datasource=datasource, tables=sorted(changed_tables), columns=bare_cols)
    has_changes = bool(added_tables or removed_tables or added_cols or removed_cols)
    eid = None
    if has_changes:
        eid = _record_change_event(
            svc,
            "schema_change",
            datasource,
            f"Schema change on {datasource}: +{len(added_tables)}/-{len(removed_tables)} tables, +{len(added_cols)}/-{len(removed_cols)} cols",
            datasource_id=ds["id"],
            diff=diff,
            impact=impact["totals"],
        )
    return {
        "datasource": datasource,
        "changed": has_changes,
        "change_event_id": eid,
        "diff": diff,
        "impact": impact,
        "scan": scan_out,
    }


def update_metric_and_track_impact(
    svc: "OntologyService",
    term: str,
    name: str,
    expression: str,
    *,
    kind: str = "measure",
    description: str | None = None,
    datasource: str | None = None,
) -> dict[str, Any]:
    """Update a SQL attribute (metric definition), record the change event, and return impacted artifacts."""
    ds = svc.ds(datasource)
    term_row = svc.store.one("SELECT id, name FROM term WHERE datasource_id = ? AND lower(name) = lower(?)", (ds["id"], term))
    prev = None
    if term_row:
        prev = svc.store.one(
            "SELECT * FROM sql_attribute WHERE term_id = ? AND lower(name) = lower(?)",
            (term_row["id"], name),
        )
    old_expr = prev["expression"] if prev else None
    saved = svc.save_sql_attribute(term=term, name=name, expression=expression, kind=kind, description=description, datasource=datasource)
    changed = old_expr != expression
    impact = analyze_impact(svc, datasource=ds["name"], terms=[term, name])
    eid = _record_change_event(
        svc,
        "metric_change",
        f"{term}.{name}",
        f"Metric {term}.{name} {'updated' if prev else 'created'}",
        datasource_id=ds["id"],
        diff={"old_expression": old_expr, "new_expression": expression, "changed": changed},
        impact=impact["totals"],
    )
    return {
        "saved": saved,
        "changed": changed,
        "change_event_id": eid,
        "diff": {"old_expression": old_expr, "new_expression": expression},
        "impact": impact,
    }
