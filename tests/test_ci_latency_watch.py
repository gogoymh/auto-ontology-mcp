"""Exercise the watcher with the same step prefixes and report rows as gh run view --log."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ci_latency_watch as watch  # noqa: E402


def line(step, message):
    return f"test\t{step}\t\ufeff2026-11-29T07:44:31.298Z {message}"


def metadata(run_id, conclusion, event="pull_request"):
    return {
        "createdAt": f"2026-11-29T0{run_id}:00:00Z",
        "event": event,
        "databaseId": run_id,
        "url": f"https://example.test/{run_id}",
        "conclusion": conclusion,
        "attempt": 1,
    }


GATE = line(
    watch.STEP,
    "##[group]Run uv run python benchmarks/run_benchmark.py --fail-on-latency",
)
SLOW = line(
    watch.STEP, "  - vector_sync      1.000 -> 5.000 (+4.000ms, 5.00x) [SLOWDOWN]"
)
DOUBLE = line(watch.STEP, "  - validate_sql      3.000 -> 6.000 (+3.000ms, 2.00x)")
BELOW = line(watch.STEP, "  - vector_sync      5.000 -> 4.000 (-1.000ms, 0.80x)")


def test_ci_runs_twice_a_day_and_takes_manual_runs():
    ci = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
    # YAML 1.1 reads the bare key "on" as True.
    triggers = yaml.safe_load(ci.read_text(encoding="utf-8"))[True]
    assert "pull_request" in triggers
    assert triggers["push"] == {"branches": ["main"]}
    assert "workflow_dispatch" in triggers
    [entry] = triggers["schedule"]
    minute, hours, *days = entry["cron"].split()
    # Off the hour, 12h apart: 06:17 and 18:17 UTC.
    assert (minute, hours) == ("17", "6,18")
    assert days == ["*", "*", "*"]


def test_collect_latest_runs_across_events(monkeypatch):
    listed = {
        "pull_request": [metadata(3, "failure"), metadata(0, "success")],
        "schedule": [metadata(2, "success", "schedule")],
        "push": [metadata(1, "failure", "push")],
        "workflow_dispatch": [metadata(0, "success", "workflow_dispatch")],
    }
    pytest_step = "Run uv run pytest -q"
    logs = {
        "3": "\n".join(
            [
                GATE,
                BELOW,
                DOUBLE,
                line(watch.STEP, "Runner CPU: AMD EPYC 7763"),
                line(watch.STEP, "  - old_category  not in both snapshots, skipped"),
                line("other", "  - ignored  1.000 -> 9.000 (+8.000ms, 9.00x)"),
            ]
        ),
        "2": SLOW,  # archived pre-gate run
        "1": line(
            pytest_step,
            "FAILED test_release_tags - AssertionError: annotated tag missing",
        ),
    }

    def fake_gh(*args):
        if args[:2] == ("run", "list"):
            event = args[5]
            branch = (
                ("--branch", "main") if event in {"push", "workflow_dispatch"} else ()
            )
            assert args[2:-2] == (
                "--workflow",
                "ci.yml",
                "--event",
                event,
                *branch,
                "--status",
                "completed",
                "--limit",
                "3",
            )
            return json.dumps(listed[event])
        assert args[:2] == ("run", "view") and args[3:5] == ("--attempt", "1")
        if args[-1] == "--log":
            return logs[args[2]]
        step = pytest_step if args[2] == "1" else "Install semantic extra"
        return json.dumps(
            {
                "jobs": [
                    {"name": "test", "steps": [{"name": step, "conclusion": "failure"}]}
                ]
            }
        )

    monkeypatch.setattr(watch, "gh", fake_gh)
    report = watch.collect(3)
    # Newest first across events; run 0 falls past the limit.
    assert watch.EVENTS["workflow_dispatch"] == ("--branch", "main")
    assert [(r["id"], r["event"]) for r in report["runs"]] == [
        (3, "pull_request"),
        (2, "schedule"),
        (1, "push"),
    ]
    assert report["summary"] == {
        "gated_count": 1,
        "runs_with_benchmark": 2,
        "gated_by_event": {
            "pull_request": 1,
            "schedule": 0,
            "push": 0,
            "workflow_dispatch": 0,
        },
    }
    assert report["over_2x"] == ["vector_sync"]
    assert report["categories"]["vector_sync"] == {
        "count": 2,
        "max_ratio": 5.0,
        "run": 2,
        "gated_max_ratio": 0.8,
    }
    assert set(report["categories"]) == {"vector_sync", "validate_sql"}
    assert report["runs"][0]["cpu"] == "AMD EPYC 7763"
    failures = report["non_latency_failures"]
    assert [r["id"] for r in failures] == [3, 1]
    assert "Install semantic extra" in failures[0]["reasons"][0]
    assert "annotated tag missing" in failures[1]["reasons"][0]


def test_unnamed_steps_are_recovered_from_run_headers():
    log = "\n".join(
        line("UNKNOWN STEP", message)
        for message in [
            "##[group]Run uv run python benchmarks/run_benchmark.py --fail-on-latency",
            "  - vector_sync      1.000 -> 5.000 (+4.000ms, 5.00x) [SLOWDOWN]",
            "##[group]Run uv run pytest -q",
            "  - ignored  1.000 -> 9.000 (+8.000ms, 9.00x)",
            "FAILED test_x - boom",
        ]
    )
    row = watch.parse_run(
        metadata(5, "failure"), log, [("test", "Run uv run pytest -q")]
    )
    assert row["gated"] and row["ratios"] == {"vector_sync": 5.0}
    assert row["non_latency_reasons"] == [
        "test / Run uv run pytest -q: FAILED test_x - boom"
    ]


@pytest.mark.parametrize("quality", [True, False])
def test_latency_failure_only_lists_independent_quality_cause(quality):
    messages = [
        GATE,
        SLOW,
        line(watch.STEP, "##[error]Process completed with exit code 1."),
    ]
    if quality:
        messages.append(
            line(
                watch.STEP, "  - validate_sql    1.0000 -> 0.5000 (-0.5000) [REGRESSED]"
            )
        )
    row = watch.parse_run(
        metadata(4, "failure"), "\n".join(messages), [("test", watch.STEP)]
    )
    assert row["slowdowns"] == ["vector_sync"]
    assert bool(row["non_latency_reasons"]) == quality
    if quality:
        assert "quality regression in validate_sql" in row["non_latency_reasons"][0]


@pytest.mark.parametrize(
    ("at", "state", "valid"),
    [
        ("2026-12-12T15:00:00Z", "waiting", True),
        ("2026-12-13T15:00:00Z", "waiting", False),
        ("2026-12-13T00:00:00Z", "cancelled", False),
    ],
)
def test_schedule_checks_local_day_and_state(tmp_path, monkeypatch, at, state, valid):
    path = tmp_path / "scheduled.json"
    path.write_text(
        json.dumps(
            [
                {
                    "kind": "mission",
                    "state": state,
                    "id": "test",
                    "project": "project",
                    "at": at,
                    "text": "scripts/ci_latency_watch.py --limit 10 --format json",
                }
            ]
        )
    )
    monkeypatch.setenv("PQ_PROJECT", "project")
    monkeypatch.setenv("PQ_SCHEDULED", str(path))
    assert watch.check_schedule() is valid


NOW = datetime(2026, 12, 1, 7, 55, tzinfo=timezone.utc)


def daily_gh(listed, started):
    def fake_gh(*args):
        if args[:2] == ("workflow", "run"):
            assert args == ("workflow", "run", "ci.yml", "--ref", "main")
            started.append(args)
            return ""
        assert args[:2] == ("run", "list")
        event = args[5]
        assert event in watch.DAILY
        return json.dumps(
            [
                {
                    "createdAt": at,
                    "event": event,
                    "databaseId": i,
                    "url": f"https://example.test/{i}",
                    "conclusion": conclusion,
                    "attempt": 1,
                }
                for i, (kind, at, conclusion) in enumerate(listed)
                if kind == event
            ]
        )

    return fake_gh


@pytest.mark.parametrize(
    ("listed", "ok", "problem"),
    [
        # What AOM-78 saw: one run on 11-30 00:15 UTC, the 11-30 18:17 slot never came.
        ([("schedule", "2026-11-30T00:15:02Z", "success")], False, "31.7h"),
        (
            [
                ("schedule", "2026-11-30T18:40:00Z", "success"),
                ("schedule", "2026-11-30T06:30:00Z", "success"),
                ("workflow_dispatch", "2026-11-29T20:00:00Z", "success"),
            ],
            True,
            None,
        ),
        (
            [
                ("schedule", "2026-12-01T06:20:00Z", "success"),
                ("schedule", "2026-11-29T18:20:00Z", "success"),
            ],
            False,
            "36.0h",
        ),
        ([("schedule", "2026-12-01T06:20:00Z", "failure")], False, "failure"),
        ([], False, "no daily run yet"),
    ],
)
def test_check_daily_reports_gaps_and_failures(monkeypatch, capsys, listed, ok, problem):
    started = []
    monkeypatch.setattr(watch, "gh", daily_gh(listed, started))
    assert watch.check_daily(10, now=NOW) is ok
    err = capsys.readouterr().err
    assert (problem in err) if problem else err == ""
    assert started == []


@pytest.mark.parametrize(
    ("listed", "fills"),
    [
        ([("schedule", "2026-11-30T00:15:02Z", "success")], True),
        ([], True),
        # An old gap is reported but the last run is recent: nothing to start.
        (
            [
                ("schedule", "2026-12-01T06:20:00Z", "success"),
                ("schedule", "2026-11-29T18:20:00Z", "success"),
            ],
            False,
        ),
        ([("schedule", "2026-12-01T06:20:00Z", "success")], False),
    ],
)
def test_fill_starts_one_main_run_only_when_the_last_daily_run_is_stale(
    monkeypatch, listed, fills
):
    started = []
    monkeypatch.setattr(watch, "gh", daily_gh(listed, started))
    watch.check_daily(10, now=NOW, fill=True)
    assert len(started) == int(fills)


SINCE = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("now", "listed", "ok", "problem"),
    [
        # The 31.7h gap before the twice-a-day cron reached main is left out.
        (
            datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc),
            [
                ("schedule", "2026-12-04T06:20:00Z", "success"),
                ("schedule", "2026-12-03T18:20:00Z", "success"),
                ("schedule", "2026-12-03T06:20:00Z", "success"),
                ("schedule", "2026-12-02T18:20:00Z", "success"),
                ("schedule", "2026-12-02T06:20:00Z", "success"),
                ("workflow_dispatch", "2026-12-01T08:05:00Z", "success"),
                ("schedule", "2026-11-30T00:15:02Z", "success"),
            ],
            True,
            None,
        ),
        # The first run after --since came 34h late.
        (
            datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc),
            [
                ("schedule", "2026-12-02T18:00:00Z", "success"),
                ("schedule", "2026-11-30T00:15:02Z", "success"),
            ],
            False,
            "34.0h",
        ),
        # Nothing after --since yet, but it is too soon to call it a gap.
        (
            datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            [("schedule", "2026-11-30T00:15:02Z", "success")],
            True,
            None,
        ),
        (
            datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc),
            [("schedule", "2026-11-30T00:15:02Z", "success")],
            False,
            "no daily run since",
        ),
    ],
)
def test_since_skips_older_gaps_but_flags_a_late_first_run(
    monkeypatch, capsys, now, listed, ok, problem
):
    started = []
    monkeypatch.setattr(watch, "gh", daily_gh(listed, started))
    assert watch.check_daily(10, now=now, since=SINCE) is ok
    err = capsys.readouterr().err
    assert (problem in err) if problem else err == ""
    assert started == []


def test_since_fills_when_no_run_came_after_it(monkeypatch):
    started = []
    listed = [("schedule", "2026-11-30T00:15:02Z", "success")]
    monkeypatch.setattr(watch, "gh", daily_gh(listed, started))
    now = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
    assert watch.check_daily(10, now=now, fill=True, since=SINCE) is False
    assert len(started) == 1


def test_since_without_zone_is_utc_and_needs_check_daily(monkeypatch):
    assert watch.parse_since("2026-12-01T08:00:00") == SINCE
    assert watch.parse_since("2026-12-01T17:00:00+09:00") == SINCE
    monkeypatch.setattr(sys, "argv", ["ci_latency_watch.py", "--since", "2026-12-01"])
    with pytest.raises(SystemExit):
        watch.main()
