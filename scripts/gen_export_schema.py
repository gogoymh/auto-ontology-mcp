"""Regenerate the shipped JSON Schema of export_ontology's document from export_format.py.

Run:  uv run python scripts/gen_export_schema.py          (writes the file)
      uv run python scripts/gen_export_schema.py --check  (exits 1 when the file is stale)
"""

from __future__ import annotations

import sys
from pathlib import Path

from auto_ontology_mcp.export_format import SCHEMA_FILE, render_schema

TARGET = Path(__file__).resolve().parents[1] / "src" / "auto_ontology_mcp" / "schemas" / SCHEMA_FILE


def main() -> int:
    text = render_schema()
    if "--check" in sys.argv[1:]:
        if not TARGET.exists() or TARGET.read_text(encoding="utf-8") != text:
            print(f"{TARGET.name} is stale; run: uv run python scripts/gen_export_schema.py", file=sys.stderr)
            return 1
        print(f"{TARGET.name} is up to date")
        return 0
    TARGET.write_text(text, encoding="utf-8")
    print(f"wrote {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
