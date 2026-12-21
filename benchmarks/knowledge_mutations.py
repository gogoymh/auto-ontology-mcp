#!/usr/bin/env python3
"""Does ``validate_sql`` catch silent mistakes in SQL over the knowledge store, on a store it was never tuned for?

``sql_mutations.py`` measures the structured side (Text-to-SQL over a database). This benchmark does the
same for the knowledge store a person builds with save_concept, save_passages and add_records: the FTS
tables (passages_fts, terms_fts, sources_fts), terms, term_relations, the passage_terms and term_sources
bridges, sources and an entity record table.

The store is built here, through KnowledgeStore's public API, from a domain (fermentation science) that
no check was written against. Every correct query is paired with its question, and general mutation
operators rewrite its syntax tree:

* ``rank_order_flip``         an FTS ``rank`` or ``bm25()`` order turns from best-first to worst-first
* ``relation_type_drop``      the ``relation = '...'`` condition the question names is dropped
* ``relation_direction_flip`` ``from_term`` and ``to_term`` (and their ids) trade places
* ``bridge_fan_out``          COUNT(DISTINCT ...) loses DISTINCT, or a passage_terms / term_sources bridge is joined in
* ``status_filter_drop``      the approval condition (``status = 'authorized'``) a "verified" question needs is dropped or loosened
* ``depth_bound_drop``        the depth bound of a WITH RECURSIVE walk is dropped
* ``retired_fact_read``       the current-fact condition (``status NOT IN ('superseded', 'retracted')``) is dropped or loosened

Both the original and the mutant are run on the store; a mutant whose result equals the original's is not
a wrong query and is dropped. A mutant counts as caught when ``validate_sql`` returns an error or a warning
for it. An original that gets one is a false alarm. An exception from ``validate_sql`` is an error.

    uv run python benchmarks/knowledge_mutations.py
    uv run python benchmarks/knowledge_mutations.py --min-pairs 150 --min-recall 0.8 --max-false-positives 0 --max-errors 0 --max-mean-ms 50
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterator

import sqlglot
from sqlglot import exp

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sql_mutations as sm  # noqa: E402

from auto_ontology_mcp.config import Settings  # noqa: E402
from auto_ontology_mcp.service import OntologyService  # noqa: E402

FIRST_CONTACT = Path(__file__).resolve().parent / "knowledge_mutations_first_contact.json"
SEED = 318
DATASOURCE = "knowledge"
OPERATORS = (
    "rank_order_flip",
    "relation_type_drop",
    "relation_direction_flip",
    "bridge_fan_out",
    "status_filter_drop",
    "depth_bound_drop",
    "retired_fact_read",
)
RETIRED = ("superseded", "retracted")
APPROVED = "authorized"

# ------------------------------------------------------------------ the store
# (name, Korean name, English definition, Korean definition, [(relation, target, status or None)], certified)
CONCEPTS: list[tuple[str, str, str, str, list[tuple[str, str, str | None]], bool]] = [
    ("Microorganism", "미생물", "A living thing too small to see without a microscope.", "현미경 없이는 보이지 않는 작은 생물이다.", [], True),
    ("Bacterium", "세균", "A single-celled microorganism without a nucleus.", "핵이 없는 단세포 미생물이다.", [("is_a", "Microorganism", None)], True),
    ("Fungus", "균류", "A microorganism that feeds on organic matter and grows by spores.", "유기물을 먹고 포자로 번식하는 미생물이다.", [("is_a", "Microorganism", None)], False),
    ("Yeast", "효모", "A single-celled fungus that turns sugar into alcohol.", "당을 알코올로 바꾸는 단세포 균류이다.", [("is_a", "Fungus", None)], True),
    ("Mold", "곰팡이", "A fungus that grows in threads on food.", "음식 위에서 실처럼 자라는 균류이다.", [("is_a", "Fungus", None)], False),
    ("Lactic Acid Bacterium", "젖산균", "A bacterium that turns sugar into lactic acid.", "당을 젖산으로 바꾸는 세균이다.", [("is_a", "Bacterium", None)], True),
    ("Acetic Acid Bacterium", "초산균", "A bacterium that turns ethanol into acetic acid.", "에탄올을 초산으로 바꾸는 세균이다.", [("is_a", "Bacterium", None)], False),
    ("Lactobacillus", "락토바실러스", "A rod-shaped lactic acid bacterium found in yogurt and kimchi.", "요거트와 김치에 사는 막대 모양 젖산균이다.", [("is_a", "Lactic Acid Bacterium", None)], False),
    ("Leuconostoc", "류코노스톡", "A lactic acid bacterium that starts kimchi fermentation.", "김치 발효를 처음 시작하는 젖산균이다.", [("is_a", "Lactic Acid Bacterium", None), ("related_to", "Lactobacillus", None)], False),
    ("Bacillus Subtilis", "고초균", "A hay bacterium that ferments soybeans into natto.", "콩을 낫토로 발효시키는 고초균이다.", [("is_a", "Bacterium", None)], False),
    ("Saccharomyces Cerevisiae", "사카로미세스", "The brewing yeast used for beer, wine and bread.", "맥주와 와인과 빵에 쓰는 양조 효모이다.", [("is_a", "Yeast", None)], True),
    ("Aspergillus Oryzae", "누룩곰팡이", "The mold grown on rice to make koji.", "쌀에 키워 코지를 만드는 곰팡이이다.", [("is_a", "Mold", None)], False),
    ("Fermentation", "발효", "The breakdown of sugar by microorganisms without oxygen.", "미생물이 산소 없이 당을 분해하는 과정이다.", [], True),
    ("Lactic Fermentation", "젖산 발효", "Fermentation that makes lactic acid from sugar.", "당에서 젖산을 만드는 발효이다.",
     [("is_a", "Fermentation", None), ("depends_on", "Lactic Acid Bacterium", None), ("produces", "Lactic Acid", None)], True),
    ("Alcoholic Fermentation", "알코올 발효", "Fermentation that makes ethanol and carbon dioxide from sugar.", "당에서 에탄올과 이산화탄소를 만드는 발효이다.",
     [("is_a", "Fermentation", None), ("depends_on", "Yeast", None), ("produces", "Ethanol", None), ("produces", "Carbon Dioxide", None)], True),
    ("Acetic Fermentation", "초산 발효", "Fermentation that turns ethanol into acetic acid.", "에탄올을 초산으로 바꾸는 발효이다.",
     [("is_a", "Fermentation", None), ("depends_on", "Acetic Acid Bacterium", None), ("depends_on", "Alcoholic Fermentation", None),
      ("produces", "Acetic Acid", None)], False),
    ("Fermented Food", "발효 식품", "Food made or preserved by fermentation.", "발효로 만들거나 보존한 음식이다.", [("depends_on", "Fermentation", None)], True),
    ("Fermented Vegetable", "발효 채소", "Vegetables preserved by lactic fermentation.", "젖산 발효로 보존한 채소이다.", [("is_a", "Fermented Food", None)], False),
    ("Kimchi", "김치", "Korean fermented cabbage seasoned with chili and garlic.", "고춧가루와 마늘로 버무려 발효시킨 배추이다.",
     [("is_a", "Fermented Vegetable", None), ("depends_on", "Lactic Fermentation", None), ("related_to", "Sauerkraut", None)], True),
    ("Sauerkraut", "사워크라우트", "German fermented shredded cabbage.", "잘게 썬 양배추를 발효시킨 독일 음식이다.",
     [("is_a", "Fermented Vegetable", None), ("depends_on", "Lactic Fermentation", None)], False),
    ("Fermented Dairy", "발효 유제품", "Milk products made by fermentation.", "우유를 발효시켜 만든 제품이다.", [("is_a", "Fermented Food", None)], False),
    ("Yogurt", "요거트", "Milk thickened by lactic acid bacteria.", "젖산균으로 걸쭉해진 우유이다.",
     [("is_a", "Fermented Dairy", None), ("depends_on", "Lactic Fermentation", None)], True),
    ("Kefir", "케피어", "A sour fermented milk drink made with kefir grains.", "케피어 그레인으로 만든 신 발효유 음료이다.",
     [("is_a", "Fermented Dairy", None), ("is_a", "Fermented Beverage", "retracted"), ("related_to", "Kombucha", "retracted")], False),
    ("Cheese", "치즈", "Milk curd pressed and aged.", "우유 응고물을 눌러 숙성시킨 음식이다.",
     [("is_a", "Fermented Dairy", None), ("related_to", "Wine", "retracted")], False),
    ("Fermented Soybean", "발효 콩", "Soybeans fermented by molds or bacteria.", "곰팡이나 세균으로 발효시킨 콩이다.", [("is_a", "Fermented Food", None)], False),
    ("Doenjang", "된장", "Korean soybean paste aged from meju blocks.", "메주를 숙성시켜 만든 한국의 콩 된장이다.",
     [("is_a", "Fermented Soybean", None), ("depends_on", "Aspergillus Oryzae", None)], True),
    ("Natto", "낫토", "Japanese sticky fermented soybeans.", "끈적한 일본식 발효 콩이다.",
     [("is_a", "Fermented Soybean", None), ("depends_on", "Bacillus Subtilis", None)], False),
    ("Miso", "미소", "Japanese soybean paste fermented with koji.", "코지로 발효시킨 일본식 콩 된장이다.",
     [("is_a", "Fermented Soybean", None), ("related_to", "Doenjang", None)], False),
    ("Soy Sauce", "간장", "A salty liquid pressed from fermented soybeans and wheat.", "발효한 콩과 밀을 짜낸 짠 액체이다.",
     [("is_a", "Fermented Soybean", None), ("is_a", "Fermented Beverage", "superseded")], False),
    ("Fermented Beverage", "발효 음료", "A drink made by fermentation.", "발효로 만든 음료이다.", [("is_a", "Fermented Food", None)], False),
    ("Beer", "맥주", "An alcoholic drink brewed from malted barley and hops.", "보리 맥아와 홉으로 양조한 술이다.",
     [("is_a", "Fermented Beverage", None), ("depends_on", "Alcoholic Fermentation", None), ("related_to", "Makgeolli", None)], True),
    ("Wine", "와인", "An alcoholic drink fermented from grapes.", "포도를 발효시킨 술이다.",
     [("is_a", "Fermented Beverage", None), ("depends_on", "Alcoholic Fermentation", None)], True),
    ("Kombucha", "콤부차", "Sweet tea fermented by a culture of bacteria and yeast.", "세균과 효모 배양체로 발효시킨 단 차이다.",
     [("is_a", "Fermented Beverage", None), ("depends_on", "Acetic Fermentation", None)], False),
    ("Makgeolli", "막걸리", "Korean milky rice wine.", "쌀로 빚은 한국의 탁한 술이다.",
     [("is_a", "Fermented Beverage", None), ("depends_on", "Alcoholic Fermentation", None)], True),
    ("Vinegar", "식초", "A sour liquid of acetic acid made from alcohol.", "알코올에서 만든 초산의 신 액체이다.",
     [("is_a", "Fermented Food", None), ("is_a", "Fermented Beverage", "superseded"), ("depends_on", "Acetic Fermentation", None)], False),
    ("Sourdough", "사워도우", "Bread leavened by wild yeast and lactic acid bacteria.", "야생 효모와 젖산균으로 부풀린 빵이다.",
     [("is_a", "Fermented Food", None), ("depends_on", "Lactic Fermentation", None), ("depends_on", "Alcoholic Fermentation", None)], False),
    ("Koji", "코지", "Rice or barley overgrown with Aspergillus oryzae.", "누룩곰팡이를 키운 쌀이나 보리이다.",
     [("part_of", "Miso", None), ("part_of", "Soy Sauce", None), ("depends_on", "Aspergillus Oryzae", None)], False),
    ("Brine", "소금물", "Salt water that keeps spoilage bacteria out.", "부패균을 막는 소금물이다.", [("part_of", "Kimchi", None), ("part_of", "Sauerkraut", None)], False),
    ("Starter Culture", "스타터", "A small batch of live culture used to start fermentation.", "발효를 시작할 때 넣는 살아 있는 배양체이다.",
     [("part_of", "Yogurt", None), ("part_of", "Sourdough", None)], False),
    ("Rennet", "레닛", "Enzymes that curdle milk for cheese.", "치즈를 만들려고 우유를 굳히는 효소이다.", [("part_of", "Cheese", None)], False),
    ("Wort", "맥즙", "The sugary liquid extracted from malt before brewing.", "양조 전 맥아에서 뽑은 단 액체이다.", [("part_of", "Beer", None)], False),
    ("SCOBY", "스코비", "A symbiotic culture of bacteria and yeast for kombucha.", "콤부차를 만드는 세균과 효모의 공생 배양체이다.",
     [("part_of", "Kombucha", None), ("part_of", "Vinegar", "retracted")], False),
    ("Ethanol", "에탄올", "The alcohol that yeast makes from sugar.", "효모가 당에서 만드는 알코올이다.", [], False),
    ("Lactic Acid", "젖산", "The acid that gives yogurt and kimchi their sour taste.", "요거트와 김치의 신맛을 내는 산이다.", [], False),
    ("Acetic Acid", "초산", "The acid that gives vinegar its sharp taste.", "식초의 톡 쏘는 맛을 내는 산이다.", [], False),
    ("Carbon Dioxide", "이산화탄소", "The gas that makes bread rise and beer fizz.", "빵을 부풀리고 맥주에 거품을 내는 기체이다.", [], False),
    ("Probiotic", "프로바이오틱스", "Live bacteria that are good for the gut.", "장에 좋은 살아 있는 세균이다.",
     [("related_to", "Yogurt", None), ("related_to", "Kimchi", None), ("related_to", "Kefir", None)], False),
    ("Gut Microbiome", "장내 미생물", "The community of microorganisms living in the gut.", "장에 사는 미생물 공동체이다.",
     [("related_to", "Probiotic", None), ("is_a", "Microorganism", "superseded")], False),
]
SOURCES = (
    {"title": "Fermentation Handbook", "kind": "book", "author": "Field Notes Press", "summary": "Processes and cultures of fermentation."},
    {"title": "발효 과학 노트", "kind": "note", "summary": "발효와 미생물에 대한 개인 노트."},
    {"title": "Microbe Field Guide", "kind": "web", "uri": "https://example.org/microbes", "summary": "Bacteria, yeast and molds."},
    {"title": "전통 장과 술", "kind": "web", "uri": "https://example.org/jang", "summary": "된장, 간장, 막걸리 같은 전통 발효 식품."},
)
# Passages about two or more concepts: a passage is counted once however many concepts it is tagged with.
SHARED_PASSAGES = (
    ("Kimchi and sauerkraut are both cabbage kept in brine while lactic fermentation sours it.", ["Kimchi", "Sauerkraut", "Brine"]),
    ("김치와 사워크라우트는 모두 소금물 속에서 젖산 발효로 시어지는 배추이다.", ["Kimchi", "Sauerkraut", "Lactic Fermentation"]),
    ("Yogurt, kefir and cheese all start from milk and a starter culture.", ["Yogurt", "Kefir", "Cheese", "Starter Culture"]),
    ("Beer, wine and makgeolli rely on yeast for alcoholic fermentation.", ["Beer", "Wine", "Makgeolli", "Yeast"]),
    ("맥주와 와인과 막걸리는 효모의 알코올 발효로 만든다.", ["Beer", "Wine", "Makgeolli", "Alcoholic Fermentation"]),
    ("Doenjang, miso and soy sauce are soybean pastes and sauces made with molds.", ["Doenjang", "Miso", "Soy Sauce", "Aspergillus Oryzae"]),
    ("된장과 미소와 간장은 곰팡이로 콩을 발효시킨 장이다.", ["Doenjang", "Miso", "Soy Sauce"]),
    ("Vinegar and kombucha get their sharp taste from acetic fermentation.", ["Vinegar", "Kombucha", "Acetic Fermentation", "Acetic Acid"]),
    ("Lactobacillus and Leuconostoc are the lactic acid bacteria of kimchi.", ["Lactobacillus", "Leuconostoc", "Kimchi"]),
    ("Sourdough rises from carbon dioxide that yeast makes during alcoholic fermentation.", ["Sourdough", "Carbon Dioxide", "Yeast"]),
    ("Probiotic foods such as yogurt and kimchi feed the gut microbiome.", ["Probiotic", "Yogurt", "Kimchi", "Gut Microbiome"]),
    ("프로바이오틱스가 많은 요거트와 김치는 장내 미생물을 돕는다.", ["Probiotic", "Yogurt", "Kimchi"]),
)
PRODUCTS = ("Kimchi", "Sauerkraut", "Yogurt", "Kefir", "Beer", "Wine", "Makgeolli", "Kombucha", "Doenjang", "Vinegar")


def build_store(home: Path, seed: int) -> OntologyService:
    """A knowledge store no check was written against, the same for every run of one seed."""
    rng = random.Random(seed)
    settings = replace(Settings.from_env(), home=home, store_path=home / "ontology.db", token=None, vault=None,
                       semantic_search=False, scan_tables=(), pii_columns=())
    svc = OntologyService(settings)
    k = svc.knowledge
    # Targets first, so every relation finds its Term.
    for name, ko, desc, _ko_desc, _rels, certified in CONCEPTS:
        k.save_concept(name, desc, synonyms=[ko], status="certified" if certified else None)
    for n, (name, _ko, _desc, _ko_desc, rels, _certified) in enumerate(CONCEPTS):
        relations = []
        for relation, target, status in rels:
            entry: dict[str, Any] = {"relation": relation, "target": target}
            if status is None:
                status = APPROVED if rng.random() < 0.5 else "unverified"
            entry["status"] = status
            if status == "retracted":
                entry["retracted_reason"] = "wrong link"
            relations.append(entry)
        if relations:
            source = SOURCES[n % len(SOURCES)] if n % 3 else None
            k.save_concept(name, relations=relations, source=source and {"title": source["title"]}, locator=f"p. {n + 1}")
    by_source: dict[int, list[dict[str, Any]]] = {i: [] for i in range(len(SOURCES))}
    parents = {name: [t for r, t, s in rels if r == "is_a" and s is None] for name, _k, _d, _kd, rels, _c in CONCEPTS}

    def status() -> str:
        roll = rng.random()
        return APPROVED if roll < 0.35 else "superseded" if roll < 0.43 else "retracted" if roll < 0.5 else "unverified"

    for n, (name, ko, desc, ko_desc, _rels, _certified) in enumerate(CONCEPTS):
        tags = [name] + (parents[name][:1] if rng.random() < 0.4 else [])
        by_source[n % len(SOURCES)].append({"text": f"{name}: {desc}", "heading": name, "terms": tags, "status": status()})
        by_source[(n + 1) % len(SOURCES)].append({"text": f"{ko}은 {ko_desc}", "heading": ko, "terms": [name], "status": status()})
    for n, (text, tags) in enumerate(SHARED_PASSAGES):
        by_source[n % len(SOURCES)].append({"text": text, "heading": tags[0], "terms": tags, "status": status()})
    for n, spec in enumerate(SOURCES):
        source = dict(spec)
        source["content"] = " ".join(p["text"] for p in by_source[n])
        k.save_passages(by_source[n], source=source)

    k.define_entity(
        "Batch",
        columns=[
            {"name": "code", "type": "text", "required": True},
            {"name": "product", "type": "text"},
            {"name": "days", "type": "number"},
            {"name": "temp_c", "type": "number"},
            {"name": "ph", "type": "number"},
            {"name": "started_on", "type": "date"},
        ],
        keys=["code"],
    )
    records = []
    for n in range(40):
        product = PRODUCTS[n % len(PRODUCTS)]
        records.append({
            "code": f"B{n + 1:03d}", "product": product, "days": rng.randint(2, 40), "temp_c": rng.randint(4, 30),
            "ph": round(rng.uniform(3.0, 5.5), 1), "started_on": f"2026-{rng.randint(1, 11):02d}-{rng.randint(1, 28):02d}",
            "_status": APPROVED if rng.random() < 0.45 else "unverified",
        })
    added = k.add_records("Batch", records, source={"title": "batch log"})["inserted"]
    retire = rng.sample(added, 12)
    k.edit_records("Batch", "supersede", retire[:6], values={"days": 99})
    k.edit_records("Batch", "retract", retire[6:], values={"retracted_reason": "mislabelled"})
    svc.validate_sql("SELECT 1", datasource=DATASOURCE)
    return svc


# ------------------------------------------------------------------ correct queries
CURRENT_P = "p.status NOT IN ('superseded', 'retracted')"
CURRENT_R = "r.status NOT IN ('superseded', 'retracted')"
CURRENT_B = "b._status NOT IN ('superseded', 'retracted')"


def _walk_down(anchor: str, relation: str, bound: int, *, cte: str = "kinds") -> str:
    return f"""
        WITH RECURSIVE {cte}(id, name, depth) AS (
            SELECT id, name, 0 FROM terms WHERE name = '{anchor}'
            UNION ALL
            SELECT r.from_term_id, r.from_term, {cte}.depth + 1
            FROM term_relations r JOIN {cte} ON r.to_term_id = {cte}.id
            WHERE r.relation = '{relation}' AND {CURRENT_R} AND {cte}.depth < {bound}
        )
        SELECT name, depth FROM {cte} WHERE depth > 0 ORDER BY depth, name"""


def _walk_up(anchor: str, relation: str, bound: int, *, cte: str = "up") -> str:
    return f"""
        WITH RECURSIVE {cte}(id, name, depth) AS (
            SELECT id, name, 0 FROM terms WHERE name = '{anchor}'
            UNION ALL
            SELECT r.to_term_id, r.to_term, {cte}.depth + 1
            FROM term_relations r JOIN {cte} ON r.from_term_id = {cte}.id
            WHERE r.relation = '{relation}' AND {CURRENT_R} AND {cte}.depth < {bound}
        )
        SELECT name, depth FROM {cte} WHERE depth > 0 ORDER BY depth, name"""


def originals() -> list[tuple[str, str, str]]:
    """``(id, question, sql)`` for every correct query."""
    out: list[tuple[str, str, str]] = []

    def add(question: str, sql: str) -> None:
        out.append((f"k{len(out) + 1:02d}", question, " ".join(sql.split())))

    # Full-text search, best match first (FTS5 rank and bm25 are smaller for better matches).
    for word, ko, limit in (("fermentation", "발효", 3), ("yeast", "효모", 4), ("bacteria", "세균", 3), ("milk", "우유", 2)):
        add(f"Show the {limit} current passages that best match '{word}'.", f"""
            SELECT p.id, p.text FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
            WHERE passages_fts MATCH '{word}' AND {CURRENT_P} ORDER BY rank LIMIT {limit}""")
        add(f"'{ko}'와 가장 관련 깊은 현재 구절 {limit}개를 보여 줘.", f"""
            SELECT p.id, p.heading FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
            WHERE passages_fts MATCH '"{ko}"*' AND {CURRENT_P} ORDER BY bm25(passages_fts) LIMIT {limit}""")
    add("Rank every current passage about acid from most to least relevant.", f"""
        SELECT p.id FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
        WHERE passages_fts MATCH 'acid' AND {CURRENT_P} ORDER BY -rank DESC""")
    add("Which 3 current passages best match 'cabbage OR rice'?", f"""
        SELECT p.id, bm25(passages_fts) AS score FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
        WHERE passages_fts MATCH 'cabbage OR rice' AND {CURRENT_P} ORDER BY score LIMIT 3""")
    add("Which 3 concepts best match 'acid'?", "SELECT name FROM terms_fts WHERE terms_fts MATCH 'acid' ORDER BY rank LIMIT 3")
    add("Which source is most relevant to kimchi?", "SELECT title FROM sources_fts WHERE sources_fts MATCH 'kimchi' ORDER BY rank LIMIT 1")
    add("검증된 구절 중 '김치'와 가장 관련 깊은 3개는?", """
        SELECT p.id, p.text FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
        WHERE passages_fts MATCH '"김치"*' AND p.status = 'authorized' ORDER BY rank LIMIT 3""")
    add("Show the 2 verified passages that best match 'yeast OR mold'.", """
        SELECT p.id FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
        WHERE passages_fts MATCH 'yeast OR mold' AND p.status = 'authorized' ORDER BY rank LIMIT 2""")

    # Walks of one relation, with a depth bound.
    add("What are the kinds of Microorganism, up to 2 levels below it?", _walk_down("Microorganism", "is_a", 2))
    add("Bacterium의 하위 종류를 한 단계만 보여 줘.", _walk_down("Bacterium", "is_a", 1, cte="sub"))
    add("List the kinds of Fermented Food one level down.", _walk_down("Fermented Food", "is_a", 1))
    add("Fermented Food의 하위 종류를 두 단계까지 알려 줘.", _walk_down("Fermented Food", "is_a", 2, cte="tree"))
    add("What is Lactobacillus a kind of, up to 2 levels up?", _walk_up("Lactobacillus", "is_a", 2))
    add("Saccharomyces Cerevisiae는 어떤 것의 종류인지 한 단계 위까지 알려 줘.", _walk_up("Saccharomyces Cerevisiae", "is_a", 1, cte="anc"))
    add("What does Vinegar depend on, up to 2 steps away?", _walk_up("Vinegar", "depends_on", 2, cte="needs"))
    add("Kombucha가 의존하는 것을 두 단계까지 알려 줘.", _walk_up("Kombucha", "depends_on", 2))
    add("What depends on Alcoholic Fermentation, up to 2 steps?", _walk_down("Alcoholic Fermentation", "depends_on", 2, cte="users"))

    for anchor in ("Beer", "Sourdough", "Natto", "Yogurt", "Doenjang"):
        add(f"What does {anchor} depend on directly?", _walk_up(anchor, "depends_on", 1, cte="deps"))
        add(f"{anchor}의 바로 위 상위 종류를 보여 줘.", _walk_up(anchor, "is_a", 1, cte="above"))
    for anchor in ("Lactic Fermentation", "Yeast", "Acetic Fermentation"):
        add(f"{anchor}에 의존하는 것은 무엇인가요?",
            f"SELECT r.from_term FROM term_relations r WHERE r.relation = 'depends_on' AND r.to_term = '{anchor}' AND {CURRENT_R} ORDER BY r.from_term")
    for anchor in ("Kombucha", "Cheese", "Beer", "Yogurt", "Sauerkraut"):
        add(f"{anchor}의 구성 요소(part of)는 무엇인가요?",
            f"SELECT r.from_term FROM term_relations r WHERE r.relation = 'part_of' AND r.to_term = '{anchor}' AND {CURRENT_R} ORDER BY r.from_term")

    # One-step relation reads.
    add("What are the parts of Kimchi?", f"SELECT r.from_term FROM term_relations r WHERE r.relation = 'part_of' AND r.to_term = 'Kimchi' AND {CURRENT_R}")
    add("What does Kimchi depend on?", f"SELECT r.to_term FROM term_relations r WHERE r.relation = 'depends_on' AND r.from_term = 'Kimchi' AND {CURRENT_R}")
    add("What does Alcoholic Fermentation produce?",
        f"SELECT r.to_term FROM term_relations r WHERE r.relation = 'produces' AND r.from_term = 'Alcoholic Fermentation' AND {CURRENT_R} ORDER BY r.to_term")
    add("Probiotic is related to which concepts?",
        f"SELECT r.to_term FROM term_relations r WHERE r.relation = 'related_to' AND r.from_term = 'Probiotic' AND {CURRENT_R} ORDER BY r.to_term")
    add("Starter Culture는 무엇의 일부로 들어가나요? (part of 관계)", f"""
        SELECT r.to_term FROM term_relations r JOIN terms t ON t.id = r.from_term_id
        WHERE t.name = 'Starter Culture' AND r.relation = 'part_of' AND {CURRENT_R} ORDER BY r.to_term""")
    add("How many direct kinds of Fermented Beverage are there?",
        f"SELECT COUNT(*) FROM term_relations r WHERE r.relation = 'is_a' AND r.to_term = 'Fermented Beverage' AND {CURRENT_R}")
    add("Fermented Dairy의 직접 하위 종류 중 검증된 is_a 관계만 보여 줘.", """
        SELECT r.from_term FROM term_relations r JOIN terms t ON t.id = r.to_term_id
        WHERE t.name = 'Fermented Dairy' AND r.relation = 'is_a' AND r.status = 'authorized' ORDER BY r.from_term""")
    add("Which verified relations start at Kimchi?",
        "SELECT r.relation, r.to_term FROM term_relations r WHERE r.from_term = 'Kimchi' AND r.status = 'authorized' ORDER BY r.relation, r.to_term")

    # Counts through the passage_terms and term_sources bridges.
    add("How many current passages are about Kimchi or Sauerkraut?", f"""
        SELECT COUNT(DISTINCT p.id) FROM passages p JOIN passage_terms pt ON pt.passage_id = p.id JOIN terms t ON t.id = pt.term_id
        WHERE t.name IN ('Kimchi', 'Sauerkraut') AND {CURRENT_P}""")
    add("요거트, 케피어, 치즈 중 하나라도 다룬 현재 구절은 몇 개인가요?", f"""
        SELECT COUNT(DISTINCT p.id) FROM passages p JOIN passage_terms pt ON pt.passage_id = p.id JOIN terms t ON t.id = pt.term_id
        WHERE t.name IN ('Yogurt', 'Kefir', 'Cheese') AND {CURRENT_P}""")
    add("How many current passages does each source have about any concept?", f"""
        SELECT s.title, COUNT(DISTINCT p.id) FROM sources s JOIN passages p ON p.source_id = s.id
        WHERE {CURRENT_P} AND EXISTS (SELECT 1 FROM passage_terms pt WHERE pt.passage_id = p.id) GROUP BY s.id, s.title ORDER BY s.title""")
    add("How many distinct concepts are tagged in verified passages?", """
        SELECT COUNT(DISTINCT pt.term_id) FROM passages p JOIN passage_terms pt ON pt.passage_id = p.id WHERE p.status = 'authorized'""")
    add("How many sources support the dairy concepts Yogurt, Kefir and Cheese?", """
        SELECT COUNT(DISTINCT ts.source_id) FROM term_sources ts JOIN terms t ON t.id = ts.term_id WHERE t.name IN ('Yogurt', 'Kefir', 'Cheese')""")
    add("How many current passages does each source have?", f"""
        SELECT s.title, COUNT(*) FROM passages p JOIN sources s ON s.id = p.source_id WHERE {CURRENT_P} GROUP BY s.id, s.title ORDER BY s.title""")
    add("각 개념마다 현재 구절이 몇 개씩 달려 있나요?", f"""
        SELECT t.name, COUNT(p.id) FROM terms t JOIN passage_terms pt ON pt.term_id = t.id JOIN passages p ON p.id = pt.passage_id
        WHERE {CURRENT_P} GROUP BY t.name ORDER BY t.name""")
    add("How many current passages are about the kinds of Fermented Soybean (one level down)?", f"""
        WITH RECURSIVE kinds(id, depth) AS (
            SELECT id, 0 FROM terms WHERE name = 'Fermented Soybean'
            UNION ALL
            SELECT r.from_term_id, kinds.depth + 1 FROM term_relations r JOIN kinds ON r.to_term_id = kinds.id
            WHERE r.relation = 'is_a' AND {CURRENT_R} AND kinds.depth < 1)
        SELECT COUNT(DISTINCT p.id) FROM passages p JOIN passage_terms pt ON pt.passage_id = p.id
        WHERE pt.term_id IN (SELECT id FROM kinds WHERE depth > 0) AND {CURRENT_P}""")

    # Status and current facts.
    add("How many verified passages are there?", "SELECT COUNT(*) FROM passages p WHERE p.status = 'authorized'")
    add("검증된 구절은 출처별로 몇 개인가요?", """
        SELECT s.title, COUNT(*) FROM passages p JOIN sources s ON s.id = p.source_id WHERE p.status = 'authorized' GROUP BY s.id, s.title ORDER BY s.title""")
    add("List the certified concepts.", "SELECT name FROM terms WHERE status = 'certified' AND kind = 'concept' ORDER BY name")
    add("검증된 배치 기록의 평균 pH는?", "SELECT AVG(b.ph) FROM batch b WHERE b._status = 'authorized'")
    add("What is the average number of fermentation days per product?",
        f"SELECT b.product, AVG(b.days) FROM batch b WHERE {CURRENT_B} GROUP BY b.product ORDER BY b.product")
    add("How many Kimchi batches are recorded now?", f"SELECT COUNT(*) FROM batch b WHERE b.product = 'Kimchi' AND {CURRENT_B}")
    add("Which verified batches ran above 20 degrees?", "SELECT b.code FROM batch b WHERE b._status = 'authorized' AND b.temp_c > 20 ORDER BY b.code")

    # Full-text search, a relation walk and record aggregates in one SQL.
    add("For each kind of Fermented Beverage with a passage mentioning alcohol, how many current batches are there?", f"""
        WITH RECURSIVE kinds(id, name, depth) AS (
            SELECT id, name, 0 FROM terms WHERE name = 'Fermented Beverage'
            UNION ALL
            SELECT r.from_term_id, r.from_term, kinds.depth + 1 FROM term_relations r JOIN kinds ON r.to_term_id = kinds.id
            WHERE r.relation = 'is_a' AND {CURRENT_R} AND kinds.depth < 1)
        SELECT kinds.name, COUNT(DISTINCT b.id) FROM kinds JOIN batch b ON b.product = kinds.name
        WHERE {CURRENT_B} AND kinds.name IN (
            SELECT t.name FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
            JOIN passage_terms pt ON pt.passage_id = p.id JOIN terms t ON t.id = pt.term_id WHERE passages_fts MATCH 'alcohol OR alcoholic' AND {CURRENT_P})
        GROUP BY kinds.name ORDER BY kinds.name""")
    add("발효 식품의 하위 종류(두 단계) 중 검증된 배치의 평균 발효 일수는 제품별로 얼마인가요?", f"""
        WITH RECURSIVE kinds(id, name, depth) AS (
            SELECT id, name, 0 FROM terms WHERE name = 'Fermented Food'
            UNION ALL
            SELECT r.from_term_id, r.from_term, kinds.depth + 1 FROM term_relations r JOIN kinds ON r.to_term_id = kinds.id
            WHERE r.relation = 'is_a' AND {CURRENT_R} AND kinds.depth < 2)
        SELECT b.product, AVG(b.days) FROM batch b JOIN kinds ON kinds.name = b.product
        WHERE b._status = 'authorized' GROUP BY b.product ORDER BY b.product""")
    add("Which 3 current passages best match 'sour' among concepts that depend on Lactic Fermentation?", f"""
        SELECT p.id, p.heading FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id
        WHERE passages_fts MATCH 'sour OR sours' AND {CURRENT_P} AND p.id IN (
            SELECT pt.passage_id FROM passage_terms pt JOIN terms t ON t.id = pt.term_id JOIN term_relations r ON r.from_term_id = t.id
            WHERE r.relation = 'depends_on' AND r.to_term = 'Lactic Fermentation' AND {CURRENT_R})
        ORDER BY rank LIMIT 3""")
    add("막걸리와 맥주의 현재 배치 수와 '효모' 구절 중 최상위 구절의 출처를 함께 보여 줘.", f"""
        SELECT b.product, COUNT(*) AS batches, (
            SELECT s.title FROM passages_fts JOIN passages p ON p.id = passages_fts.passage_id JOIN sources s ON s.id = p.source_id
            WHERE passages_fts MATCH '"효모"*' AND {CURRENT_P} ORDER BY rank LIMIT 1) AS top_source
        FROM batch b WHERE b.product IN ('Makgeolli', 'Beer') AND {CURRENT_B} GROUP BY b.product ORDER BY b.product""")
    return out


# ------------------------------------------------------------------ operators
Op = Iterator[exp.Expression]


def _score(node: exp.Expression) -> bool:
    """``rank``, ``bm25(...)`` or a column alias of one, with or without a minus sign."""
    node = node.this if isinstance(node, exp.Neg) else node
    if isinstance(node, exp.Column) and node.name.casefold() in ("rank", "score"):
        return True
    return isinstance(node, exp.Anonymous) and str(node.this).casefold() == "bm25"


def rank_order_flip(tree: exp.Expression, question: str, rng: random.Random) -> Op:
    for ordered in list(tree.find_all(exp.Ordered)):
        if not _score(ordered.this):
            continue
        yield sm._swap(tree, ordered, lambda n: exp.Ordered(this=n.this, desc=not n.args.get("desc"), nulls_first=n.args.get("nulls_first")))
        inner = ordered.this.this if isinstance(ordered.this, exp.Neg) else ordered.this
        if isinstance(inner, exp.Column) and inner.name.casefold() == "rank":
            fts = next((t.name for t in tree.find_all(exp.Table) if t.name.casefold().endswith("_fts")), None)
            if fts:
                yield sm._swap(tree, ordered, lambda n, fts=fts: exp.Ordered(
                    this=exp.Anonymous(this="bm25", expressions=[exp.column(fts)]), desc=True))


def _relation_tests(tree: exp.Expression) -> Iterator[exp.Expression]:
    for node in tree.find_all(exp.EQ, exp.In):
        subject = node.this if isinstance(node, exp.In) else next((s for s in (node.left, node.right) if isinstance(s, exp.Column)), None)
        if isinstance(subject, exp.Column) and subject.name.casefold() == "relation":
            yield node


def relation_type_drop(tree: exp.Expression, question: str, rng: random.Random) -> Op:
    for node in list(_relation_tests(tree)):
        dropped = sm._drop(tree, node)
        if dropped is not None:
            yield dropped


_SIDES = {"from_term": "to_term", "to_term": "from_term", "from_term_id": "to_term_id", "to_term_id": "from_term_id"}


def relation_direction_flip(tree: exp.Expression, question: str, rng: random.Random) -> Op:
    columns = [c for c in tree.find_all(exp.Column) if c.name.casefold() in _SIDES]
    if not columns:
        return
    clone = tree.copy()
    for column in [c for c in clone.find_all(exp.Column) if c.name.casefold() in _SIDES]:
        column.set("this", exp.to_identifier(_SIDES[column.name.casefold()]))
    yield clone


_BRIDGES = (("passages", "id", "passage_terms", "passage_id"), ("terms", "id", "passage_terms", "term_id"), ("terms", "id", "term_sources", "term_id"))


def bridge_fan_out(tree: exp.Expression, question: str, rng: random.Random) -> Op:
    for count in list(tree.find_all(exp.Count)):
        if isinstance(count.this, exp.Distinct):
            inner = count.this.expressions[0]
            yield sm._swap(tree, count, lambda n, inner=inner: exp.Count(this=inner.copy()))
            yield sm._swap(tree, count, lambda n: exp.Count(this=exp.Star()))
    for select in list(tree.find_all(exp.Select)):
        if not any(isinstance(a, (exp.Count, exp.Sum, exp.Avg)) and a.find_ancestor(exp.Select) is select
                   for a in select.find_all(exp.Count, exp.Sum, exp.Avg)):
            continue
        read = {t.name.casefold() for t in select.find_all(exp.Table)}
        for alias, table in sm._aliases(select).items():
            for parent, key, bridge, column in _BRIDGES:
                if table != parent or bridge in read:
                    continue
                path = sm._path(tree, select)
                clone = tree.copy()
                target = sm._follow(clone, path)
                on = exp.EQ(this=exp.column(column, table="mx"), expression=exp.column(key, table=alias))
                target.join(exp.to_table(bridge).as_("mx"), on=on, copy=False)
                yield clone


def _status_tests(tree: exp.Expression, wanted: Callable[[exp.Expression], bool]) -> Iterator[exp.Expression]:
    for node in tree.find_all(exp.EQ, exp.In, exp.Not, exp.NEQ):
        subject = node.this.this if isinstance(node, exp.Not) else node.this
        if isinstance(node, exp.Not) and not isinstance(node.this, exp.In):
            continue
        if isinstance(node, exp.In) and isinstance(node.parent, exp.Not):
            continue
        if isinstance(subject, exp.Column) and subject.name.casefold() in ("status", "_status") and wanted(node):
            yield node


def _literals(node: exp.Expression) -> set[str]:
    return {str(lit.this) for lit in node.find_all(exp.Literal) if lit.is_string}


def status_filter_drop(tree: exp.Expression, question: str, rng: random.Random) -> Op:
    for node in list(_status_tests(tree, lambda n: isinstance(n, exp.EQ) and _literals(n) == {APPROVED})):
        dropped = sm._drop(tree, node)
        if dropped is not None:
            yield dropped
        yield sm._swap(tree, node, lambda n: exp.Not(this=exp.In(
            this=n.this.copy(), expressions=[exp.Literal.string(s) for s in RETIRED])))
    for node in list(_status_tests(tree, lambda n: isinstance(n, exp.EQ) and _literals(n) == {"certified"})):
        dropped = sm._drop(tree, node)
        if dropped is not None:
            yield dropped


def depth_bound_drop(tree: exp.Expression, question: str, rng: random.Random) -> Op:
    for cte in list(tree.find_all(exp.CTE)):
        for cmp in list(cte.find_all(exp.LT, exp.LTE)):
            if isinstance(cmp.left, exp.Column) and cmp.left.name.casefold() == "depth" and isinstance(cmp.right, exp.Literal):
                dropped = sm._drop(tree, cmp)
                if dropped is not None:
                    yield dropped


def retired_fact_read(tree: exp.Expression, question: str, rng: random.Random) -> Op:
    for node in list(_status_tests(tree, lambda n: isinstance(n, exp.Not) and _literals(n) == set(RETIRED))):
        dropped = sm._drop(tree, node)
        if dropped is not None:
            yield dropped
        for kept in RETIRED:
            yield sm._swap(tree, node, lambda n, kept=kept: exp.NEQ(
                this=n.this.this.copy(), expression=exp.Literal.string(next(s for s in RETIRED if s != kept))))


MUTATORS: dict[str, Callable[..., Op]] = {name: globals()[name] for name in OPERATORS}


# ------------------------------------------------------------------ run
@dataclass
class Report:
    operators: dict[str, sm.Stats] = field(default_factory=lambda: {name: sm.Stats() for name in OPERATORS})
    originals: int = 0
    false_alarms: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    validations: int = 0
    seconds: float = 0.0

    pairs = sm.Report.pairs
    caught = sm.Report.caught
    recall = sm.Report.recall
    mean_ms = sm.Report.mean_ms


def mutants(qid: str, question: str, sql: str, rng: random.Random) -> Iterator[tuple[str, str]]:
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return
    seen = {tree.sql(dialect="sqlite")}
    for name in OPERATORS:
        try:
            made = list(MUTATORS[name](tree, question, rng))
        except Exception:  # noqa: BLE001 - an operator that cannot handle a query makes nothing for it
            made = []
        for mutated in made:
            text = mutated.sql(dialect="sqlite")
            if text not in seen:
                seen.add(text)
                yield name, text


def run(*, seed: int = SEED, verbose: bool = False) -> Report:
    report = Report()
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory(prefix="aom-knowledge-mutations-") as tmp:
        svc = build_store(Path(tmp), seed)
        con = sqlite3.connect(f"file:{svc.knowledge.path}?mode=ro", uri=True)

        def judge(sql: str, question: str, label: str) -> list[str] | None:
            begun = time.perf_counter()
            try:
                result = svc.validate_sql(sql, datasource=DATASOURCE, question=question)
            except Exception as exc:  # noqa: BLE001 - counted, not raised
                report.errors.append(f"{label}: {type(exc).__name__}: {exc}")
                return None
            finally:
                report.seconds += time.perf_counter() - begun
                report.validations += 1
            return [*result["errors"], *result["warnings"]]

        for qid, question, sql in originals():
            ordered = "order by" in sql.casefold()
            original = sm._result(con, sql, ordered)
            if original is None:
                report.errors.append(f"{qid}: the original does not run: {sql}")
                continue
            kept = []
            for operator, text in mutants(qid, question, sql, rng):
                report.operators[operator].generated += 1
                changed = sm._result(con, text, ordered)
                if changed is not None and changed != original:
                    kept.append((operator, text))
            report.originals += 1
            for message in judge(sql, question, qid) or ():
                report.false_alarms.append((qid, message))
            for operator, text in kept:
                stats = report.operators[operator]
                stats.pairs += 1
                found = judge(text, question, f"{qid}/{operator}")
                if found:
                    stats.caught += 1
                elif found is not None:
                    stats.missed.append(f"{qid}: {text}")
                if verbose:
                    print(f"  {'caught' if found else 'MISSED'} {qid} [{operator}] {text}")
        con.close()
    return report


def _commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True,
                              cwd=Path(__file__).resolve().parent).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--min-pairs", type=int, help="fail below this number of wrong queries that differ from the original")
    parser.add_argument("--min-recall", type=float, help="fail below this share of wrong queries caught (0-1)")
    parser.add_argument("--max-false-positives", type=int, help="fail above this number of original queries flagged")
    parser.add_argument("--max-errors", type=int, help="fail above this number of validate_sql exceptions")
    parser.add_argument("--max-mean-ms", type=float, help="fail above this mean time per validation")
    parser.add_argument("--show-missed", type=int, default=0, help="print up to N missed mutants per operator")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--record-first-contact", action="store_true",
                        help=f"write the score to {FIRST_CONTACT.name} if it does not exist yet (it is never overwritten)")
    args = parser.parse_args(argv)
    report = run(seed=args.seed, verbose=args.verbose)
    print(sm.render(report, show_missed=args.show_missed).replace("[mutations]", "[knowledge mutations]"))
    if args.record_first_contact:
        if FIRST_CONTACT.exists():
            print(f"{FIRST_CONTACT.name} already holds the first score; left unchanged", file=sys.stderr)
        else:
            head = {"commit": _commit(), "date": date.today().isoformat(),
                    "note": "Score of the checks before AOM-318 changed them. Never rewrite this file (MEMORY.md rule 8).",
                    "seed": args.seed}
            FIRST_CONTACT.write_text(json.dumps({**head, **sm.summary(report)}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    problems = []
    alarms = len({i for i, _ in report.false_alarms})
    if args.min_pairs is not None and report.pairs < args.min_pairs:
        problems.append(f"{report.pairs} wrong queries, at least {args.min_pairs} required")
    if args.min_recall is not None and report.recall < args.min_recall:
        problems.append(f"recall {report.recall:.1%} is below {args.min_recall:.1%}")
    if args.max_false_positives is not None and alarms > args.max_false_positives:
        problems.append(f"{alarms} false alarm(s), at most {args.max_false_positives} allowed")
    if args.max_errors is not None and len(report.errors) > args.max_errors:
        problems.append(f"{len(report.errors)} error(s), at most {args.max_errors} allowed")
    if args.max_mean_ms is not None and report.mean_ms > args.max_mean_ms:
        problems.append(f"mean {report.mean_ms:.1f} ms per validation is above {args.max_mean_ms:g} ms")
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
