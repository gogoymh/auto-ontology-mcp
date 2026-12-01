"""CI lints every pull request with ruff, and the repo's ruff config catches F541."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
CI_PATH = REPO / ".github" / "workflows" / "ci.yml"


def _ci() -> dict:
    return yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))


def test_ci_lint_job_runs_ruff_on_pull_requests():
    ci = _ci()
    triggers = ci.get("on", ci.get(True))  # YAML 1.1 reads the bare key `on` as True
    assert "pull_request" in triggers
    job = ci["jobs"]["lint"]
    assert "needs" not in job, "lint must report on its own, not wait for the test job"
    runs = [" ".join(str(s.get("run", "")).split()) for s in job["steps"]]
    assert any(r.startswith("uv run ruff check") for r in runs), runs


def test_repo_ruff_config_flags_f541(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text('print(f"no placeholders")\n', encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--config", str(REPO / "pyproject.toml"), "--no-cache", str(bad)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "F541" in proc.stdout, proc.stdout
