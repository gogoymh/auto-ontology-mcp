#!/usr/bin/env python3
"""Verify 'Upstream scout' prompt safety, scheduled post-run check, and run outcome (AOM-66).

Usage: check_scout_run.py {reviewed-check|scheduled|status} [--allow-unchanged]
  reviewed-check  the step's completion check matches '"reviewed": "<SHA>' so an identical SHA
                  already recorded under 'ported.*.synced' cannot pass without --mark-reviewed
  scheduled       a waiting one-off mission is scheduled on/after 2026-11-30 09:00 KST to inspect
                  the first Monday routine run
  status          inspect runs/2 and scripts/upstream_state.json (exit 0 when succeeded and
                  reviewed advanced, 2 when no run has happened yet, 1 on failure or stale state)

Environment overrides for hermetic tests:
  PQ_WORKFLOWS          workflows folder (default: ~/.preconquer/workflows/auto-ontology-mcp-6805a3ce)
  PQ_SCHEDULED          scheduled tasks file (default: ~/.preconquer/scheduled.json)
  PQ_PROJECT            project path expected in scheduled.json (default: the main checkout)
  PQ_STATE              path to upstream_state.json (default: <repo>/scripts/upstream_state.json)
  PQ_BASELINE_REVIEWED  reviewed SHA before the first Monday run
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("check_scout_run")

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKFLOWS = os.path.expanduser("~/.preconquer/workflows/auto-ontology-mcp-6805a3ce")
DEFAULT_SCHEDULED = os.path.expanduser("~/.preconquer/scheduled.json")
BASELINE_REVIEWED = "c4495670947eb7b4616f0dd9900e5ced2a48ca1e"
APPLE_EPOCH_OFFSET = 978307200
KST = timezone(timedelta(hours=9))
REVIEWED_CHECK_SNIPPET = 'grep -q \'"reviewed": "<기억한 SHA>\' scripts/upstream_state.json'
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def fail(msg: str, code: int = 1) -> int:
    print(msg)
    return code


def default_project() -> str:
    """The main checkout's folder, which every worktree shares."""
    common = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=ROOT,
        text=True,
    )
    return str(Path(common.strip()).parent)


def workflows_dir() -> Path:
    return Path(os.environ.get("PQ_WORKFLOWS", DEFAULT_WORKFLOWS))


def load_scout_prompt(wf_dir: Path | None = None) -> str:
    path = (wf_dir or workflows_dir()) / "2.json"
    if not path.exists():
        raise RuntimeError(f"missing workflow file: {path}")
    wf = json.loads(path.read_text(encoding="utf-8"))
    if wf.get("name") != "Upstream scout":
        raise RuntimeError(f"workflow 2 is {wf.get('name')!r}, expected 'Upstream scout'")
    return wf["steps"][0]["prompt"]


def extract_copy_line(text: str) -> str:
    m = re.search(r"(\[ -f scripts/upstream_scout\.py \] \|\| \{.*?; \}; \})", text)
    if not m:
        raise RuntimeError("prompt lacks the [ -f scripts/upstream_scout.py ] || { ... } copy line")
    return m.group(1)


def extract_check_template(text: str) -> str:
    m = re.search(r"완료 기준의 check는 (grep -q .+ scripts/upstream_state\.json) 으로 둡니다\.", text)
    if not m:
        raise RuntimeError("prompt lacks the step-4 completion check template")
    return m.group(1)


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **GIT_ENV},
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout.strip()


def reviewed_check(wf_dir: Path | None = None) -> int:
    try:
        text = load_scout_prompt(wf_dir)
        copy_cmd = extract_copy_line(text)
        check_tpl = extract_check_template(text)
    except RuntimeError as exc:
        return fail(str(exc))

    if REVIEWED_CHECK_SNIPPET not in text or check_tpl != REVIEWED_CHECK_SNIPPET:
        return fail(
            f"step 4 check is {check_tpl!r}, expected {REVIEWED_CHECK_SNIPPET!r} "
            "(bare SHA grep false-passes when ported.*.synced already holds upstream HEAD)"
        )

    with tempfile.TemporaryDirectory(prefix="pq-scout-reviewed.") as d:
        tmp = Path(d)
        up = tmp / "upstream"
        up.mkdir()
        _git(up, "init", "-q", "-b", "main")
        (up / "README.md").write_text("one\n", encoding="utf-8")
        _git(up, "add", "-A")
        _git(up, "commit", "-q", "-m", "initial")
        base = _git(up, "rev-parse", "HEAD")

        visit = up / "auto_ontology" / "semantic" / "visit_enter.py"
        visit.parent.mkdir(parents=True)
        visit.write_text("guard_pii = True\n", encoding="utf-8")
        _git(up, "add", "-A")
        _git(up, "commit", "-q", "-m", "Protect PII values during visit_enter")
        head = _git(up, "rev-parse", "HEAD")

        origin = tmp / "origin"
        origin.mkdir()
        _git(origin, "init", "-q", "-b", "main")
        (origin / "README.md").write_text("project\n", encoding="utf-8")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-q", "-m", "main")
        _git(origin, "checkout", "-q", "-b", "preconquer-someone")
        (origin / "scripts").mkdir()
        (origin / "scripts" / "upstream_scout.py").write_text(
            (ROOT / "scripts" / "upstream_scout.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        # Mirrors the live repo state after AOM-53: synced already carries upstream HEAD while reviewed lags.
        state_payload = {
            "remote": str(up),
            "reviewed": base,
            "reviewed_at": "2026-11-06",
            "ported": {
                "auto_ontology/semantic/visit_enter.py": {
                    "local": ["profiling.py"],
                    "synced": head,
                }
            },
        }
        (origin / "scripts" / "upstream_state.json").write_text(
            json.dumps(state_payload, indent=2) + "\n", encoding="utf-8"
        )
        _git(origin, "add", "-A")
        _git(origin, "commit", "-q", "-m", "scout state with synced ahead of reviewed")
        _git(origin, "checkout", "-q", "main")

        work = tmp / "work"
        _git(tmp, "clone", "-q", "-b", "main", str(origin), str(work))

        env = {k: v for k, v in os.environ.items() if k != "PRECONQUER_WORK_BRANCH"}
        tdir = tmp / "t"
        tdir.mkdir()
        env.update(GIT_ENV, TMPDIR=str(tdir), UPSTREAM_SCOUT_CACHE=str(tmp / "cache"))

        copied = subprocess.run(["sh", "-c", copy_cmd], cwd=work, env=env, capture_output=True, text=True)
        if copied.returncode != 0:
            return fail(f"copy line failed: {copied.stderr.strip()}")

        copy_script = tdir / "upstream_scout.py"
        if not copy_script.exists():
            return fail("copy line did not create temporary upstream_scout.py")

        digest = subprocess.run(
            [sys.executable, str(copy_script)], cwd=work, env=env, capture_output=True, text=True
        )
        short = head[:12]
        if digest.returncode != 0 or f"upstream head {short}" not in digest.stdout:
            return fail(f"digest missing upstream head {short}: {digest.stdout}{digest.stderr}")

        bare_cmd = f"grep -q {short} scripts/upstream_state.json"
        bare_before = subprocess.run(["sh", "-c", bare_cmd], cwd=work, capture_output=True, text=True)
        if bare_before.returncode != 0:
            return fail("test setup error: synced field should contain upstream HEAD before --mark-reviewed")

        check_cmd = check_tpl.replace("<기억한 SHA>", short)
        before = subprocess.run(["sh", "-c", check_cmd], cwd=work, capture_output=True, text=True)
        if before.returncode == 0:
            return fail(f"check {check_cmd!r} passed BEFORE --mark-reviewed when synced already had {short}")

        marked = subprocess.run(
            [sys.executable, str(copy_script), "--mark-reviewed", short],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
        )
        if marked.returncode != 0:
            return fail(f"--mark-reviewed failed: {marked.stderr.strip()}")

        after = subprocess.run(["sh", "-c", check_cmd], cwd=work, capture_output=True, text=True)
        saved = json.loads((work / "scripts" / "upstream_state.json").read_text(encoding="utf-8"))
        if after.returncode != 0 or saved.get("reviewed") != head:
            return fail(f"check {check_cmd!r} failed after --mark-reviewed (reviewed={saved.get('reviewed')!r})")

    print("reviewed-check ok: synced SHA no longer false-passes before --mark-reviewed")
    return 0


def scheduled(sched_path: Path | None = None, project: str | None = None) -> int:
    path = sched_path or Path(os.environ.get("PQ_SCHEDULED", DEFAULT_SCHEDULED))
    expected_project = project or os.environ.get("PQ_PROJECT") or default_project()
    if not path.exists():
        return fail(f"missing scheduled tasks file: {path}")

    items = json.loads(path.read_text(encoding="utf-8"))
    # Monday 2026-11-30 09:00 KST is 2026-11-30T00:00:00Z; the follow-up must run after 09:00 KST on that day.
    min_at = "2026-11-30T00:05:00Z"
    max_at = "2026-12-01T00:00:00Z"
    matches = [
        item
        for item in items
        if item.get("state") == "waiting"
        and item.get("kind") == "mission"
        and item.get("project") == expected_project
        and min_at <= str(item.get("at", "")) < max_at
        and "Upstream scout" in str(item.get("text", ""))
        and "upstream_state.json" in str(item.get("text", ""))
    ]
    if not matches:
        return fail(
            f"no waiting mission scheduled in [{min_at}, {max_at}) for {expected_project} "
            "checking 'Upstream scout' and upstream_state.json"
        )
    chosen = matches[0]
    print(f"scheduled ok: [{chosen.get('id')}] at {chosen.get('at')} ({chosen.get('kind')})")
    return 0


def _format_apple_ts(val: float | int | None) -> str:
    if val is None:
        return "unknown"
    dt = datetime.fromtimestamp(float(val) + APPLE_EPOCH_OFFSET, tz=KST)
    return dt.strftime("%Y-%m-%d %H:%M:%S KST")


def status(
    wf_dir: Path | None = None,
    state_path: Path | None = None,
    baseline: str | None = None,
    allow_unchanged: bool = False,
) -> int:
    runs_dir = (wf_dir or workflows_dir()) / "runs" / "2"
    state_file = state_path or Path(os.environ.get("PQ_STATE", str(ROOT / "scripts" / "upstream_state.json")))
    base_sha = baseline or os.environ.get("PQ_BASELINE_REVIEWED", BASELINE_REVIEWED)

    run_files = sorted(
        (p for p in runs_dir.glob("*.json") if p.stem.isdigit()),
        key=lambda p: int(p.stem),
    ) if runs_dir.exists() else []

    if not run_files:
        return fail(
            "no run recorded yet for workflow 2 'Upstream scout' (first Monday routine: 2026-11-30 09:00 KST)",
            code=2,
        )

    latest = json.loads(run_files[-1].read_text(encoding="utf-8"))
    run_id = latest.get("id", int(run_files[-1].stem))
    started = _format_apple_ts(latest.get("started"))
    if latest.get("stopped"):
        return fail(f"run {run_id} ({started}) was stopped")
    if latest.get("ended") is None:
        return fail(f"run {run_id} ({started}) is still running")

    steps = latest.get("steps") or []
    if not steps:
        return fail(f"run {run_id} ({started}) recorded no steps")

    for idx, step in enumerate(steps, 1):
        st = step.get("state")
        if st not in ("succeeded", "skipped"):
            out = (step.get("output") or "").strip()
            return fail(f"run {run_id} ({started}) step {idx} {st}: {out}")
    if not any(s.get("state") == "succeeded" for s in steps):
        return fail(f"run {run_id} ({started}) skipped every step without running @scout")

    if not state_file.exists():
        return fail(f"missing state file: {state_file}")
    state = json.loads(state_file.read_text(encoding="utf-8"))
    reviewed = str(state.get("reviewed", ""))
    if not re.fullmatch(r"[0-9a-f]{40}", reviewed):
        return fail(f"invalid reviewed SHA in {state_file}: {reviewed!r}")

    if reviewed == base_sha and not allow_unchanged:
        return fail(
            f"run {run_id} ({started}) step 1 succeeded, but {state_file} reviewed is still "
            f"{reviewed[:12]} (check whether @scout mission is still running, failed, or saw nothing new)"
        )

    print(
        f"status ok: run {run_id} ({started}) succeeded; reviewed={reviewed[:12]} "
        f"(reviewed_at={state.get('reviewed_at')})"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="check_scout_run: %(message)s")
    args = list(sys.argv[1:] if argv is None else argv)
    allow_unchanged = False
    if "--allow-unchanged" in args:
        allow_unchanged = True
        args.remove("--allow-unchanged")
    mode = args[0] if len(args) == 1 else ""
    if mode == "reviewed-check":
        return reviewed_check()
    if mode == "scheduled":
        return scheduled()
    if mode == "status":
        return status(allow_unchanged=allow_unchanged)
    print(__doc__.strip())
    return 1


if __name__ == "__main__":
    sys.exit(main())
