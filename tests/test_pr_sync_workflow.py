"""Run the wf:1 step 3 checker against temporary workflow registrations."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[1] / "scripts" / "check_pr_sync_workflow.py"

LOADER = """\
BR=${PRECONQUER_WORK_BRANCH:-}
if [ -z "$BR" ]; then
  BR=$(git config --get-all preconquer.workBranch) || exit 1
fi
case "$BR" in
  ''|main|HEAD|-*|*/*) echo "invalid Preconquer work branch: $BR" >&2; exit 1 ;;
esac
git check-ref-format "refs/heads/$BR" || exit 1
export PRECONQUER_WORK_BRANCH="$BR"
f=$(mktemp) || exit 1
trap 'rm -f "$f"' EXIT
if git cat-file blob "refs/heads/${BR}:scripts/pr_sync.sh" > "$f" 2>/dev/null ||
   git cat-file blob refs/remotes/origin/main:scripts/pr_sync.sh > "$f" 2>/dev/null; then
  bash "$f"
else
  echo "[pr-sync] scripts/pr_sync.sh is on neither $BR nor origin/main yet; skipped"
fi
"""


def _check(workflows: Path, command: str) -> subprocess.CompletedProcess[str]:
    workflow = {
        "id": 1,
        "name": "preconquer-gogoymh-ywdvic to main",
        "steps": [
            {"kind": "shell", "command": ":"},
            {"kind": "agent"},
            {"kind": "shell", "command": command},
        ],
    }
    (workflows / "1.json").write_text(json.dumps(workflow))
    return subprocess.run(
        [sys.executable, str(CHECKER)],
        env={**os.environ, "PQ_WORKFLOWS": str(workflows)},
        capture_output=True, text=True, timeout=60,
    )


def test_rejects_zsh_commit_header(tmp_path: Path) -> None:
    command = LOADER.replace("git cat-file blob", "git show").replace(
        "${BR}:scripts/pr_sync.sh", "$BR:scripts/pr_sync.sh"
    )
    result = _check(tmp_path, command)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "zsh" in result.stdout
    assert "configured branch" in result.stdout
    assert "commit: command not found" in result.stdout


def test_accepts_blob_loader(tmp_path: Path) -> None:
    result = _check(tmp_path, LOADER)

    assert result.returncode == 0, result.stdout + result.stderr
