#!/usr/bin/env python3
"""Verify step 3 of the Preconquer workflow "preconquer-gogoymh-ywdvic to main" runs scripts/pr_sync.sh (AOM-240).

    python3 scripts/check_pr_sync_workflow.py   # exit 0 when registered as below, 1 with the reason

- The workflow keeps its three steps; step 3 is a shell step that reads scripts/pr_sync.sh from the
  work branch selected through PRECONQUER_WORK_BRANCH or preconquer.workBranch, falling back to
  origin/main. The loaded script receives the same branch through PRECONQUER_WORK_BRANCH.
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
    if "gh pr create" in cmd or "git diff" in cmd:
        fail("step 3 still carries an inline copy of the sync script")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, **GIT_ENV, "PRECONQUER_WORK_BRANCH": ""}
        repo = Path(tmp)

        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=repo, check=True, env=env)

        # Neither the previous project branch nor the checked-out copy may supply the script.
        configured = "preconquer-test-current"
        override = "preconquer-test-override"
        main = "refs/remotes/origin/main"
        git("init", "-q", "-b", "main")
        git("config", "preconquer.workBranch", configured)
        git("commit", "-q", "--allow-empty", "-m", "initial")
        script = repo / "scripts" / "pr_sync.sh"
        script.parent.mkdir()
        for ref, source in (
            (main, "origin/main"),
            ("refs/heads/preconquer-gogoymh", "previous branch"),
            ("refs/heads/preconquer-gogoymh-ywdvic", "hardcoded branch"),
            (f"refs/heads/{configured}", "configured branch"),
            (f"refs/heads/{override}", "environment override"),
        ):
            script.write_text(f'echo "from {source} for $PRECONQUER_WORK_BRANCH"\n')
            git("add", str(script))
            git("commit", "-qm", source)
            git("update-ref", ref, "HEAD")
        script.write_text("exit 99\n")

        def run(branch: str = "") -> subprocess.CompletedProcess:
            return subprocess.run(
                ["sh", "-c", cmd], cwd=repo, env={**env, "PRECONQUER_WORK_BRANCH": branch},
                capture_output=True, text=True, timeout=30,
            )

        def expect(expected: str, branch: str = "") -> None:
            proc = run(branch)
            if proc.returncode != 0 or proc.stdout.strip() != expected:
                fail(f"step 3 should report {expected!r}; got {proc.returncode}: {proc.stdout}{proc.stderr}")

        expect(f"from configured branch for {configured}")
        expect(f"from environment override for {override}", override)
        git("update-ref", "-d", f"refs/heads/{configured}")
        expect(f"from origin/main for {configured}")
        for invalid in ("main", "-bad", "feature..bad"):
            if run(invalid).returncode == 0:
                fail(f"step 3 accepted unsafe work branch {invalid!r}")
        git("update-ref", "-d", main)
        expect(f"[pr-sync] scripts/pr_sync.sh is on neither {configured} nor origin/main yet; skipped")
    print("OK: step 3 loads and passes the configured work branch or environment override")


if __name__ == "__main__":
    main()
