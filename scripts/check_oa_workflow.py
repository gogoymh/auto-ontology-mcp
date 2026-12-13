#!/usr/bin/env python3
"""Verify the Preconquer registration that follows gogoymh/ontology-anything every day (AOM-176).

    python3 scripts/check_oa_workflow.py    # exit 0 when it is registered as below, 1 with the reason

- Workflow "ontology-anything 추적": step 1 hands the review to @scout (or @ontology-anything) and
  waits for its mission to merge; step 2 runs scripts/ontology_anything_pr.sh from that merge to open
  the pull request.
- Workflow trigger (or legacy @ontology-anything bot watch) runs scripts/ontology_anything_probe.sh
  (read from preconquer-gogoymh) once a day and starts that workflow only when the probe finds a
  change to follow.
Both commands are also run against throwaway repositories to show they execute the branch's script,
pass its status on, and stay quiet before the scripts reach that branch.

Environment overrides: PQ_WORKFLOWS (workflows folder), PQ_BOT (bot file).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = "ontology-anything 추적"
BOT = "ontology-anything"
BOTS = ("scout", "ontology-anything")
HOME = Path(os.environ.get("PRECONQUER_HOME") or Path.home() / ".preconquer")
PROJECT = "auto-ontology-mcp-6805a3ce"
WORKFLOWS = Path(os.environ.get("PQ_WORKFLOWS") or HOME / "workflows" / PROJECT)
BOT_FILE = Path(os.environ.get("PQ_BOT") or HOME / "hub" / PROJECT / "bots" / f"{BOT}.json")
DAY = 86400
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def find_workflow() -> dict:
    for path in sorted(WORKFLOWS.glob("*.json")):
        try:
            wf = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(wf, dict) and wf.get("name") == NAME:
            return wf
    raise AssertionError(f"no workflow named {NAME!r} in {WORKFLOWS}")


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, check=True, capture_output=True)


def shells() -> list[str]:
    return [shell for shell in ("sh", "zsh") if shutil.which(shell)]


def run(cmd: str, cwd: Path, shell: str = "sh", **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([shell, "-c", cmd], cwd=cwd, env={**os.environ, **GIT_ENV, **env},
                          capture_output=True, text=True, timeout=60)


def stub_repo(root: Path, script: str | None) -> tuple[Path, str]:
    """A repository on main whose preconquer-gogoymh branch holds `script` (a stub exiting 3)."""
    repo = root / ("with" if script else "without")
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("x\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "branch", "preconquer-gogoymh")
    if script:
        git(repo, "checkout", "-q", "preconquer-gogoymh")
        (repo / "scripts").mkdir()
        (repo / "scripts" / script).write_text('echo "stub ran in $(basename "$PWD")"\nexit 3\n')
        git(repo, "add", "scripts")
        git(repo, "commit", "-q", "-m", "stub")
        git(repo, "checkout", "-q", "main")
    head = subprocess.run(["git", "rev-parse", "preconquer-gogoymh"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    return repo, head


def check() -> list[str]:
    wf = find_workflow()
    steps = wf.get("steps", [])
    assert len(steps) == 2, f"workflow {wf['id']} has {len(steps)} steps, expected 2"
    review, pr = steps
    step_bot = review.get("bot")
    assert review.get("kind") == "bot" and step_bot in BOTS, f"step 1 is {review.get('kind')} " \
        f"{step_bot!r}, expected bot in {BOTS!r}"
    assert review.get("wait") is True, "step 1 must wait for the mission to merge before the PR step"
    for needle in ("scripts/ontology_anything_state.json", "--mark-reviewed", "auto_ontology_mcp"):
        assert needle in review.get("prompt", ""), f"step 1 prompt lacks {needle!r}"
    assert pr.get("kind") == "shell", "step 2 must be a shell step"
    for needle in ("scripts/ontology_anything_pr.sh", "PRECONQUER_BOT_COMMIT"):
        assert needle in pr.get("command", ""), f"step 2 command lacks {needle!r}"

    trigger = wf.get("trigger")
    if isinstance(trigger, dict) and trigger:
        watch = trigger
        source_desc = f"workflow {wf['id']} trigger"
    else:
        assert BOT_FILE.exists(), f"no bot file {BOT_FILE}"
        bot = json.loads(BOT_FILE.read_text(encoding="utf-8"))
        watch = bot.get("watch", {})
        assert watch.get("action") == "workflow" and watch.get("workflow") == wf["id"], \
            f"bot runs {watch.get('action')} {watch.get('workflow')}, expected workflow {wf['id']}"
        source_desc = f"bot @{BOT}"
    assert "probe" in watch.get("sources", []), f"{source_desc} does not watch its probe"
    probe_every = int(watch.get("probe_every", 300))
    assert 0 < probe_every <= DAY, f"{source_desc} must look at least once a day"
    probe = watch.get("probe", "")
    assert "scripts/ontology_anything_probe.sh" in probe, f"{source_desc} probe does not run ontology_anything_probe.sh"
    assert wf.get("routine", {}).get("kind") in (None, "none"), \
        "the workflow keeps its own routine too, so a quiet day would still start a mission"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bare, _ = stub_repo(root, None)
        full, _ = stub_repo(root, "ontology_anything_probe.sh")
        pr_repo = root / "pr"
        pr_repo.mkdir()
        _, head = stub_repo(pr_repo, "ontology_anything_pr.sh")
        for shell in shells():
            r = run(probe, bare, shell=shell)
            assert r.returncode == 0, f"probe ({shell}) before the scripts land exits {r.returncode}: {r.stderr}"
            r = run(probe, full, shell=shell)
            assert r.returncode == 3 and "stub ran in with" in r.stdout, (
                f"probe ({shell}) does not run the branch's script and pass its status: "
                f"{r.returncode} {r.stdout}{r.stderr}"
            )
            r = run(pr["command"], pr_repo / "with", shell=shell, PRECONQUER_BOT_COMMIT=head)
            assert r.returncode == 3 and "stub ran in with" in r.stdout, (
                f"step 2 ({shell}) does not run the merged mission's script: "
                f"{r.returncode} {r.stdout}{r.stderr}"
            )
    return [f"workflow {wf['id']} {NAME!r}: bot @{step_bot} reviews, waits for its merge, then opens the PR",
            f"{source_desc} probes every {probe_every // 3600} h and runs workflow {wf['id']} on news"]


def main() -> int:
    try:
        lines = check()
    except AssertionError as exc:
        print(f"check_oa_workflow: {exc}")
        return 1
    for line in lines:
        print(f"check_oa_workflow: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
