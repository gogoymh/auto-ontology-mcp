import sqlite3
from dataclasses import replace

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService


@pytest.fixture()
def svc(settings):
    return OntologyService(replace(settings, semantic_search=False))


async def search(client, query):
    result = await client.call_tool("search_text", {"query": query, "kinds": ["passage"]})
    return result.data["hits"][0]


async def test_mcp_reopens_201st_passage_in_full(settings, svc):
    k = svc.knowledge
    boundary = "boundary ".ljust(600, "x")
    k.save_passages([{"text": boundary}, *({"text": f"Item {i}"} for i in range(199))], source={"title": "Manual"})
    body = "needle ".ljust(601, "z")
    k.save_passages([{"text": body, "locator": "p. 9"}], source={"id": 1})
    async with Client(build_server(settings, svc)) as client:
        assert (await search(client, "boundary"))["truncated"] is False
        hit = await search(client, "needle")
        assert hit["truncated"] and hit["text"] == body[:600] + "…"
        result = (await client.call_tool("get_source", {"source": "source:1", "passage_ref": hit["passage_ref"]})).data
        assert result["source"]["title"] == "Manual"
        p = result["passage"]
        assert (p["passage_id"], p["text"], p["locator"], p["passage_kind"]) == (201, body, "p. 9", "quote")
        assert p["passage_ref"] == hit["passage_ref"]


async def test_stale_or_mismatched_reference_returns_no_text(settings, svc):
    k = svc.knowledge
    body = "private ".ljust(601, "x")
    k.save_passages([{"text": body}], source={"title": "Manual"})
    k.save_passages([{"text": "second"}], source={"title": "Other"})
    async with Client(build_server(settings, svc)) as client:
        ref = (await search(client, "private"))["passage_ref"]

        async def rejected(source, reference):
            with pytest.raises(ToolError, match="search_text") as error:
                await client.call_tool("get_source", {"source": source, "passage_ref": reference})
            assert "private" not in str(error.value)

        await rejected("2", ref)
        await rejected("Manual", ref)
        await rejected("1", "invalid")
        k.save_passages([{"id": 1, "text": body + "y"}])
        await rejected("1", ref)
        updated = (await search(client, "private"))["passage_ref"]
        k.save_passages(delete_ids=[1])
        await rejected("1", updated)


async def test_reference_shows_current_status_and_keeps_source_lookup(settings, svc):
    k = svc.knowledge
    k.save_passages([{"text": "original passage"}], source={"title": "Manual"})
    async with Client(build_server(settings, svc)) as client:
        hit = await search(client, "original")
        for status in ("authorized", "disputed"):
            with sqlite3.connect(k.path) as con:
                con.execute("UPDATE passages SET status = ? WHERE id = 1", (status,))
            out = (await client.call_tool("get_source", {"source": "1", "passage_ref": hit["passage_ref"]})).data
            assert out["passage"]["fact_status"] == status
            assert bool(out["warnings"]) == (status == "disputed")
        legacy = (await client.call_tool("get_source", {"source": "Manual"})).data
        assert legacy == k.get_source("1")
        assert legacy["passages"][0]["text"] == "original passage"
