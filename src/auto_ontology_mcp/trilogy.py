"""Ontology Trilogy adapter: connects Ontology Anything (I) -> Meta Ontology Lean (II) -> Auto Ontology MCP (III).

Explicitly separates formal mapping verification (Meta Ontology Lean) from live data checks
(Auto Ontology MCP SQL validation, containment, disputed facts, and ontology rule audits).
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from . import vault
from .errors import KnowledgeError, OntologyError
from .impact import ingest_document_revision
from .knowledge import MAX_RECORDS, RETIRED_STATUSES

if TYPE_CHECKING:  # pragma: no cover
    from .service import OntologyService


logger = logging.getLogger(__name__)

OA_KEYS = ("source", "entities", "records", "concepts", "passages", "glossary", "held")
LEAN_KEYS = ("term_relations", "relationships", "joins", "skipped", "fact_conflicts")
# derived_from.counts of a Meta Ontology Lean export (MOL-114) -> the lists of the export that hold that many items
LEAN_COUNTED = {"save_concept": ("save_concept", "term_relations"),
                "set_relationship": ("set_relationship", "relationships"),
                "skipped": ("skipped",)}


def _need(items: Any, where: str, keys: tuple[str, ...], fix: str) -> None:
    if items is None:
        return
    if not isinstance(items, list):
        raise OntologyError(f"{where} must be a list. {fix}")
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise OntologyError(f"{where}[{i}] must be an object. {fix}")
        missing = [k for k in keys if not item.get(k)]
        if missing:
            raise OntologyError(f"{where}[{i}] is missing {', '.join(missing)}. {fix}")


def parse_payload(text: str | dict[str, Any], kind: str) -> dict[str, Any]:
    """Parse and check an Ontology Anything ('ontology_anything') or Meta Ontology Lean ('lean') JSON payload.

    Raises OntologyError naming what to fix, so a client never sees a bare KeyError or JSON traceback."""
    if kind == "lean":
        label, keys, hint = "Meta Ontology Lean mappings", LEAN_KEYS, "the JSON 'meta-ontology-lean' exports"
    else:
        label, keys, hint = "Ontology Anything payload", OA_KEYS, "the output of 'ontology-anything -f auto_ontology_mcp'"
    if isinstance(text, dict):
        data: Any = text
    else:
        if not (text or "").strip():
            raise OntologyError(f"The {label} is empty. Pass {hint}.")
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise OntologyError(f"The {label} is not valid JSON ({exc}). Pass {hint} unchanged.") from exc
    if not isinstance(data, dict):
        raise OntologyError(f"The {label} must be a JSON object with any of: {', '.join(keys)}.")
    if not any(data.get(k) for k in keys):
        raise OntologyError(f"The {label} has nothing to apply: give at least one of {', '.join(keys)}.")
    if kind == "lean":
        rels = data.get("term_relations")
        _need(rels, "term_relations", ("relation", "target"), "Each needs name, relation and target.")
        for i, rel in enumerate(rels or []):
            if not (rel.get("name") or rel.get("source_term") or rel.get("from")):
                raise OntologyError(f"term_relations[{i}] is missing name (the source Term).")
        _need(data.get("relationships"), "relationships", ("source", "target"), "Each needs source and target as 'table.column'.")
        _need(data.get("joins"), "joins", ("source", "target"), "Each needs source and target as 'table.column'.")
        _need(data.get("skipped"), "skipped", (), "Pass the export unchanged.")
        _need(data.get("fact_conflicts"), "fact_conflicts", (), "Pass the export unchanged.")
        if data.get("derived_from") is not None and not isinstance(data["derived_from"], dict):
            raise OntologyError("derived_from must be an object, as 'meta-ontology export' writes it. Pass the export unchanged.")
    else:
        if data.get("source") is not None and not isinstance(data["source"], dict):
            raise OntologyError("source must be an object such as {\"title\": ..., \"uri\": ...}.")
        entities = data.get("entities")
        _need(entities, "entities", ("name",), "Each entity needs a name and columns.")
        for i, ent in enumerate(entities or []):
            _need(ent.get("columns"), f"entities[{i}].columns", ("name",), "Each column needs a name.")
            if ent.get("keys") is not None and not isinstance(ent["keys"], list):
                raise OntologyError(f"entities[{i}].keys must be a list of column names.")
            if ent.get("synonyms") is not None and not isinstance(ent["synonyms"], list):
                raise OntologyError(f"entities[{i}].synonyms must be a list of strings.")
            if ent.get("ontology") is not None and not isinstance(ent["ontology"], dict):
                raise OntologyError(f"entities[{i}].ontology must be an object.")
        concepts = data.get("concepts")
        _need(concepts, "concepts", ("name",), "Each concept needs a name.")
        for i, c in enumerate(concepts or []):
            _need(c.get("relations"), f"concepts[{i}].relations", ("relation", "target"), "Each relation needs relation and target.")
            if c.get("synonyms") is not None and not isinstance(c["synonyms"], list):
                raise OntologyError(f"concepts[{i}].synonyms must be a list of strings.")
            if c.get("ontology") is not None and not isinstance(c["ontology"], dict):
                raise OntologyError(f"concepts[{i}].ontology must be an object.")
        _need(data.get("passages"), "passages", ("text",), "Each passage needs its text.")
        if data.get("passages") and not data.get("source"):
            raise OntologyError("passages need a source: add source with at least a title or uri.")
        recs = data.get("records")
        if isinstance(recs, list):
            _need(recs, "records", ("entity",), "Use {\"Entity\": [rows]} or [{\"entity\": ..., \"records\": [rows]}].")
            for i, entry in enumerate(recs):
                _need(entry.get("records"), f"records[{i}].records", (), "Each record must be an object.")
        elif isinstance(recs, dict):
            for ent_name, rows in recs.items():
                _need(rows, f"records[{ent_name!r}]", (), "Each record must be an object.")
        elif recs is not None:
            raise OntologyError("records must map an entity name to its rows.")
        _need(data.get("glossary"), "glossary", ("name", "definition"), "Each glossary entry needs a name and a definition.")
        if data.get("held") is not None and not isinstance(data["held"], list):
            raise OntologyError("held must be a list of held facts.")
    logger.info("trilogy: parsed %s with %s", label, ", ".join(k for k in keys if data.get(k)))
    return data


def _record_chunks(rows: list[Any]) -> list[list[Any]]:
    """Rows in add_records-sized calls. Over one call, current rows go first so a retired row's
    _superseded_by (named by keys) finds its successor already stored in an earlier call."""
    if len(rows) <= MAX_RECORDS:
        return [rows]
    ordered = sorted(rows, key=lambda r: isinstance(r, dict) and str(r.get("_status") or "").strip().lower() in RETIRED_STATUSES)
    return [ordered[i:i + MAX_RECORDS] for i in range(0, len(ordered), MAX_RECORDS)]


def _link_note(svc: "OntologyService", source: dict[str, Any] | None) -> tuple[dict[str, Any] | None, list[str]]:
    """The source with its vault note (``source.original``, contract 1.6) only when this server's vault has it.

    The extractor may have read another vault, or the note has moved since: its facts are still worth keeping."""
    if not source or not source.get("original"):
        return source, []
    try:
        vault.link_existing(svc.knowledge.vault_root, str(source["original"]))
    except KnowledgeError as exc:
        warning = (
            f"The note was saved without its vault link: {exc} Set AUTO_ONTOLOGY_VAULT to the folder given as "
            "--vault-root and ingest it again, or index_vault will index the note a second time."
        )
        logger.warning("trilogy: %s", warning)
        return {k: v for k, v in source.items() if k != "original"}, [warning]
    return source, []


_STORE_LOSS_PREFIX = "auto_ontology_mcp: the store keeps no "


def _store_loss_warnings(meta: Any) -> list[str]:
    """Lines where the extractor says what it could not hand to this store (rules, saved queries, ...)."""
    lines = meta.get("warnings") if isinstance(meta, dict) else None
    if not isinstance(lines, list):
        return []
    # Only 'the store keeps no ...' lines are store-loss lines; other serializer notes stay out. Each line is
    # kept whole, since it lists every rule or saved query the store dropped.
    picked = [w for w in lines if isinstance(w, str) and w.startswith(_STORE_LOSS_PREFIX)][:20]
    if picked:
        logger.info("trilogy: extractor reported %d store-loss warning(s) (%d chars)", len(picked), sum(map(len, picked)))
    return picked


def ingest_ontology_anything(svc: "OntologyService", payload: dict[str, Any]) -> dict[str, Any]:
    """Ingest an ``ontology-anything -f auto_ontology_mcp`` JSON payload with deduplication and rule audit."""
    k = svc.knowledge
    k.ds()
    source, warnings = _link_note(svc, payload.get("source"))
    passages = payload.get("passages") or []

    source_id: int | None = None
    doc_result: dict[str, Any] | None = None
    if source and passages:
        doc_result = ingest_document_revision(svc, source, passages)
        source_id = doc_result["source_id"]
    elif source:
        with k._write() as con:
            source_id = k._source_id(con, source)

    entities_defined: list[str] = []
    for ent in payload.get("entities") or []:
        k.define_entity(
            ent["name"],
            ent.get("columns") or [],
            description=ent.get("description"),
            table=ent.get("table"),
            keys=ent.get("keys"),
            synonyms=ent.get("synonyms"),
            ontology=ent.get("ontology"),
        )
        entities_defined.append(ent["name"])

    records_summary: dict[str, Any] = {}
    raw_records = payload.get("records") or {}
    if isinstance(raw_records, dict):
        items = [(ent_name, rows, "update", True) for ent_name, rows in raw_records.items()]
    else:
        items = [
            (
                entry["entity"],
                entry.get("records") or [],
                entry.get("on_conflict") or "update",
                entry.get("create_missing_refs", True),
            )
            for entry in raw_records
        ]
    stale_facts: list[dict[str, Any]] = []
    for ent_name, rows, on_conflict, create_missing_refs in items:
        if not rows:
            continue
        summary = records_summary.setdefault(ent_name, {"inserted": 0, "updated": 0, "unchanged": 0, "stale": 0})
        for chunk in _record_chunks(rows):
            res = k.add_records(
                ent_name,
                chunk,
                source=source_id or source,
                on_conflict=on_conflict,
                create_missing_refs=create_missing_refs,
            )
            for key in ("inserted", "updated", "unchanged"):
                summary[key] += len(res.get(key, []))
            summary["stale"] += len(res.get("stale", []))
            stale_facts.extend(res.get("stale", []))
    if stale_facts:
        logger.info("trilogy: %d incoming values were older than the stored current facts and were not applied", len(stale_facts))

    concepts_saved: list[str] = []
    for c in payload.get("concepts") or []:
        k.save_concept(
            c["name"],
            c.get("description"),
            body=c.get("body"),
            synonyms=c.get("synonyms"),
            relations=c.get("relations"),
            source=source_id or source,
            locator=c.get("locator"),
            evidence=c.get("evidence"),
            ontology=c.get("ontology"),
        )
        concepts_saved.append(c["name"])

    glossary_entries = payload.get("glossary") or []
    if glossary_entries:
        svc.save_glossary(glossary_entries, datasource="knowledge")

    held = payload.get("held") or []
    warnings += _store_loss_warnings(payload.get("meta"))
    rule_audit = k.audit_rules()
    return {
        "stage": "ontology_anything_ingest",
        "source_id": source_id,
        "deduplicated": bool(doc_result["deduplicated"]) if doc_result else False,
        "document_status": doc_result["status"] if doc_result else ("registered" if source_id else "none"),
        "entities_defined": entities_defined,
        "records": records_summary,
        "concepts_saved": concepts_saved,
        "passages_count": len(passages),
        "held_facts_count": len(held),
        "held_facts": held,
        "stale_facts": stale_facts,
        **({"warnings": warnings} if warnings else {}),
        "rule_audit": {
            "enforced_rules": rule_audit["enforced_rules"],
            "stored_only_rules": rule_audit["stored_only_rules"],
            "violating_rows": rule_audit["violating_rows"],
        },
    }


def _lean_derived_from(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """The export's derived_from label (report and source fingerprints) and a warning per count it no longer matches."""
    label = payload.get("derived_from")
    if not label:
        return None, []
    counts = label.get("counts") if isinstance(label.get("counts"), dict) else {}
    warnings: list[str] = []
    for key, lists in LEAN_COUNTED.items():
        want = counts.get(key)
        if not isinstance(want, int):
            continue
        held = {name: len(payload[name]) for name in lists if isinstance(payload.get(name), list)}
        off = {name: n for name, n in held.items() if n != want}
        if off:
            have = ", ".join(f"{name} holds {n}" for name, n in off.items())
            warnings.append(
                f"derived_from counts {want} {key} entries but {have}: the export was changed after meta-ontology wrote it. "
                "Export it again from the report, and run 'meta-ontology provenance <export> --folder <ontologies>' "
                "to see whether a source changed."
            )
    report = label.get("from") if isinstance(label.get("from"), dict) else None
    sources = [
        {"file": s.get("file"), "sha256": s.get("sha256")}
        for s in label.get("sources") or [] if isinstance(s, dict)
    ]
    derived = {
        "tool": label.get("tool"),
        "report": {"file": report.get("file"), "sha256": report.get("sha256")} if report else None,
        "sources": sources,
        "counts": counts,
        "counts_match": not warnings,
    }
    logger.info(
        "apply_lean_mappings: export of %s from %s (%d sources), counts_match=%s",
        derived["tool"], (derived["report"] or {}).get("file"), len(sources), not warnings,
    )
    for w in warnings:
        logger.warning("apply_lean_mappings: %s", w)
    return derived, warnings


def apply_meta_ontology_lean(
    svc: "OntologyService",
    payload: dict[str, Any],
    *,
    datasource: str = "knowledge",
) -> dict[str, Any]:
    """Apply Meta Ontology Lean checked mappings (term relations + joins) and separate mapping vs data verification."""
    k = svc.knowledge
    term_relations = payload.get("term_relations") or []
    joins = payload.get("relationships") or payload.get("joins") or []
    datasource_name = None
    if term_relations or joins:
        try:
            datasource_name = svc.ds(datasource)["name"]
        except OntologyError:
            if joins:
                raise
    derived, warnings = _lean_derived_from(payload)

    relations_applied: list[dict[str, Any]] = []
    for rel in term_relations:
        src_term = rel.get("name") or rel.get("source_term") or rel.get("from")
        rel_type = rel["relation"]
        target = rel["target"]
        desc = rel.get("description") or "checked mapping (meta-ontology-lean)"
        rel_entry: dict[str, Any] = {"relation": rel_type, "target": target, "description": desc}
        if rel.get("evidence") is not None:
            rel_entry["evidence"] = rel["evidence"]
        k.save_concept(
            src_term,
            relations=[rel_entry],
        )
        relations_applied.append({
            "from": src_term,
            "relation": rel_type,
            "target": target,
            "proof_id": rel.get("proof_id"),
            "verification_layer": "lean_mapping_verified",
        })

    joins_applied: list[dict[str, Any]] = []
    data_checks: list[dict[str, Any]] = []
    for j in joins:
        src_col = j["source"]
        tgt_col = j["target"]
        desc = j.get("description") or "checked mapping (meta-ontology-lean)"
        added = svc.set_relationship(
            datasource=datasource,
            action="add",
            source=src_col,
            target=tgt_col,
            description=desc,
        )
        rel_obj = added.get("relationship") or {}
        if rel_obj.get("id"):
            svc.store.update("relationship", rel_obj["id"], {"verification_layer": "lean_mapping_verified"})
        joins_applied.append({
            "id": rel_obj.get("id"),
            "source": src_col,
            "target": tgt_col,
            "proof_id": j.get("proof_id"),
            "verification_layer": "lean_mapping_verified",
        })
        containment = rel_obj.get("containment")
        data_checks.append({
            "source": src_col,
            "target": tgt_col,
            "containment": containment,
            "data_verified": containment is not None and containment > 0.0,
            "note": (
                "Live data containment confirmed"
                if (containment is not None and containment > 0.0)
                else "Mapping verified in Lean, but live data has 0% containment or has not been checked"
            ),
        })

    result: dict[str, Any] = {
        "stage": "meta_ontology_lean_apply",
        "datasource": datasource_name,
        "mapping_verification": {
            "layer": "lean_mapping_verified",
            "relations_applied": relations_applied,
            "joins_applied": joins_applied,
        },
        "data_verification": {
            "layer": "runtime_data_check",
            "checked_joins": data_checks,
        },
    }
    skipped = [s for s in payload.get("skipped") or [] if isinstance(s, dict)]
    if skipped:
        result["joins_skipped"] = [{"source": s.get("source"), "target": s.get("target"), "reason": s.get("reason")} for s in skipped]
    if fact_conflicts := payload.get("fact_conflicts"):
        result["fact_conflicts"] = fact_conflicts
    if derived is not None:
        result["derived_from"] = derived
    if warnings:
        result["warnings"] = warnings
    return result


def query_trilogy(
    svc: "OntologyService",
    sql: str,
    *,
    datasource: str = "knowledge",
    question: str | None = None,
    policy: str = "report",
) -> dict[str, Any]:
    """Run a query and report formal mapping verification separately from live data verification."""
    ds = svc.ds(datasource)
    res = svc.run_sql(sql, question=question, datasource=datasource, policy=policy)

    # Identify which registered relationships in this datasource have Lean formal mapping verification.
    rels = svc.store.all(
        "SELECT r.id, r.description, r.verification_layer, r.status, "
        "st.name || '.' || sc.name AS source_col, tt.name || '.' || tc.name AS target_col "
        "FROM relationship r "
        "JOIN catalog_column sc ON sc.id = r.source_column_id "
        "JOIN catalog_table st ON st.id = sc.table_id "
        "JOIN catalog_column tc ON tc.id = r.target_column_id "
        "JOIN catalog_table tt ON tt.id = tc.table_id "
        "WHERE r.datasource_id = ?",
        (ds["id"],),
    )
    lean_joins = [
        {"source": r["source_col"], "target": r["target_col"], "status": r["status"], "description": r["description"]}
        for r in rels
        if r.get("verification_layer") == "lean_mapping_verified"
    ]
    rule_audit = svc.knowledge.audit_rules() if svc.knowledge.is_knowledge(ds) else {"violating_rows": []}

    return {
        "datasource": ds["name"],
        "policy": policy,
        "sql": sql,
        "columns": res.get("columns", []),
        "rows": res.get("rows", []),
        "row_count": res.get("row_count", 0),
        "mapping_verification": {
            "layer": "lean_mapping_verified",
            "verified_joins": lean_joins,
            "verified_join_count": len(lean_joins),
            "scope_note": "Formal schema/mapping soundness proved in Meta Ontology Lean; does not guarantee live row cleanliness.",
        },
        "data_verification": {
            "layer": "runtime_data_check",
            "blocked": res.get("blocked", False),
            "errors": res.get("errors", []),
            "warnings": res.get("warnings", []),
            "disputed_warnings": res.get("disputed_warnings", []),
            "rule_violations_count": len(rule_audit.get("violating_rows", [])),
            "scope_note": "Checked at query time against live SQLite data, value profiles, disputes, and ontology rules.",
        },
    }
