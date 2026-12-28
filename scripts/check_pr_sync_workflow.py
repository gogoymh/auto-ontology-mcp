#!/usr/bin/env python3
"""Verify step 3 of the Preconquer workflow "preconquer-gogoymh-ywdvic to main" runs scripts/pr_sync.sh (AOM-240).

    python3 scripts/check_pr_sync_workflow.py   # exit 0 when registered as below, 1 with the reason

- The workflow keeps its three steps; step 3 is a shell step that reads scripts/pr_sync.sh from the
  work branch selected through PRECONQUER_WORK_BRANCH or preconquer.workBranch, falling back to
  origin/main. The loaded script receives the same branch through PRECONQUER_WORK_BRANCH.
- Exercise the registered command in sh and zsh. If neither ref has the script, the step exits 0
  with a skip message. Invalid branch names must fail before loading a script.

PQ_WORKFLOWS points at another workflows folder (default: the user's auto-ontology-mcp project).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

NAME = "preconquer-gogoymh-ywdvic to main"
HOME = Path(os.environ.get("PRECONQUER_HOME") or Path.home() / ".preconquer")
WORKFLOWS = Path(os.environ.get("PQ_WORKFLOWS") or HOME / "workflows" / "auto-ontology-mcp-6805a3ce")
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def fail(msg: str) -> NoReturn:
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
        git("branch", "no-script")
        git("switch", "-qc", "merge-parent")
        git("commit", "-q", "--allow-empty", "-m", "second parent")
        git("switch", "-q", "main")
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
            if ref == f"refs/heads/{configured}":
                # An unbraced $BR:path in zsh can turn git show into a commit-header loader.
                git("merge", "-q", "--no-ff", "-m", "merge work", "merge-parent")
            git("update-ref", ref, "HEAD")
        script.write_text('echo "from working tree"\n')

        def expect(case: str, expected: str, branch: str = "", *, reject: bool = False) -> None:
            for shell, flags in (("sh", "-c"), ("zsh", "-fc")):
                context = f"step 3 in {shell} ({case})"
                try:
                    proc = subprocess.run(
                        [shell, flags, cmd], cwd=repo,
                        env={**env, "PRECONQUER_WORK_BRANCH": branch},
                        capture_output=True, text=True, timeout=30,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    fail(f"{context}: {exc}")
                status_ok = proc.returncode > 0 if reject else proc.returncode == 0
                if not status_ok or proc.stdout.strip() != expected:
                    outcome = "reject the branch without running a script" if reject else f"report {expected!r}"
                    fail(
                        f"{context} should {outcome}; got exit {proc.returncode}\n"
                        f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
                    )

        expect("configured branch", f"from configured branch for {configured}")
        expect("environment override", f"from environment override for {override}", override)
        git("update-ref", f"refs/heads/{configured}", "no-script")
        expect("script absent on work branch", f"from origin/main for {configured}")
        git("update-ref", "-d", f"refs/heads/{configured}")
        expect("work branch absent", f"from origin/main for {configured}")
        for invalid in ("main", "HEAD", "-bad", "feature/bad", "feature..bad"):
            expect(f"invalid branch {invalid!r}", "", invalid, reject=True)
        git("update-ref", f"refs/heads/{configured}", "no-script")
        git("update-ref", main, "no-script")
        expect(
            "script absent on both refs",
            f"[pr-sync] scripts/pr_sync.sh is on neither {configured} nor origin/main yet; skipped",
        )
    print("OK: step 3 checks passed in sh and zsh")


if __name__ == "__main__":
    main()
