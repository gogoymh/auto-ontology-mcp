"""Arabic and Persian/Urdu normalization, FTS5 indexing, identifier transliteration, and RTL export."""

from __future__ import annotations

import sqlite3

from auto_ontology_mcp.knowledge import coerce, transliterate_arabic_ident
from auto_ontology_mcp.naming import normalize_text, tokens
from auto_ontology_mcp.service import OntologyService
from auto_ontology_mcp.textindex import query_words


def test_arabic_tokens_fts_coercion_identifiers_and_wiki_rtl(settings, tmp_path):
    # 1. One stemmed token per Arabic word so check_answerable keeps all entities.
    assert tokens("المبيعات والعملاء الفاتورة الطلبات") == ["مبيعات", "عملاء", "فاتورة", "طلبات"]
    assert "متجر" in tokens("الْمُتَجَرُ في مِنْطَقَةِ التِّجَارَة")
    assert normalize_text("إِجْمَالِيُّ الإِيرَادَات") == normalize_text("اجمالي الايرادات")
    assert query_words("فَاتُورَة والعملاء") == ["فاتورة", "عملاء"]

    # 2. Coercion: Eastern/Persian digits, currencies (including trailing dot), vocalized booleans.
    assert coerce("١٬٢٥٠٫٥٠ ر.س", "number") == 1250.5
    assert coerce("1.5 ر.س.", "number") == 1.5
    assert coerce("٤٥٠ د.إ.", "integer") == 450
    assert coerce("٢٠٢٦-١١-١٠", "date") == "2026-11-10"
    assert coerce("نعم", "boolean") == 1 and coerce("لا", "boolean") == 0
    assert coerce("نَعَم", "boolean") == 1 and coerce("لَا", "boolean") == 0

    # 3. Persian/extended Arabic letters mapped; mixed unsupported scripts rejected rather than dropping letters.
    assert transliterate_arabic_ident("پول") == "pwl"
    assert transliterate_arabic_ident("کتاب") == "ktab"
    assert transliterate_arabic_ident("چک") == "chk"
    assert transliterate_arabic_ident("فاتورة 운동") == ""

    svc = OntologyService(settings)
    k = svc.knowledge

    # 4. Colliding transliterated entities & columns disambiguate; display_name accepted in keys/add_records/edit_records;
    #    _label_column picks Arabic label columns ("اسم") over preceding text columns.
    e1 = k.define_entity(
        "سور",
        [
            {"name": "المدينة", "type": "text"},
            {"name": "اسم", "type": "text", "required": True},
            {"name": "سور", "type": "text"},
            {"name": "صور", "type": "text"},
        ],
        keys=["اسم"],
    )
    e2 = k.define_entity("صور", [{"name": "عنوان", "type": "text"}])
    assert e1["table"] == "swr" and e2["table"] == "swr_2"
    assert [c["name"] for c in e1["columns"]] == ["almdynh", "asm", "swr", "swr_2"]
    assert e1["keys"] == ["asm"]
    assert e1["label_column"] == "asm"
    assert e2["label_column"] == "anwan"

    added = k.add_records(
        "سور",
        [{"اسم": "شركة الأمل", "المدينة": "الرياض", "سور": "شمالي", "صور": "واجهة"}],
        source={"title": "دفتر المبيعات", "kind": "note"},
    )
    assert added["inserted"] == [1]
    k.edit_records("سور", "update", [1], {"اسم": "شركة النور"})
    assert svc.run_sql("SELECT asm, swr, swr_2 FROM swr WHERE id = 1", datasource="knowledge")["rows"] == [
        ["شركة النور", "شمالي", "واجهة"]
    ]

    # 5. Full-text search normalizes both indexed rows and queries (vocalized words, prefixes, Alef/Hamza variants).
    k.save_concept("بند مالي", description="الفَاتُورَةُ الأولى")
    k.save_concept("عوائد", description="تقرير الإيرادات السنوية")
    k.save_concept("Greeting", description="Includes Arabic words like سلام in examples.")
    k.save_concept("الطلبات", description="طلبات الشراء")
    k.save_concept("المبيعات", description="مبيعات التجزئة")
    k.save_concept("العملاء", description="حسابات العملاء")
    k.save_concept("الفاتورة", description="فاتورة ضريبية")

    hit_vocalized = k.search_text("فاتورة", kinds=["term"])["hits"]
    assert {h["name"] for h in hit_vocalized} >= {"بند مالي", "الفاتورة"}
    hit_hamza = k.search_text("الايرادات", kinds=["term"])["hits"]
    # The Alef/Hamza variant is a word match; with the semantic model installed, loose semantic
    # neighbours may follow it, so only the lexical hits are pinned.
    assert hit_hamza[0]["name"] == "عوائد"
    assert [h["name"] for h in hit_hamza if h.get("match") != "semantic"] == ["عوائد"]

    ans = svc.check_answerable("المبيعات والعملاء الفاتورة الطلبات", datasource="knowledge")
    assert [e["entity"] for e in ans["entities"]] == ["مبيعات", "عملاء", "فاتورة", "طلبات"]
    assert ans["verdict"] == "answerable"

    # 6. Existing pre-normalization FTS rows rebuild cleanly on schema check or explicit rebuild_fts().
    con = sqlite3.connect(k.path)
    for (trig,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '%_fts_%'").fetchall():
        con.execute(f"DROP TRIGGER {trig}")
    con.execute(
        "CREATE TRIGGER terms_fts_ai AFTER INSERT ON terms BEGIN "
        "INSERT INTO terms_fts (rowid, term_id, name, synonyms, description, body) "
        "VALUES (new.rowid, new.id, new.name, new.synonyms, new.description, new.body); END"
    )
    con.execute("DELETE FROM terms_fts")
    con.execute(
        "INSERT INTO terms_fts (rowid, term_id, name, synonyms, description, body) "
        "SELECT rowid, id, name, synonyms, description, body FROM terms"
    )
    con.commit()
    con.close()

    reopened = OntologyService(settings)
    reopened_hits = reopened.knowledge.search_text("الايرادات", kinds=["term"])["hits"]
    assert [h["name"] for h in reopened_hits if h.get("match") != "semantic"] == ["عوائد"]
    reopened.knowledge.index.rebuild_fts()
    assert {h["name"] for h in reopened.knowledge.search_text("فاتورة", kinds=["term"])["hits"]} >= {"بند مالي", "الفاتورة"}

    # 7. Wiki RTL frontmatter decided from the Term's name, so an English concept mentioning سلام stays LTR.
    vault = tmp_path / "arabic_vault"
    svc.export_wiki(directory=str(vault))
    arabic_page = (vault / "بند مالي.md").read_text(encoding="utf-8")
    english_page = (vault / "Greeting.md").read_text(encoding="utf-8")
    assert "dir: rtl" in arabic_page
    assert "dir: rtl" not in english_page
