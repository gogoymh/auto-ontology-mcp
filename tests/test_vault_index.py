"""index_vault: the user's Obsidian vault indexed without a model (AOM-239).

A small mixed Korean/English vault is indexed into passages (one per heading section), one Term per
note and links_to relations between notes, then edited, renamed and deleted to check that a rerun
reads only what changed.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client

from auto_ontology_mcp.__main__ import main
from auto_ontology_mcp.errors import KnowledgeError
from auto_ontology_mcp.server import build_server
from auto_ontology_mcp.service import OntologyService
from auto_ontology_mcp.textindex import MAX_PASSAGE_CHARS

NOTES = {
    "Spaced Repetition.md": """---
aliases: [간격 반복]
tags: [learning]
---
# Spaced Repetition

Reviewing at growing intervals beats cramming. See [[Forgetting Curve]] and [[Memory/Retrieval Practice|retrieval]].

## Schedule

Review after one day, then three days, then a week. #method
""",
    "Forgetting Curve.md": """# 망각 곡선

에빙하우스는 기억이 시간이 지나며 빠르게 줄어든다는 것을 보였다. [[Ebbinghaus#Life]]
""",
    "People/Ebbinghaus.md": """---
title: Ebbinghaus
---
## Life

Hermann Ebbinghaus measured his own memory of nonsense syllables.

![[Memory Palace]]
""",
    "Memory/Retrieval Practice.md": """# Retrieval Practice

Recalling beats rereading; pair it with [spacing](../Spaced%20Repetition.md). Also [[Missing Note]].
""",
    "Memory Palace.md": """# Memory Palace

Place items along a familiar route.

```python
# not a heading inside a code fence
print("route")
```

## Route

Walk the route in your mind.
""",
    "일기/2026-12-01.md": """## 회고

오늘은 간격 반복으로 영어 단어를 외웠다. [[Spaced Repetition]]
""",
    "Empty.md": "",
    "Only Front.md": "---\ntitle: Only Front\n---\n",
}


def write_vault(root: Path, notes: dict[str, str] = NOTES) -> Path:
    for rel, text in notes.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture()
def vault_dir(tmp_path: Path) -> Path:
    return write_vault(tmp_path / "vault")


@pytest.fixture()
def vsettings(settings, vault_dir):
    return replace(settings, vault=vault_dir)


@pytest.fixture()
def ksvc(vsettings) -> OntologyService:
    return OntologyService(vsettings)


def passage_ids(svc: OntologyService) -> dict[str, list[int]]:
    with sqlite3.connect(svc.knowledge.path) as con:
        rows = con.execute(
            "SELECT s.original, p.id FROM passages p JOIN sources s ON s.id = p.source_id ORDER BY p.id"
        ).fetchall()
    out: dict[str, list[int]] = {}
    for original, pid in rows:
        out.setdefault(original, []).append(pid)
    return out


def links(svc: OntologyService) -> set[tuple[str, str]]:
    svc.knowledge.index.sync()
    with sqlite3.connect(svc.knowledge.path) as con:
        return set(con.execute("SELECT from_term, to_term FROM term_relations WHERE relation = 'links_to'").fetchall())


def changelog(svc: OntologyService) -> int:
    return int(svc.store.scalar("SELECT COUNT(*) FROM changelog"))


def test_search_text_finds_note_section_with_heading_link(ksvc):
    out = ksvc.knowledge.index_vault()
    assert out["added"] == len(NOTES) and out["scanned"] == len(NOTES), out
    hits = [h for h in ksvc.knowledge.search_text("기억")["hits"] if h["kind"] == "passage"]
    assert hits and hits[0]["link"] == "[[Forgetting Curve#망각 곡선]]", hits
    assert "기억이" in hits[0]["text"]
    schedule = [h for h in ksvc.knowledge.search_text("three days")["hits"] if h["kind"] == "passage"]
    assert schedule[0]["link"] == "[[Spaced Repetition#Schedule]]"
    # Frontmatter is not passage text; aliases are synonyms and tags (frontmatter and #tags) go on the source.
    with sqlite3.connect(ksvc.knowledge.path) as con:
        assert not con.execute("SELECT 1 FROM passages WHERE text LIKE '%aliases%'").fetchone()
        tags = con.execute("SELECT tags FROM sources WHERE original = 'Spaced Repetition.md'").fetchone()[0]
    assert set(json.loads(tags)) == {"learning", "method"}
    term = ksvc.get_term("간격 반복", datasource="knowledge")
    assert term["name"] == "Spaced Repetition"


WALK = """
    WITH RECURSIVE walk(id, name, depth) AS (
        SELECT id, name, 0 FROM terms WHERE name = 'Spaced Repetition'
        UNION ALL
        SELECT r.to_term_id, r.to_term, walk.depth + 1
        FROM term_relations r JOIN walk ON r.from_term_id = walk.id
        WHERE r.relation = 'links_to' AND walk.depth < 3
    )
    SELECT DISTINCT name, depth FROM walk WHERE depth = 2 ORDER BY name
"""


def test_wikilinks_become_relations_reachable_by_recursive_sql(ksvc):
    out = ksvc.knowledge.index_vault()
    assert links(ksvc) == {
        ("Spaced Repetition", "Forgetting Curve"),  # [[note]]
        ("Spaced Repetition", "Retrieval Practice"),  # [[folder/note|alias]]
        ("Forgetting Curve", "Ebbinghaus"),  # [[note#heading]]
        ("Ebbinghaus", "Memory Palace"),  # ![[embed]]
        ("Retrieval Practice", "Spaced Repetition"),  # [text](../note.md)
        ("2026-12-01", "Spaced Repetition"),
    }
    assert out["links"] == 6
    check = ksvc.validate_sql(WALK, datasource="knowledge")
    assert check["valid"], check
    rows = ksvc.run_sql(WALK, datasource="knowledge")["rows"]
    names = {r["name"] if isinstance(r, dict) else r[0] for r in rows}
    assert "Ebbinghaus" in names, rows
    with sqlite3.connect(ksvc.knowledge.path) as con:
        source, evidence, where = con.execute(
            "SELECT s.original, r.evidence, r.description FROM term_relations r JOIN sources s ON s.id = r.source_id "
            "WHERE r.from_term = 'Forgetting Curve'"
        ).fetchone()
    assert source == "Forgetting Curve.md" and "[[Ebbinghaus#Life]]" in evidence and where == "line 3 under '망각 곡선'"


def test_unresolved_links_create_no_concepts(ksvc):
    out = ksvc.knowledge.index_vault()
    assert {"note": "Memory/Retrieval Practice.md", "target": "Missing Note", "line": 3} in out["unresolved_links"]
    names = {t["name"] for t in ksvc.store.terms(ksvc.knowledge.ds()["id"])}
    assert "Missing Note" not in names
    assert {"Spaced Repetition", "Forgetting Curve", "Ebbinghaus", "Memory Palace", "Retrieval Practice"} <= names


def test_rerun_skips_unchanged_notes(ksvc):
    ksvc.knowledge.index_vault()
    before, log = passage_ids(ksvc), changelog(ksvc)
    again = ksvc.knowledge.index_vault()
    assert again["unchanged"] == len(NOTES) and again["added"] == again["changed"] == again["removed"] == 0, again
    assert again["passages"] == 0 and again["links"] == 6
    assert passage_ids(ksvc) == before and changelog(ksvc) == log


def test_changed_note_replaces_only_its_passages(ksvc, vault_dir):
    ksvc.knowledge.index_vault()
    before = passage_ids(ksvc)
    (vault_dir / "Spaced Repetition.md").write_text(
        "# Spaced Repetition\n\nReviewing at growing intervals beats cramming.\n\n## Schedule\n\nReview weekly now.\n",
        encoding="utf-8",
    )
    out = ksvc.knowledge.index_vault()
    assert out["changed"] == 1 and out["unchanged"] == len(NOTES) - 1, out
    after = passage_ids(ksvc)
    for note, ids in before.items():
        if note != "Spaced Repetition.md":
            assert after[note] == ids, note
    assert after["Spaced Repetition.md"] != before["Spaced Repetition.md"]
    assert ksvc.knowledge.search_text("weekly")["hits"][0]["link"] == "[[Spaced Repetition#Schedule]]"
    assert not [h for h in ksvc.knowledge.search_text("three days")["hits"] if h["kind"] == "passage"]
    current = links(ksvc)
    assert ("Spaced Repetition", "Forgetting Curve") not in current
    assert ("Spaced Repetition", "Retrieval Practice") not in current
    assert ("Forgetting Curve", "Ebbinghaus") in current


def test_deleted_note_removes_passages_and_links(ksvc, vault_dir):
    ksvc.knowledge.index_vault()
    (vault_dir / "Forgetting Curve.md").unlink()
    out = ksvc.knowledge.index_vault()
    assert out["removed"] == 1, out
    assert "Forgetting Curve.md" not in passage_ids(ksvc)
    current = links(ksvc)
    assert not {pair for pair in current if "Forgetting Curve" in pair}
    assert {"note": "Spaced Repetition.md", "target": "Forgetting Curve", "line": 7} in out["unresolved_links"]
    assert "Forgetting Curve" not in {t["name"] for t in ksvc.store.terms(ksvc.knowledge.ds()["id"])}
    assert not [h for h in ksvc.knowledge.search_text("에빙하우스")["hits"] if h["kind"] == "passage"]


def test_renamed_note_keeps_ids(ksvc, vault_dir):
    ksvc.knowledge.index_vault()
    before = passage_ids(ksvc)
    term_before = ksvc.get_term("Memory Palace", datasource="knowledge")["id"]
    (vault_dir / "Archive").mkdir()
    (vault_dir / "Memory Palace.md").rename(vault_dir / "Archive" / "Method of Loci.md")
    out = ksvc.knowledge.index_vault()
    assert out["renamed"] == 1 and out["added"] == out["removed"] == 0, out
    assert out["renames"] == [{"from": "Memory Palace.md", "to": "Archive/Method of Loci.md"}]
    after = passage_ids(ksvc)
    assert after["Archive/Method of Loci.md"] == before["Memory Palace.md"]
    term = ksvc.get_term("Method of Loci", datasource="knowledge")
    assert term["id"] == term_before
    hit = [h for h in ksvc.knowledge.search_text("familiar route")["hits"] if h["kind"] == "passage"][0]
    assert hit["link"] == "[[Archive/Method of Loci#Memory Palace]]"
    # The embed ![[Memory Palace]] in Ebbinghaus no longer resolves.
    assert ("Ebbinghaus", "Method of Loci") not in links(ksvc)


def test_skips_excluded_and_unsafe_paths(ksvc, vault_dir, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("# Secret\n\nNot in the vault.\n", encoding="utf-8")
    extra = {
        ".obsidian/workspace.md": "# config",
        ".trash/old.md": "# old",
        ".hidden/note.md": "# hidden",
        "auto-ontology/Spaced Repetition.md": "# exported page",
        "auto-ontology/originals/Paper.md": "# saved original",
        "Templates/Daily.md": "# {{date}}",
    }
    write_vault(vault_dir, extra)
    (vault_dir / "Linked.md").symlink_to(outside)
    out = ksvc.knowledge.index_vault(exclude=["Templates/*"])
    reasons = {s["path"]: s["reason"] for s in out["skipped"]}
    assert reasons[".obsidian/"] == "Obsidian settings folder"
    assert reasons[".trash/"] == "Obsidian trash"
    assert reasons[".hidden/"] == "hidden folder"
    assert reasons["auto-ontology/"] == "pages written by export_wiki"
    assert reasons["auto-ontology/originals/"].startswith("originals saved by the model")
    assert reasons["Linked.md"] == "symlink outside the vault"
    assert reasons["Templates/"].startswith("excluded by")
    assert out["added"] == len(NOTES), out
    assert not ksvc.knowledge.search_text("Secret")["hits"]


def test_originals_folder_is_skipped_without_a_vault_setting(settings, tmp_path):
    """Without AUTO_ONTOLOGY_VAULT the export folder is the vault: originals and generated pages stay out."""
    svc = OntologyService(settings)
    root = svc.knowledge.vault_root
    write_vault(root, {"Note.md": "# Note\n\nPlain words.\n", "originals/Paper.md": "# Paper\n\nSaved by the model.\n"})
    (root / "Generated.md").write_text("---\ngenerated_by: auto-ontology-mcp\n---\n# Page\n", encoding="utf-8")
    out = svc.knowledge.index_vault()
    reasons = {s["path"]: s["reason"] for s in out["skipped"]}
    assert reasons["originals/"].startswith("originals saved by the model")
    assert reasons["Generated.md"] == "page written by export_wiki"
    assert out["added"] == 1


def test_note_saved_by_the_model_is_not_indexed_twice(ksvc):
    ksvc.knowledge.save_passages(
        [{"text": "Loci: rooms along a route.", "heading": "Memory Palace"}],
        source={"title": "Memory Palace", "kind": "note", "original": "Memory Palace.md"},
    )
    out = ksvc.knowledge.index_vault()
    assert out["already_modeled"] == ["Memory Palace.md"] and out["added"] == len(NOTES) - 1, out
    assert passage_ids(ksvc)["Memory Palace.md"] and len(passage_ids(ksvc)["Memory Palace.md"]) == 1


def test_oversized_and_undecodable_notes_are_skipped(ksvc, vault_dir):
    (vault_dir / "Huge.md").write_text("# Huge\n\n" + "word " * 450_000, encoding="utf-8")
    (vault_dir / "Latin1.md").write_bytes("# Caf\xe9\n\nna\xefve\n".encode("latin-1"))
    out = ksvc.knowledge.index_vault()
    reasons = {s["path"]: s["reason"] for s in out["skipped"]}
    assert reasons["Huge.md"].startswith("larger than 2 MB")
    assert reasons["Latin1.md"] == "not UTF-8 text"
    assert out["added"] == len(NOTES)


def test_malformed_frontmatter_warns_without_failing(ksvc, vault_dir):
    (vault_dir / "Broken.md").write_text("---\ntitle: [unclosed\ntags: : :\n---\n# Broken\n\nStill indexed.\n", encoding="utf-8")
    (vault_dir / "List.md").write_text("---\n- a\n- b\n---\nBody text.\n", encoding="utf-8")
    out = ksvc.knowledge.index_vault()
    assert out["added"] == len(NOTES) + 2, out
    assert any(w.startswith("Broken.md: frontmatter is not valid YAML") for w in out["warnings"]), out["warnings"]
    assert any(w.startswith("List.md: frontmatter is not a mapping") for w in out["warnings"])
    assert ksvc.knowledge.search_text("Still indexed")["hits"][0]["link"] == "[[Broken#Broken]]"
    ids = passage_ids(ksvc)
    assert "Empty.md" not in ids and "Only Front.md" not in ids  # no text, no passage, no failure


def test_path_outside_vault_is_rejected(ksvc, vault_dir):
    for bad in ("..", "../elsewhere", "Memory/../../x", str(vault_dir.parent)):
        with pytest.raises(KnowledgeError):
            ksvc.knowledge.index_vault(path=bad)
    out = ksvc.knowledge.index_vault(path="Memory")
    assert out["added"] == 1 and out["path"] == "Memory"
    # The link to ../Spaced Repetition.md waits for that note to be indexed, and is not unresolved.
    assert out["unresolved_links"] == [{"note": "Memory/Retrieval Practice.md", "target": "Missing Note", "line": 3}]


def test_dry_run_writes_nothing(ksvc):
    out = ksvc.knowledge.index_vault(dry_run=True)
    assert out["dry_run"] and out["added"] == len(NOTES) and out["links"] == 6 and out["passages"] > 0, out
    assert not ksvc.knowledge.path.exists() and ksvc.store.datasource_by_name("knowledge") is None
    ksvc.knowledge.index_vault()
    log, ids = changelog(ksvc), passage_ids(ksvc)
    (ksvc.knowledge.vault_root / "Forgetting Curve.md").unlink()
    preview = ksvc.knowledge.index_vault(dry_run=True)
    assert preview["removed"] == 1 and preview["dry_run"]
    assert changelog(ksvc) == log and passage_ids(ksvc) == ids


def test_code_fence_hash_is_not_a_heading(ksvc):
    ksvc.knowledge.index_vault()
    with sqlite3.connect(ksvc.knowledge.path) as con:
        rows = con.execute(
            "SELECT p.heading, p.text FROM passages p JOIN sources s ON s.id = p.source_id "
            "WHERE s.original = 'Memory Palace.md' ORDER BY p.id"
        ).fetchall()
    assert [h for h, _ in rows] == ["Memory Palace", "Route"]
    assert "# not a heading inside a code fence" in rows[0][1]


def test_long_section_splits_under_passage_limit(ksvc, vault_dir):
    paragraphs = [f"문단 {i}. " + "긴 문단의 문장입니다. " * 120 for i in range(8)]  # about 1,600 characters each
    long_line = "x" * (MAX_PASSAGE_CHARS + 1500)
    (vault_dir / "Long.md").write_text("# Long\n\n" + "\n\n".join(paragraphs) + "\n\n" + long_line + "\n", encoding="utf-8")
    ksvc.knowledge.index_vault()
    with sqlite3.connect(ksvc.knowledge.path) as con:
        rows = con.execute(
            "SELECT p.heading, length(p.text), p.text FROM passages p JOIN sources s ON s.id = p.source_id WHERE s.original = 'Long.md'"
        ).fetchall()
    assert len(rows) >= 4 and all(h == "Long" and n <= MAX_PASSAGE_CHARS for h, n, _ in rows), [(h, n) for h, n, _ in rows]
    assert sum(t.count("긴 문단의 문장입니다.") for _, _, t in rows) == 120 * 8  # cut at paragraphs, nothing lost
    assert all(t.startswith(("문단 ", "x")) for _, _, t in rows)
    assert sum(t.count("x") for _, _, t in rows) == len(long_line)


async def test_mcp_index_vault_tool(vsettings):
    async with Client(build_server(vsettings)) as client:
        result = await client.call_tool("index_vault", {"dry_run": True})
        data = result.structured_content
        assert data["dry_run"] is True and data["added"] == len(NOTES)
        result = await client.call_tool("index_vault", {})
        data = result.structured_content
        assert data["added"] == len(NOTES) and data["links"] == 6
        found = await client.call_tool("search_text", {"query": "nonsense syllables"})
        assert found.structured_content["hits"][0]["link"] == "[[People/Ebbinghaus#Life]]"
        tools = {t.name: t for t in await client.list_tools()}
        assert tools["index_vault"].annotations.read_only_hint is False
        assert "before search_text" in tools["index_vault"].description
        guide = (await client.read_resource("ontology://guide"))[0].text
        prompt = await client.get_prompt("remember", {"what": "my notes"})
        assert "index_vault first" in guide and "index_vault first" in prompt.messages[0].content.text


def test_cli_index_vault(vsettings, monkeypatch, capsys):
    monkeypatch.setenv("AUTO_ONTOLOGY_HOME", str(vsettings.home))
    monkeypatch.setenv("AUTO_ONTOLOGY_VAULT", str(vsettings.vault))
    main(["index-vault", "--exclude", "일기/*", "--dry-run"])
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] and preview["added"] == len(NOTES) - 1
    assert {"path": "일기/", "reason": "excluded by '일기/*'"} in preview["skipped"]
    main(["index-vault"])
    out = json.loads(capsys.readouterr().out)
    assert out["added"] == len(NOTES) and not out["dry_run"]
    assert set(out) >= {
        "scanned", "added", "changed", "unchanged", "renamed", "removed", "passages", "links", "unresolved_links",
        "skipped", "warnings", "dry_run",
    }


def test_index_vault_speed(settings, tmp_path):
    root = tmp_path / "big"
    notes = {
        f"Folder {i % 10}/Note {i}.md": f"---\ntags: [t{i % 7}]\n---\n# Note {i}\n\n본문 {i}은 [[Note {(i + 1) % 300}]]와 "
        f"[[Note {(i * 7) % 300}|other]]로 이어진다.\n\n## Detail\n\nDetail text number {i}.\n"
        for i in range(300)
    }
    write_vault(root, notes)
    svc = OntologyService(replace(settings, vault=root, semantic_search=False))
    started = time.perf_counter()
    first = svc.knowledge.index_vault()
    first_s = time.perf_counter() - started
    started = time.perf_counter()
    again = svc.knowledge.index_vault()
    again_s = time.perf_counter() - started
    assert first["added"] == 300 and again["unchanged"] == 300
    assert first_s < 10 and again_s < 2, (first_s, again_s)


def test_limit_leaves_the_rest_for_the_next_call(ksvc):
    first = ksvc.knowledge.index_vault(limit=3)
    assert first["added"] == 3 and first["remaining"] == len(NOTES) - 3 and "again" in first["next_step"], first
    second = ksvc.knowledge.index_vault(limit=100)
    assert second["added"] == len(NOTES) - 3 and second["unchanged"] == 3 and "remaining" not in second
    assert second["links"] == 6 and len(links(ksvc)) == 6
