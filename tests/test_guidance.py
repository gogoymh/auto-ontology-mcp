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
