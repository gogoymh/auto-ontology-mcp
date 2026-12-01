"""Summarize the latest completed ci.yml runs (pull_request, schedule, main push and manual run) using an authenticated gh.

--check-daily lists the daily runs (schedule, manual runs on main) and fails when any of them failed or
when more than MAX_GAP_HOURS passed between two of them or since the last; --fill then starts ci.yml on
main once to cover that gap. --since keeps only daily runs from that time on, so a gap before it (such as
the days before the twice-a-day cron reached main) no longer fails the check, while a late first run
after it still does.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ci_semantic_timing import gh

STEP = "Compare benchmark with baseline"
# gh run list filters for every kind of run that counts as a latency sample.
EVENTS = {
    "pull_request": (),
    "schedule": (),
    "push": ("--branch", "main"),
    "workflow_dispatch": ("--branch", "main"),
}
# Runs that keep the daily sample going without a PR or a merge.
DAILY = ("schedule", "workflow_dispatch")
# Two cron slots 12h apart: one may be dropped, two in a row (24h) plus GitHub's usual delay may not.
MAX_GAP_HOURS = 30
LATENCY_ROW = re.compile(
    r"^- (\w+)\s+[\d.]+ -> [\d.]+ \([+-][\d.]+ms, ([\d.]+|inf)x\)( \[SLOWDOWN\])?$"
)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\S+\s*")


def parse_run(run: dict, log: str, failed_steps: list[tuple[str, str]]) -> dict:
    ratios = {}
    slowdowns = []
    quality = []
    errors = {key: [] for key in failed_steps}
    gated = False
    cpu = None
    unnamed = {}
    for line in log.splitlines():
        fields = line.split("\t", 2)
        if len(fields) != 3:
            continue
        job, step, raw = fields
        msg = TIMESTAMP.sub("", ANSI.sub("", raw)).strip()
        # gh sometimes loses step names; recover them from the "Run ..." group headers.
        if step == "UNKNOWN STEP":
            if msg.startswith("##[group]Run "):
                title = msg.removeprefix("##[group]")
                unnamed[job] = STEP if "benchmarks/run_benchmark.py" in title else title
            step = unnamed.get(job, step)
        if (job, step) in errors:
            if msg.startswith(("FAILED ", "ERROR ", "##[error]")):
                errors[job, step].append(msg.removeprefix("##[error]"))
        if step != STEP:
            continue
        if "benchmarks/run_benchmark.py" in msg and "--fail-on-latency" in msg.split():
            gated = True
        if msg.startswith("Runner CPU:"):
            cpu = msg.split(":", 1)[1].strip()
        if msg.startswith("- ") and msg.endswith("[REGRESSED]"):
            quality.append(msg.split()[1])
        match = LATENCY_ROW.fullmatch(msg)
        if match:
            category, ratio, slowdown = match.groups()
            # Keep unbounded ratios representable in strict JSON.
            ratios[category] = "inf" if ratio == "inf" else float(ratio)
            if slowdown:
                slowdowns.append(category)

    reasons = []
    for (job, step), messages in errors.items():
        if step == STEP and quality:
            reasons.append(
                f"{job} / {step}: quality regression in {', '.join(quality)}"
            )
        elif step == STEP and gated and slowdowns:
            continue
        else:
            detail = next(
                (
                    m
                    for m in messages
                    if not m.startswith("Process completed with exit code")
                ),
                None,
            )
            reasons.append(
                f"{job} / {step}: {detail or next(iter(messages), 'step failed')}"
            )
    if run["conclusion"] != "success" and not failed_steps:
        reasons.append(
            f"workflow conclusion: {run['conclusion']} (no failed step reported)"
        )
    return {
        "id": run["databaseId"],
        "url": run["url"],
        "event": run["event"],
        "conclusion": run["conclusion"],
        "gated": gated,
        "cpu": cpu,
        "ratios": ratios,
        "slowdowns": slowdowns,
        "non_latency_reasons": reasons,
    }


def aggregate(runs: list[dict]) -> dict:
    categories = {}
    for run in runs:
        for name, ratio in run["ratios"].items():
            entry = categories.setdefault(
                name, {"count": 0, "max_ratio": None, "gated_max_ratio": None}
            )
            entry["count"] += 1
            if entry["max_ratio"] is None or float(ratio) > float(entry["max_ratio"]):
                entry.update(max_ratio=ratio, run=run["id"])
            if run["gated"] and (
                entry["gated_max_ratio"] is None
                or float(ratio) > float(entry["gated_max_ratio"])
            ):
                entry["gated_max_ratio"] = ratio
    return {
        "runs": runs,
        "summary": {
            "runs_with_benchmark": sum(bool(r["ratios"]) for r in runs),
            "gated_count": sum(r["gated"] and bool(r["ratios"]) for r in runs),
            "gated_by_event": {
                event: sum(
                    r["event"] == event and r["gated"] and bool(r["ratios"])
                    for r in runs
                )
                for event in EVENTS
            },
        },
        "categories": categories,
        "over_2x": sorted(
            name for name, entry in categories.items() if float(entry["max_ratio"]) > 2
        ),
        "non_latency_failures": [
            {"id": r["id"], "url": r["url"], "reasons": r["non_latency_reasons"]}
            for r in runs
            if r["non_latency_reasons"]
        ],
    }


def list_runs(events, limit: int) -> list[dict]:
    runs = []
    # gh takes one --event at a time: ask per event, then keep the newest across all.
    for event in events:
        runs += json.loads(
            gh(
                "run",
                "list",
                "--workflow",
                "ci.yml",
                "--event",
                event,
                *EVENTS[event],
                "--status",
                "completed",
                "--limit",
                str(limit),
                "--json",
                "databaseId,url,conclusion,attempt,createdAt,event",
            )
        )
    return sorted(runs, key=lambda r: r["createdAt"], reverse=True)[:limit]


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_since(value: str) -> datetime:
    since = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return since if since.tzinfo else since.replace(tzinfo=timezone.utc)


def check_daily(
    limit: int,
    now: datetime | None = None,
    fill: bool = False,
    since: datetime | None = None,
) -> bool:
    now = now or datetime.now(timezone.utc)
    runs = list_runs(DAILY, limit * len(DAILY) if since else limit)
    if since:
        runs = [r for r in runs if parse_time(r["createdAt"]) >= since]
        # Each event was asked for `limit` runs: fewer than that after --since means none were cut off,
        # so the time from --since to the first run is a real gap too.
        complete = len(runs) < limit
        runs = runs[:limit]
    problems = [
        f"{r['event']} run {r['databaseId']} at {r['createdAt']}: {r['conclusion']} ({r['url']})"
        for r in runs
        if r["conclusion"] != "success"
    ]
    times = [parse_time(r["createdAt"]) for r in runs]
    points = [*times, since] if since and complete else times
    for newer, older in zip([now, *points], points):
        hours = (newer - older).total_seconds() / 3600
        if hours > MAX_GAP_HOURS:
            end = "now" if newer is now else newer.isoformat()
            problems.append(f"no daily run for {hours:.1f}h: {older.isoformat()} -> {end}")
    stale = not times or (now - times[0]).total_seconds() / 3600 > MAX_GAP_HOURS
    if not times and not (since and (now - since).total_seconds() / 3600 <= MAX_GAP_HOURS):
        problems.append(f"no daily run since {since.isoformat()}" if since else "no daily run yet")
    for run in runs:
        print(f"{run['createdAt']} {run['event']} {run['conclusion']} {run['url']}")
    for problem in problems:
        print(f"PROBLEM {problem}", file=sys.stderr)
    if fill and stale:
        gh("workflow", "run", "ci.yml", "--ref", "main")
        print("Started ci.yml on main to fill the gap", file=sys.stderr)
    return not problems


def collect(limit: int) -> dict:
    runs = list_runs(EVENTS, limit)
    rows = []
    for run in runs:
        view = ("run", "view", str(run["databaseId"]), "--attempt", str(run["attempt"]))
        failed_steps = []
        if run["conclusion"] != "success":
            jobs = json.loads(gh(*view, "--json", "jobs"))["jobs"]
            failed_steps = [
                (job["name"], step["name"])
                for job in jobs
                for step in job["steps"]
                if step["conclusion"] in {"failure", "timed_out", "cancelled"}
            ]
        rows.append(parse_run(run, gh(*view, "--log"), failed_steps))
    return aggregate(rows)


def check_schedule() -> bool:
    default_path = (
        Path(os.getenv("PRECONQUER_HOME", Path.home() / ".preconquer"))
        / "scheduled.json"
    )
    path = Path(os.getenv("PQ_SCHEDULED", default_path))
    common = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True
    )
    project = os.getenv("PQ_PROJECT", str(Path(common.strip()).parent))
    for task in json.loads(path.read_text(encoding="utf-8")):
        if (task.get("state"), task.get("kind"), task.get("project")) != (
            "waiting",
            "mission",
            project,
        ):
            continue
        prompt = task.get("text", "")
        if "scripts/ci_latency_watch.py --limit 10" not in prompt:
            continue
        when = datetime.fromisoformat(task["at"]).astimezone(ZoneInfo("Asia/Seoul"))
        if when.date() == date(2026, 12, 13):
            print(f"Scheduled: {when.isoformat()} ({task['id']})")
            return True
    print("No latency review scheduled for 2026-12-13 KST", file=sys.stderr)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--format", choices=["json"], default="json")
    parser.add_argument("--check-schedule", action="store_true")
    parser.add_argument(
        "--check-daily",
        action="store_true",
        help=f"fail on a failed daily run or a gap over {MAX_GAP_HOURS}h",
    )
    parser.add_argument(
        "--fill",
        action="store_true",
        help="with --check-daily: start ci.yml on main when the last daily run is too old",
    )
    parser.add_argument(
        "--since",
        type=parse_since,
        help="with --check-daily: only look at daily runs from this ISO time on (UTC if no zone)",
    )
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    if args.fill and not args.check_daily:
        parser.error("--fill needs --check-daily")
    if args.since and not args.check_daily:
        parser.error("--since needs --check-daily")
    try:
        if args.check_schedule:
            return 0 if check_schedule() else 1
        if args.check_daily:
            return 0 if check_daily(args.limit, fill=args.fill, since=args.since) else 1
        print(json.dumps(collect(args.limit), indent=2, allow_nan=False))
    except subprocess.CalledProcessError as exc:
        print(f"{exc}: {exc.stderr or ''}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
