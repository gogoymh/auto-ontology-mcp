#!/usr/bin/env python3
"""Verify step 1 of the Preconquer workflow "preconquer-gogoymh-ywdvic to main" is scripts/ship_guard.sh (AOM-244, AOM-255).

    python3 scripts/check_ship_guard_workflow.py   # exit 0 when registered as below, 1 with the reason

- The workflow keeps its three steps; step 1 is a shell step whose command is scripts/ship_guard.sh
  verbatim, so preconquer-to-main never runs and opens no ship PR. tests/test_ship_guard.py covers
  that command.
- Step 3 still runs scripts/pr_sync.sh, which opens the one sync pull request.

PQ_WORKFLOWS points at another workflows folder (default: the user's auto-ontology-mcp project).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

NAME = "preconquer-gogoymh-ywdvic to main"
ROOT = Path(__file__).resolve().parents[1]
HOME = Path(os.environ.get("PRECONQUER_HOME") or Path.home() / ".preconquer")
WORKFLOWS = Path(os.environ.get("PQ_WORKFLOWS") or HOME / "workflows" / "auto-ontology-mcp-6805a3ce")


def fail(msg: str) -> None:
    print(f"FAIL: {msg}")
    sys.exit(1)


def main() -> None:
    found = []
    for path in WORKFLOWS.glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("name") == NAME:
            found.append(data)
    if len(found) != 1:
        fail(f"expected one workflow named {NAME!r} in {WORKFLOWS}, found {len(found)}")
    if found[0].get("id") != 1:
        fail(f"expected wf:1, found {found[0].get('id')!r}")
    steps = found[0].get("steps") or []
    if len(steps) != 3:
        fail(f"expected 3 steps, found {len(steps)}")
    step = steps[0]
    if step.get("kind") != "shell":
        fail("step 1 is not a shell step")
    want = (ROOT / "scripts" / "ship_guard.sh").read_text().strip()
    if (step.get("command") or "").strip() != want:
        fail("step 1 is not scripts/ship_guard.sh verbatim (re-register it with workflow_put)")
    if "scripts/pr_sync.sh" not in (steps[2].get("command") or ""):
        fail("step 3 no longer runs scripts/pr_sync.sh")
    print("OK: step 1 is scripts/ship_guard.sh: changes reach main through the one sync PR, no ship PR")


if __name__ == "__main__":
    main()
