"""Tests for scripts/check_scout_run.py (AOM-66)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_scout_run", ROOT / "scripts" / "check_scout_run.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

COPY_LINE = (
    '[ -f scripts/upstream_scout.py ] || { : "${PRECONQUER_WORK_BRANCH:=$(git for-each-ref '
    "--format='%(refname:short)' 'refs/heads/preconquer*' 'refs/remotes/origin/preconquer*' | head -1)}\"; "
    'git show "${PRECONQUER_WORK_BRANCH:-origin/preconquer}:scripts/upstream_scout.py" '
    '> "${TMPDIR:-/tmp}/upstream_scout.py"; [ -f scripts/upstream_state.json ] || { mkdir -p scripts; '
    'git show "${PRECONQUER_WORK_BRANCH:-origin/preconquer}:scripts/upstream_state.json" '
    "> scripts/upstream_state.json; }; }"
)


def _write_workflow(wf_dir: Path, check_expr: str) -> None:
    wf_dir.mkdir(parents=True, exist_ok=True)
    prompt = (
        f"0) 사본: {COPY_LINE} "
        "1) python3 scripts/upstream_scout.py "
        f"4) 완료 기준의 check는 {check_expr} 으로 둡니다."
    )
    payload = {
        "id": 2,
        "name": "Upstream scout",
        "folder": "원본 레포 감시",
        "suggests": False,
        "routine": {"kind": "weekly", "weekdays": [2], "hour": 9, "minute": 0},
        "steps": [{"kind": "bot", "bot": "scout", "prompt": prompt}],
    }
    (wf_dir / "2.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_reviewed_check_rejects_bare_sha_grep_and_accepts_reviewed_field(tmp_path):
    bad_dir = tmp_path / "bad_wf"
    _write_workflow(bad_dir, "grep -q <기억한 SHA> scripts/upstream_state.json")
    assert runner.reviewed_check(bad_dir) == 1

    good_dir = tmp_path / "good_wf"
    _write_workflow(good_dir, 'grep -q \'"reviewed": "<기억한 SHA>\' scripts/upstream_state.json')
    assert runner.reviewed_check(good_dir) == 0


def test_scheduled_requires_waiting_monday_post_run_mission(tmp_path):
    sched = tmp_path / "scheduled.json"
    proj = str(tmp_path / "project")

    sched.write_text("[]", encoding="utf-8")
    assert runner.scheduled(sched, proj) == 1

    # Too early (before 2026-11-30 09:00 KST = 00:00 UTC) must fail.
    sched.write_text(
        json.dumps([
            {
                "id": "early1",
                "at": "2026-11-29T23:30:00Z",
                "kind": "mission",
                "project": proj,
                "state": "waiting",
                "text": "'Upstream scout' 실행 결과와 upstream_state.json 확인",
            }
        ]),
        encoding="utf-8",
    )
    assert runner.scheduled(sched, proj) == 1

    # 2026-11-30 09:30 KST (= 2026-11-30T00:30:00Z) waiting mission passes.
    sched.write_text(
        json.dumps([
            {
                "id": "ok0930",
                "at": "2026-11-30T00:30:00Z",
                "kind": "mission",
                "project": proj,
                "state": "waiting",
                "text": "'Upstream scout' 첫 월요일 실행 기록과 scripts/upstream_state.json 확인",
            }
        ]),
        encoding="utf-8",
    )
    assert runner.scheduled(sched, proj) == 0


def test_status_distinguishes_no_run_failed_stale_and_updated(tmp_path):
    wf_dir = tmp_path / "wf"
    runs_dir = wf_dir / "runs" / "2"
    state_file = tmp_path / "upstream_state.json"
    base = "c4495670947eb7b4616f0dd9900e5ced2a48ca1e"
    moved = "086b25ec1dbaa8f5911fb746f691d113654b650c"
    state_file.write_text(json.dumps({"reviewed": base, "reviewed_at": "2026-11-06"}), encoding="utf-8")

    # 1) Before Monday 09:00: no run file yet -> exit 2.
    assert runner.status(wf_dir, state_file, baseline=base) == 2

    # 2) Failed step -> exit 1.
    runs_dir.mkdir(parents=True)
    (runs_dir / "1.json").write_text(
        json.dumps({
            "id": 1,
            "workflow": 2,
            "started": 817689600.0,
            "ended": 817689605.0,
            "stopped": False,
            "steps": [{"state": "failed", "output": "scout bot limit reached"}],
        }),
        encoding="utf-8",
    )
    assert runner.status(wf_dir, state_file, baseline=base) == 1

    # 3) Step succeeded, but reviewed SHA has not moved -> exit 1 unless --allow-unchanged.
    (runs_dir / "2.json").write_text(
        json.dumps({
            "id": 2,
            "workflow": 2,
            "started": 817689600.0,
            "ended": 817689610.0,
            "stopped": False,
            "steps": [{"state": "succeeded", "output": "queued @scout mission"}],
        }),
        encoding="utf-8",
    )
    assert runner.status(wf_dir, state_file, baseline=base) == 1
    assert runner.status(wf_dir, state_file, baseline=base, allow_unchanged=True) == 0

    # 4) Step succeeded and @scout merged the reviewed SHA update -> exit 0.
    state_file.write_text(json.dumps({"reviewed": moved, "reviewed_at": "2026-11-30"}), encoding="utf-8")
    assert runner.status(wf_dir, state_file, baseline=base) == 0


def test_scheduled_defaults_to_the_main_checkout(tmp_path, monkeypatch):
    monkeypatch.delenv("PQ_PROJECT", raising=False)
    sched = tmp_path / "scheduled.json"
    sched.write_text(
        json.dumps([
            {
                "id": "ok0930",
                "at": "2026-11-30T00:30:00Z",
                "kind": "mission",
                "project": runner.default_project(),
                "state": "waiting",
                "text": "'Upstream scout' 실행 기록과 scripts/upstream_state.json 확인",
            }
        ]),
        encoding="utf-8",
    )
    assert Path(runner.default_project(), ".git").is_dir()
    assert runner.scheduled(sched) == 0
