#!/usr/bin/env python3
"""Verify step 3 of the Preconquer workflow "preconquer-gogoymh-ywdvic to main" runs scripts/pr_sync.sh (AOM-240).

    python3 scripts/check_pr_sync_workflow.py   # exit 0 when registered as below, 1 with the reason

- The workflow keeps its three steps; step 3 is a shell step that reads scripts/pr_sync.sh from the
  local preconquer-gogoymh-ywdvic branch (falling back to origin/main) and runs it with bash, instead of an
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

NAME = "preconquer-gogoymh-ywdvic to main"
LOCAL = "refs/heads/preconquer-gogoymh-ywdvic"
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
    if found[0].get("id") != 1:
        fail(f"expected wf:1, found {found[0].get('id')!r}")
    steps = found[0].get("steps") or []
    if len(steps) != 3:
        fail(f"expected 3 steps, found {len(steps)}")
    step = steps[2]
    cmd = step.get("command") or ""
    if step.get("kind") != "shell":
        fail("step 3 is not a shell step")
    for need in (f"{LOCAL}:scripts/pr_sync.sh", "refs/remotes/origin/main:scripts/pr_sync.sh", "bash"):
        if need not in cmd:
            fail(f"step 3 does not contain {need!r}")
    if "gh pr create" in cmd or "git diff" in cmd:
        fail("step 3 still carries an inline copy of the sync script")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, **GIT_ENV}
        repo = Path(tmp)
        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=repo, check=True, env=env)

        # The checked-out copy must never win over either ref.
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "initial")
        script = repo / "scripts" / "pr_sync.sh"
        script.parent.mkdir()
        script.write_text("echo from origin/main\n")
        git("add", str(script))
        git("commit", "-qm", "fallback")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        script.write_text("echo from local integration branch\n")
        git("commit", "-qam", "integration")
        git("update-ref", LOCAL, "HEAD")
        script.write_text("exit 99\n")

        for ref, expected in (
            (LOCAL, "from local integration branch"),
            ("refs/remotes/origin/main", "from origin/main"),
            (None, "scripts/pr_sync.sh"),
        ):
            proc = subprocess.run(
                ["sh", "-c", cmd], cwd=repo, env=env, capture_output=True, text=True, timeout=30
            )
            if proc.returncode != 0 or expected not in proc.stdout:
                fail(f"step 3 should report {expected!r}; got {proc.returncode}: {proc.stdout}{proc.stderr}")
            if ref:
                git("update-ref", "-d", ref)
    print(f"OK: step 3 runs scripts/pr_sync.sh from {LOCAL} or origin/main")


if __name__ == "__main__":
    main()
