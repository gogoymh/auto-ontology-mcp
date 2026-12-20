"""Unit and integration tests for saved-query provenance and SQL fingerprints."""

from __future__ import annotations

import hashlib

from auto_ontology_mcp import provenance


def test_executed_ignores_formatting_case_and_semicolon():
    saved = "SELECT SUM(quantity) FROM order_lines WHERE quantity >= 20"
    reformatted = "  select\n  sum(QUANTITY)\nfrom ORDER_LINES\nwhere quantity >= 20 ; "
    assert provenance.is_executed(saved, reformatted, dialect="sqlite")
    assert provenance.canonical_sql(saved, "sqlite") == provenance.canonical_sql(reformatted, "sqlite")
    assert provenance.canonical_sql("SELECT 1; SELECT 2", "sqlite") is None
    assert not provenance.is_executed("SELECT 1", "SELECT 1; SELECT 2", dialect="sqlite")


def test_executed_respects_dialect_quoted_identifier_case():
    saved = "SELECT SUM(quantity) AS total FROM order_lines"
    quoted_mismatch = f'WITH "B" AS ({saved}), b AS (SELECT 1 AS total) SELECT * FROM b'
    unquoted_folded = f"WITH B AS ({saved}) SELECT * FROM b"

    assert not provenance.is_executed(saved, quoted_mismatch, dialect="postgres")
    assert provenance.is_executed(saved, unquoted_folded, dialect="postgres")

    duck_saved = 'SELECT SUM("Quantity") FROM "Order_Lines"'
    assert provenance.is_executed(duck_saved, duck_saved, dialect="duckdb")


def test_executed_matches_subquery_and_live_cte_chains_but_excludes_dead_ctes():
    saved = "SELECT SUM(quantity) AS total FROM order_lines"
    subquery = f"SELECT b.total FROM ({saved}) AS b"
    direct_cte = f"WITH b AS ({saved}) SELECT * FROM b"
    transitive_cte = f"WITH b AS ({saved}), c AS (SELECT * FROM b) SELECT * FROM c"
    dead_cte = f"WITH b AS ({saved}) SELECT 1 AS one"
    dead_chain = f"WITH b AS ({saved}), unused AS (SELECT * FROM b) SELECT 1 AS one"
    shadowed_inner_cte = (
        "WITH b AS (SELECT 1 AS total) SELECT b.total FROM b CROSS JOIN ("
        f"WITH b AS ({saved}) SELECT 2 AS other) AS d"
    )

    assert provenance.is_executed(saved, subquery)
    assert provenance.is_executed(saved, direct_cte)
    assert provenance.is_executed(saved, transitive_cte)
    assert not provenance.is_executed(saved, dead_cte)
    assert not provenance.is_executed(saved, dead_chain)
    assert not provenance.is_executed(saved, shadowed_inner_cte)


def test_schema_qualified_table_is_physical_not_cte():
    saved = "SELECT SUM(quantity) AS total FROM order_lines"
    assert not provenance.is_executed(saved, f"WITH b AS ({saved}) SELECT * FROM public.b")
    assert provenance.is_executed(saved, f"WITH b AS ({saved}) SELECT * FROM b")


def test_non_recursive_cte_only_sees_earlier_ctes():
    saved = "SELECT COUNT(*) FROM orders WHERE status = 'open'"
    # Non-recursive WITH: `orders` inside `WITH orders AS (...)` reads the physical table `orders`.
    same_name_cte = (
        "WITH orders AS (SELECT COUNT(*) AS n FROM orders WHERE status = 'open') "
        "SELECT * FROM orders"
    )
    forward_ref_only = (
        f"WITH a AS (SELECT * FROM b), b AS ({saved}) SELECT * FROM a"
    )
    recursive = (
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r WHERE n < 3) "
        "SELECT * FROM r"
    )

    assert provenance.is_referenced(saved, same_name_cte)
    assert not provenance.is_executed(saved, forward_ref_only)
    assert not provenance.is_referenced(saved, recursive)


def test_reference_resolves_aliases_conjunct_order_having_and_semantic_prefixes():
    saved = (
        "SELECT o.customer_id, SUM(ol.quantity) "
        "FROM orders o JOIN order_lines ol ON ol.order_id = o.order_id "
        "WHERE o.status = 'completed' AND ol.order_line__quantity >= 5 "
        "GROUP BY o.customer_id HAVING COUNT(*) >= 2"
    )
    submitted = (
        "SELECT ord.customer_id, AVG(line.quantity) "
        "FROM orders AS ord JOIN order_lines AS line ON line.order_id = ord.order_id "
        "WHERE line.quantity >= 5 AND ord.channel = 'web' AND ord.status = 'completed' "
        "GROUP BY ord.customer_id HAVING SUM(line.line_total) > 100 AND COUNT(*) >= 2"
    )

    assert not provenance.is_executed(saved, submitted)
    assert provenance.is_referenced(saved, submitted)


def test_reference_resolves_outer_alias_in_correlated_subquery_and_swap_aliases():
    saved = "SELECT COUNT(*) FROM orders WHERE status = 'completed'"
    correlated = (
        "SELECT c.customer_id FROM customers c "
        "WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id AND o.status = 'completed')"
    )
    alias_named_like_other_table = (
        "SELECT COUNT(*) FROM orders AS customers "
        "JOIN customers AS c ON c.customer_id = customers.customer_id "
        "WHERE customers.status = 'completed'"
    )

    assert provenance.is_referenced(saved, correlated)
    assert provenance.is_referenced(saved, alias_named_like_other_table)


def test_reference_rejects_other_table_filter_mismatch_missing_filter_and_dead_cte():
    saved = "SELECT SUM(quantity) FROM order_lines WHERE quantity >= 20"

    # Same column name on another table does not match.
    other_table = (
        "SELECT COUNT(*) FROM order_lines ol JOIN products p ON p.product_id = ol.product_id "
        "WHERE p.quantity >= 20"
    )
    assert not provenance.is_referenced(saved, other_table)

    # Opposite, changed, or dropped filter does not match.
    for changed in (
        "SELECT SUM(quantity) FROM order_lines WHERE quantity < 20",
        "SELECT SUM(quantity) FROM order_lines WHERE quantity >= 5",
        "SELECT SUM(quantity) FROM order_lines",
    ):
        assert not provenance.is_referenced(saved, changed)

    # Saved query without any WHERE/HAVING cannot establish filter reference.
    unfiltered_saved = "SELECT SUM(quantity) FROM order_lines"
    assert not provenance.is_referenced(unfiltered_saved, "SELECT AVG(quantity) FROM order_lines")

    # Matching filter inside a dead CTE is ignored, while a live CTE filter counts.
    dead_filter = (
        "WITH unused AS (SELECT order_line_id FROM order_lines WHERE quantity >= 20) "
        "SELECT SUM(quantity) FROM order_lines WHERE quantity < 20"
    )
    live_filter = (
        "WITH big AS (SELECT quantity FROM order_lines WHERE quantity >= 20) "
        "SELECT SUM(quantity) FROM big"
    )
    assert not provenance.is_referenced(saved, dead_filter)
    assert provenance.is_referenced(saved, live_filter)

    # Two CTEs with the same name reading disjoint physical tables do not share a physical table.
    cte_a = "WITH x AS (SELECT order_id AS id FROM orders WHERE order_id > 0) SELECT COUNT(*) FROM x WHERE id > 0"
    cte_b = "WITH x AS (SELECT customer_id AS id FROM customers WHERE customer_id > 0) SELECT id FROM x WHERE id > 0"
    assert not provenance.is_referenced(cte_a, cte_b)


def test_fingerprint_stability_and_unparseable_fallback():
    q1 = "SELECT SUM(quantity) FROM order_lines WHERE quantity >= 10"
    q2 = "select  sum(QUANTITY)\nfrom ORDER_LINES where quantity >= 10;"
    q3 = "SELECT SUM(quantity) FROM order_lines WHERE quantity >= 20"

    fp1 = provenance.fingerprint(q1, "sqlite")
    fp2 = provenance.fingerprint(q2, "sqlite")
    fp3 = provenance.fingerprint(q3, "sqlite")
    assert len(fp1) == 64
    assert fp1 == fp2
    assert fp1 != fp3

    broken = "SELECT FROM ???   not_valid_sql"
    expected_fallback = hashlib.sha256("SELECT FROM ??? not_valid_sql".encode("utf-8")).hexdigest()
    assert provenance.canonical_sql(broken) is None
    assert provenance.fingerprint(broken) == expected_fallback


def test_classify_saved_queries_ordering_and_include_retrieved():
    candidates = [
        {
            "id": "ref_1",
            "name": "Completed Orders",
            "source": "example_query",
            "sql": "SELECT COUNT(*) FROM orders WHERE status = 'completed'",
        },
        {
            "id": "unused_1",
            "name": "Active Customers",
            "source": "example_query",
            "sql": "SELECT COUNT(*) FROM customers WHERE is_active = 1",
        },
        {
            "id": "exec_1",
            "name": "Completed Web Orders",
            "source": "sql_attribute",
            "term": "Order",
            "status": "certified",
            "sql": "SELECT COUNT(*) FROM orders WHERE status = 'completed' AND channel = 'Online'",
        },
    ]
    submitted = "select count(*) from orders where status = 'completed' and channel = 'Online';"

    matched_only = provenance.classify_saved_queries(submitted, candidates, "sqlite", include_retrieved=False)
    assert [(m["id"], m["stage"]) for m in matched_only] == [
        ("exec_1", "executed"),
        ("ref_1", "reference"),
    ]
    assert matched_only[0]["term"] == "Order"
    assert matched_only[0]["status"] == "certified"

    with_retrieved = provenance.classify_saved_queries(submitted, candidates, "sqlite", include_retrieved=True)
    by_id = {m["id"]: m["stage"] for m in with_retrieved}
    assert by_id == {"exec_1": "executed", "ref_1": "reference", "unused_1": "retrieved"}


def test_service_validate_and_run_sql_report_saved_query_provenance(modeled):
    ex_sql = "SELECT order_id, channel FROM orders WHERE status = 'completed'"
    modeled.save_example_query("Which orders are completed?", ex_sql)

    query_attr_sql = "SELECT COUNT(*) AS bulk_lines FROM order_lines WHERE quantity >= 3"
    modeled.save_sql_attribute(
        "Order Line",
        "Bulk Line Count",
        query_attr_sql,
        description="Count of order lines with at least 3 units.",
        kind="query",
        status="certified",
    )
    modeled.save_sql_attribute(
        "Order Line",
        "Old Bulk Query",
        "SELECT COUNT(*) FROM order_lines WHERE quantity >= 3",
        description="Deprecated definition.",
        kind="query",
        status="deprecated",
    )

    # 1. Exact/formatted execution of query SQL attribute + dead CTE of example query ignored.
    submitted_exec = (
        f"WITH dead_cte AS ({ex_sql}) "
        "select count(*) as bulk_lines from order_lines where quantity >= 3;"
    )
    val_exec = modeled.validate_sql(submitted_exec)
    assert val_exec["valid"], val_exec["errors"]
    sq_exec = val_exec["grounding"]["saved_queries"]
    assert len(sq_exec) == 1
    assert sq_exec[0]["name"] == "Bulk Line Count"
    assert sq_exec[0]["source"] == "sql_attribute"
    assert sq_exec[0]["term"] == "Order Line"
    assert sq_exec[0]["status"] == "certified"
    assert sq_exec[0]["stage"] == "executed"
    assert sq_exec[0]["fingerprint"] == provenance.fingerprint(query_attr_sql, "sqlite")

    # Query SQL attribute also surfaces in grounding["sql_attributes"], while deprecated one does not.
    attr_hits = [a for a in val_exec["grounding"]["sql_attributes"] if a["name"] in ("Bulk Line Count", "Old Bulk Query")]
    assert attr_hits == [
        {
            "term": "Order Line",
            "name": "Bulk Line Count",
            "status": "certified",
            "stage": "executed",
            "fingerprint": sq_exec[0]["fingerprint"],
        }
    ]

    # 2. run_sql reports reference stage when filter is preserved with extra predicates/aliases.
    submitted_ref = "SELECT COUNT(*) FROM orders o WHERE o.status = 'completed' AND o.order_id > 0"
    ran_ref = modeled.run_sql(submitted_ref)
    sq_ref = ran_ref["grounding"]["saved_queries"]
    assert len(sq_ref) == 1
    assert sq_ref[0]["name"] == "Which orders are completed?"
    assert sq_ref[0]["source"] == "example_query"
    assert sq_ref[0]["stage"] == "reference"
    assert sq_ref[0]["fingerprint"] == provenance.fingerprint(ex_sql, "sqlite")

    # 3. Direct execution via run_sql also reports stage='executed'.
    ran_exec = modeled.run_sql("SELECT order_id, channel FROM orders WHERE status = 'completed'")
    assert [(q["name"], q["stage"]) for q in ran_exec["grounding"]["saved_queries"]] == [
        ("Which orders are completed?", "executed")
    ]

    # 4. Adding a new example query immediately invalidates _validator_cache.
    unrelated_sql = "SELECT region_name FROM regions WHERE region_name = 'West'"
    assert modeled.validate_sql(unrelated_sql)["grounding"]["saved_queries"] == []

    modeled.save_example_query("West region lookup", unrelated_sql)
    refreshed = modeled.validate_sql("SELECT r.region_name FROM regions r WHERE r.region_name = 'West'")
    assert [(q["name"], q["stage"]) for q in refreshed["grounding"]["saved_queries"]] == [
        ("West region lookup", "reference")
    ]
