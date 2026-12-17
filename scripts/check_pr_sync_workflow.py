#!/usr/bin/env python3
"""Verify step 3 of the Preconquer workflow "preconquer-gogoymh to main" runs scripts/pr_sync.sh (AOM-240).

    python3 scripts/check_pr_sync_workflow.py   # exit 0 when registered as below, 1 with the reason

- The workflow keeps its three steps; step 3 is a shell step that reads scripts/pr_sync.sh from the
  local preconquer-gogoymh branch (falling back to origin/main) and runs it with bash, instead of an
  inline copy that no test covers.
- Run against a throwaway repository where neither ref has the script yet, the step exits 0 and says
  so, rather than failing the whole run.

PQ_WORKFLOWS points at another workflows folder (default: the user's auto-ontology-mcp project).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = "preconquer-gogoymh to main"
HOME = Path(os.environ.get("PRECONQUER_HOME") or Path.home() / ".preconquer")
WORKFLOWS = Path(os.environ.get("PQ_WORKFLOWS") or HOME / "workflows" / "auto-ontology-mcp-6805a3ce")
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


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
    steps = found[0].get("steps") or []
    if len(steps) != 3:
        fail(f"expected 3 steps, found {len(steps)}")
    step = steps[2]
    cmd = step.get("command") or ""
    if step.get("kind") != "shell":
        fail("step 3 is not a shell step")
    for need in ("preconquer-gogoymh:scripts/pr_sync.sh", "origin/main:scripts/pr_sync.sh", "bash"):
        if need not in cmd:
            fail(f"step 3 does not contain {need!r}")
    if "gh pr create" in cmd or "git diff" in cmd:
        fail("step 3 still carries an inline copy of the sync script")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, **GIT_ENV}
        subprocess.run(["git", "init", "-q", "-b", "main", tmp], check=True, env=env)
        subprocess.run(["git", "-C", tmp, "commit", "-q", "--allow-empty", "-m", "a"], check=True, env=env)
        proc = subprocess.run(["sh", "-c", cmd], cwd=tmp, env=env, capture_output=True, text=True,
                              timeout=30)
        if proc.returncode != 0 or "pr_sync.sh" not in proc.stdout:
            fail(f"step 3 without the script should exit 0 and say so; got {proc.returncode}: "
                 f"{proc.stdout}{proc.stderr}")
    print("OK: step 3 runs scripts/pr_sync.sh from preconquer-gogoymh or origin/main")


if __name__ == "__main__":
    main()
