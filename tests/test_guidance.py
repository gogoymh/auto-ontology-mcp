"""The handshake instructions name the tools a client should reach for, and only exposed ones (issue #198)."""

from __future__ import annotations

from auto_ontology_mcp.guidance import server_instructions


def test_conflicts_staging_and_files_are_explained():
    text = server_instructions()
    for needed in (
        'on_conflict="flag"', "list_conflicts", "resolve_conflict", "authorized=true", "disputed", "current=true", "superseded",
        "save_golden_query", "stage_changes", "CSV", "XLSX", "scan_datasource",
    ):
        assert needed in text, needed


def test_a_client_that_only_answers_is_not_sent_the_other_groups_tools():
    text = server_instructions({"answer"})
    for other in ("list_conflicts", "stage_changes", "add_datasource"):
        assert other not in text


def test_answers_from_search_results_are_checked_too():
    """An answer written from search or fetch still goes through check_answer, for retired facts (issue #226)."""
    for toolsets in (None, {"answer"}):
        text = server_instructions(toolsets)
        assert "check_answer(answer) too, without query_id" in text and "verdict retired" in text


def test_vault_notes_go_through_index_vault_first():
    """"My notes" means index_vault, then search_text and relation SQL, not hand-copied passages (AOM-239)."""
    from auto_ontology_mcp.guidance import KNOWLEDGE_RULES

    text = server_instructions({"answer", "knowledge"})
    assert "index_vault first, then search_text" in text and "never copy vault notes into save_passages" in text
    assert "index_vault" in KNOWLEDGE_RULES
    assert "index_vault" not in server_instructions({"answer"})


def test_ontology_anything_record_time_guidance():
    for groups in ({"share"}, {"knowledge"}, {"share", "knowledge"}, {"answer"}):
        text = server_instructions(groups)
        for term in ("ontology-anything extract <file> -f auto_ontology_mcp", "JSON Lines"):
            assert (term in text) == ("share" in groups)
        for term in ("read_fact", "valid_at", "known_at", "_recorded_at", "_superseded_at"):
            assert (term in text) == ("knowledge" in groups)


def test_knowledge_sql_rules_are_stated():
    """FTS order, relation walks, bridge counts and verified status (AOM-318)."""
    text = server_instructions({"knowledge"})
    for needed in ("smaller for better matches", "relation = '...'", "depth bound", "COUNT(DISTINCT p.id)", "status = 'authorized'"):
        assert needed in text, needed
