"""The README's Citation BibTeX and CITATION.cff name one author, Minhyeong Yu, and agree."""

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
CFF_TEXT = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
CFF = yaml.safe_load(CFF_TEXT)
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
    "project"
]

HANGUL = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
URL = re.compile(r"https?://\S+")
OTHER_NAMES = ("gogoymh", "goyo")


def citation_section() -> str:
    match = re.search(r"^## Citation\n(.*?)(?=^## )", README, re.S | re.M)
    assert match, "README has no '## Citation' section"
    return match.group(1)


def bibtex() -> dict[str, str]:
    block = re.search(
        r"```bibtex\n(@software\{(\w+),\n.*?\n\})\n```", citation_section(), re.S
    )
    assert block, "Citation section has no @software BibTeX block"
    fields = dict(re.findall(r"^\s+(\w+)\s*=\s*\{(.*)\},?$", block.group(1), re.M))
    fields["key"] = block.group(2)
    return fields


def assert_no_other_author(text: str, where: str) -> None:
    assert not HANGUL.search(text), f"{where} still has a Korean name"
    bare = URL.sub("", text).lower()
    for name in OTHER_NAMES:
        assert name not in bare, f"{where} still names {name!r} outside a URL"


def test_cff_author_is_minhyeong_yu_only():
    assert CFF["authors"] == [{"family-names": "Yu", "given-names": "Minhyeong"}]


def test_bibtex_author_and_fields_match_cff():
    fields = bibtex()
    assert fields["author"] == "Yu, Minhyeong"
    assert fields["key"] == "autoontologymcp2026"
    assert fields["title"] == CFF["title"]
    assert fields["version"] == str(CFF["version"])
    assert fields["year"] == str(CFF["date-released"])[:4]
    assert fields["url"] == CFF["url"]
    assert fields["license"] == CFF["license"]


def test_bibtex_version_follows_package():
    assert bibtex()["version"] == PROJECT["version"] == str(CFF["version"])


def test_no_other_author_in_citation_cff_package_or_notice():
    assert_no_other_author(citation_section(), "README Citation section")
    ours = {k: v for k, v in CFF.items() if k != "references"}
    assert_no_other_author(yaml.safe_dump(ours, allow_unicode=True), "CITATION.cff")
    assert [a["name"] for a in PROJECT["authors"]] == ["Minhyeong Yu"]
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8").splitlines()
    assert notice[1] == "Copyright 2026 Minhyeong Yu"


def test_upstream_and_trilogy_are_named():
    refs = CFF["references"]
    assert [r["url"] for r in refs] == ["https://github.com/NVIDIA/auto-ontology"]
    trilogy = [
        line for line in citation_section().splitlines() if "chapter III" in line
    ]
    assert len(trilogy) == 1 and "Ontology Trilogy" in trilogy[0]
