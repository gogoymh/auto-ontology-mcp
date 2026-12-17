"""The README's Citation BibTeX, CITATION.cff (GitHub's "Cite this repository") and
pyproject.toml name the same work: author, title, year, version, URL and license.
The author is Minhyeong Yu alone, in English: no Korean name, handle or company.

The Ontology Trilogy's other chapters (ontology-anything, meta-ontology-lean) use the
same title form ("<Project name>: <tagline>") and key form (name without separators
plus the year), so this mirrors ontology-anything's tests/citation.rs.
"""

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _citation_section() -> str:
    readme = _read("README.md")
    head = "\n## Citation\n"
    assert head in readme, "README.md has a '## Citation' section"
    body = readme.split(head, 1)[1]
    return body.split("\n## ", 1)[0]


def _bibtex(section: str) -> tuple[str, str, dict[str, str]]:
    match = re.search(r"```bibtex\n(.*?)```", section, re.S)
    assert match, "Citation section has a bibtex block"
    lines = match.group(1).strip().splitlines()
    head = re.fullmatch(r"@(\w+)\{([^,]+),", lines[0])
    assert head, f"entry head like '@software{{key,': {lines[0]}"
    fields = {}
    for line in lines[1:]:
        field = re.fullmatch(r"\s*(\w+)\s*=\s*\{(.*)\},?", line)
        if field:
            fields[field.group(1)] = field.group(2)
    return head.group(1), head.group(2), fields


def _project() -> dict:
    return tomllib.loads(_read("pyproject.toml"))["project"]


def _cff() -> dict:
    # Dates stay strings, as cffconvert reads them.
    return yaml.load(_read("CITATION.cff"), Loader=yaml.BaseLoader)


def test_readme_bibtex_matches_citation_cff_and_pyproject():
    kind, key, bib = _bibtex(_citation_section())
    cff = _cff()
    project = _project()

    assert cff["cff-version"] == "1.2.0"
    assert cff["type"] == "software"
    assert kind == "software"

    # Title: "<Project name>: <tagline>", the form the whole Ontology Trilogy uses.
    assert bib["title"] == cff["title"]
    assert bib["title"].startswith("Auto Ontology MCP: ")

    assert bib["version"] == cff["version"] == project["version"]
    assert bib["license"] == cff["license"] == project["license"]

    repository = project["urls"]["Repository"]
    assert bib["url"] == cff["url"] == cff["repository-code"] == repository

    # Year: the release date's year, also the end of the key.
    assert bib["year"] == cff["date-released"][:4]
    assert key == project["name"].replace("-", "") + bib["year"]
    assert key == "autoontologymcp2026"

    # Author: "family, given", as BibTeX and cffconvert write it; "given family" is the
    # package author in pyproject.toml.
    names = [f"{a['family-names']}, {a['given-names']}" for a in cff["authors"]]
    assert bib["author"] == " and ".join(names)
    full = [f"{a['given-names']} {a['family-names']}" for a in cff["authors"]]
    assert full == [a["name"] for a in project["authors"]]

    assert cff["keywords"] == project["keywords"]


def test_citation_cff_references_nvidia_auto_ontology():
    refs = _cff()["references"]
    upstream = _project()["urls"]["Upstream"]
    ref = next(r for r in refs if r.get("repository-code") == upstream)
    assert ref["type"] == "software"
    assert ref["title"] == "Auto Ontology"
    assert ref["url"] == upstream
    assert ref["license"] == "Apache-2.0"
    # The copyright holder exactly as NOTICE names it.
    holder = ref["authors"][0]["name"]
    assert f"Copyright (c) 2024-2026, {holder}." in _read("NOTICE")


def test_citation_section_names_the_trilogy_chapter():
    section = _citation_section()
    lines = [
        ln
        for ln in section.splitlines()
        if "chapter III of the [Ontology Trilogy]" in ln
    ]
    assert len(lines) == 1, (
        "one line says Auto Ontology MCP is chapter III of the Ontology Trilogy"
    )
    assert "Ontology Anything" in lines[0] and "Meta Ontology Lean" in lines[0]
    assert "**Cite this repository**" in section
    assert "[`CITATION.cff`](CITATION.cff)" in section


HANGUL = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
URL = re.compile(r"https?://\S+")
OTHER_NAMES = ("gogoymh", "goyo")


def _assert_no_other_author(text: str, where: str) -> None:
    assert not HANGUL.search(text), f"{where} still has a Korean name"
    bare = URL.sub("", text).lower()
    for name in OTHER_NAMES:
        assert name not in bare, f"{where} still names {name!r} outside a URL"


def test_cff_author_is_minhyeong_yu_only():
    assert _cff()["authors"] == [{"family-names": "Yu", "given-names": "Minhyeong"}]


def test_bibtex_author_is_yu_minhyeong():
    assert _bibtex(_citation_section())[2]["author"] == "Yu, Minhyeong"


def test_no_other_author_in_citation_cff_package_or_notice():
    _assert_no_other_author(_citation_section(), "README Citation section")
    ours = {k: v for k, v in _cff().items() if k != "references"}
    _assert_no_other_author(yaml.safe_dump(ours, allow_unicode=True), "CITATION.cff")
    assert [a["name"] for a in _project()["authors"]] == ["Minhyeong Yu"]
    assert _read("NOTICE").splitlines()[1] == "Copyright 2026 Minhyeong Yu"


def test_upstream_and_trilogy_are_named():
    refs = _cff()["references"]
    assert [r["url"] for r in refs] == ["https://github.com/NVIDIA/auto-ontology"]
    section = _citation_section()
    trilogy = [line for line in section.splitlines() if "chapter III" in line]
    assert len(trilogy) == 1 and "Ontology Trilogy" in trilogy[0]
