"""Report semantic test step time and fastembed cache step time of ci runs from Actions logs.

Usage:
  uv run python scripts/ci_semantic_timing.py --sha <commit> [--event push|pull_request]
      [--require-miss-and-hit] [--require-success] [--require-durations] [--max-call-seconds N]
      [--baseline-sha <commit>] [--phase call|setup|total] [--min-runs N] [--add-cache-steps]

Every attempt of every ci run for the commit is listed with the "Run semantic tests" step
duration and the "Cache fastembed model" / "Post Cache fastembed model" step durations, plus
separate averages for successful cache misses and hits. Needs an authenticated gh.
With --require-durations the run log's pytest "slowest durations" table (ci runs the semantic
step with --durations=0) is split into model preparation (setup phases, where the session model
fixture loads fastembed) and test execution (call phases). Runner speed swings a single run by
several seconds (9.5s to 17.1s for one commit), so the call gates use the median of the successful
runs (rerun with `gh run rerun` for more samples): --max-seconds (alias --max-call-seconds) N fails when the median summed
call phases exceed N seconds, and --baseline-sha fails unless the median is below the median of the
same runs for the baseline commit. Both imply --require-durations. --phase setup applies both gates
to the summed setup phases (model preparation and the demo fixtures) instead of the call phases, and
--phase total to setup plus call: once the demo fixtures got cheap (AOM-125) the model download they
used to hide moved into the first model test's setup, so only the sum tracks the step time.
With durations the "semantic model timing" lines conftest prints are reported per run too: the model
download wait, model files, tokenizer and ONNX session of the load, and the embedding time, each
with the test phase it ran in (AOM-127).
--min-runs N fails unless at least N successful runs (with a durations table when durations are
required) back the medians, so a probe PR cannot pass on a single lucky run.
The "Cache semantic benchmark vectors" step (AOM-129: the benchmark's document vectors are kept
between runs, so the CLI test embeds only changed texts) is reported per run with its hit or miss
and its restore and save time, read from the log's timestamps because the jobs API rounds a step to
whole seconds. --add-cache-steps adds each run's cache step time to the gated phase seconds, so a
cache passes only when the tests got faster by more than its own steps cost.
--max-hit-embedded N (AOM-130) checks the "semantic-timing kept" lines a test prints when its search
index keeps document vectors in a file of the cache folder: every successful run whose vector cache
restored its exact key must have such lines, none embedding more than N documents. Implies
--require-durations.
Exit 1 when a --require-* or --max-call-seconds condition does not hold.
"""

from __future__ import annotations

import argparse
import re
import json
import logging
import statistics
import subprocess
import sys
from datetime import datetime
from typing import Any

log = logging.getLogger("ci_semantic_timing")

SEMANTIC_STEP = "Run semantic tests"
CACHE_STEP = "Cache fastembed model"
POST_CACHE_STEP = f"Post {CACHE_STEP}"
CACHE_KEY = "fastembed-paraphrase-multilingual-MiniLM-L12-v2"
VECTOR_CACHE_STEP = "Cache semantic benchmark vectors"
POST_VECTOR_CACHE_STEP = f"Post {VECTOR_CACHE_STEP}"
VECTOR_CACHE_KEY = "semantic-vectors-"


DURATION_LINE = re.compile(r"(\d+(?:\.\d+)?)s (setup|call|teardown)\s+(\S+)")


def pytest_durations(log_text: str) -> dict[str, Any] | None:
    """Sum the last pytest "slowest durations" table of a log by phase (setup/call/teardown)."""
    lines = log_text.splitlines()
    start = max((i for i, line in enumerate(lines) if "slowest durations" in line), default=None)
    if start is None:
        return None
    sums = {"setup": 0.0, "call": 0.0, "teardown": 0.0}
    slowest_setup: tuple[float, str] = (0.0, "")
    tests: set[str] = set()
    for line in lines[start + 1 :]:
        m = DURATION_LINE.search(line)
        if not m:
            if "=====" in line or " passed" in line or " failed" in line:
                break
            continue
        sec, phase, test = float(m.group(1)), m.group(2), m.group(3)
        sums[phase] += sec
        tests.add(test)
        if phase == "setup" and sec > slowest_setup[0]:
            slowest_setup = (sec, test)
    if not tests:
        return None
    return {
        "tests": len(tests),
        "setup_seconds": round(sums["setup"], 2),
        "call_seconds": round(sums["call"], 2),
        "teardown_seconds": round(sums["teardown"], 2),
        "total_seconds": round(sums["setup"] + sums["call"], 2),
        "slowest_setup_seconds": slowest_setup[0],
        "slowest_setup_test": slowest_setup[1],
    }


TIMING_LINE = re.compile(r"semantic-timing (\S+) (\S+) (\S+) (.*)$")


def model_timing(log_text: str) -> list[dict[str, Any]]:
    """The "semantic model timing" lines tests/conftest.py prints (AOM-127): which test phase paid
    for the model download wait, model files, tokenizer, ONNX session and embedding calls."""
    out: list[dict[str, Any]] = []
    for line in log_text.splitlines():
        m = TIMING_LINE.search(line)
        if not m:
            continue
        values = dict(kv.split("=", 1) for kv in m.group(4).split() if "=" in kv)
        out.append({"kind": m.group(1), "phase": m.group(2), "test": m.group(3).rsplit("::", 1)[-1],
                    "values": {k: float(v) for k, v in values.items()}})
    return out


def gh(*args: str) -> str:
    log.debug("gh %s", " ".join(args))
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def seconds(step: dict[str, Any]) -> float | None:
    if not step.get("started_at") or not step.get("completed_at"):
        return None
    parse = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))  # noqa: E731
    return (parse(step["completed_at"]) - parse(step["started_at"])).total_seconds()


def step_seconds(steps: list[dict[str, Any]], *names: str) -> float | None:
    matched = [s for s in steps if s.get("name") in names]
    if not matched:
        return None
    vals = [d for s in matched if (d := seconds(s)) is not None]
    return sum(vals) if vals else None


LOG_LINE = re.compile(r"^([^\t]*)\t([^\t]*)\t\ufeff?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d{1,6})?\d*Z")


def log_step_seconds(log_text: str, name: str) -> float | None:
    """Seconds from a step's first log line to the first line of the job's next step (to its own
    last line when nothing follows). None when the log has no line of that step."""
    start = end = job = None
    for line in log_text.splitlines():
        m = LOG_LINE.match(line)
        if not m:
            continue
        stamp = datetime.fromisoformat(m.group(3) + (m.group(4) or ""))
        if start is None:
            if m.group(2) == name:
                start = end = stamp
                job = m.group(1)
        elif m.group(1) == job:
            end = stamp
            if m.group(2) != name:
                break
    return None if start is None or end is None else round((end - start).total_seconds(), 2)


def exact_cache_hit(log_text: str, key: str) -> bool:
    """True when actions/cache restored the primary key itself (not a restore key) for ``key``."""
    return any("Cache hit for:" in line and key in line for line in log_text.splitlines())


def step_kept_vectors(log_text: str, name: str = SEMANTIC_STEP) -> list[dict[str, Any]]:
    """The "semantic-timing kept" lines printed by step ``name``: the main pytest step's unit tests
    print such lines too, from a hash embedder, and must not count."""
    lines = [line for line in log_text.splitlines() if (m := LOG_LINE.match(line)) and m.group(2) == name]
    return [t for t in model_timing("\n".join(lines)) if t["kind"] == "kept"]


def hit_embedded_errors(rows: list[dict[str, Any]], max_embedded: int) -> list[str]:
    """Why the successful exact-hit runs fail the --max-hit-embedded gate (empty when they pass)."""
    hits = [r for r in rows if r.get("vector_cache_exact")]
    if not hits:
        return ["no successful run restored the exact vector cache key"]
    errors = []
    for r in hits:
        kept = r.get("kept_vectors") or []
        if not kept:
            errors.append(f"run {r['run']} attempt {r['attempt']}: no kept vectors line in the log")
        for t in kept:
            n = int(t["values"].get("embedded", 0))
            if n > max_embedded:
                errors.append(f"run {r['run']} attempt {r['attempt']}: {t['test']} embedded {n} documents (> {max_embedded})")
    return errors


def cache_status(log_text: str, key: str = CACHE_KEY) -> str:
    """hit when the log restored a cache whose key holds ``key`` (also through a restore key), else miss."""
    for line in log_text.splitlines():
        if key not in line:
            continue
        if "Cache hit for" in line or "Cache restored from key" in line:
            return "hit"
        if "Cache not found" in line:
            return "miss"
    return "unknown"


def attempts(sha: str, event: str | None, durations: bool = False) -> list[dict[str, Any]]:
    repo = gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()
    query = f"repos/{repo}/actions/workflows/ci.yml/runs?head_sha={sha}&per_page=50"
    runs = json.loads(gh("api", query))["workflow_runs"]
    rows: list[dict[str, Any]] = []
    for run in runs:
        if event and run["event"] != event:
            continue
        for n in range(1, run["run_attempt"] + 1):
            jobs = json.loads(gh("api", f"repos/{repo}/actions/runs/{run['id']}/attempts/{n}/jobs"))
            steps = [s for j in jobs["jobs"] for s in j["steps"]]
            step = next((s for s in steps if s["name"] == SEMANTIC_STEP), None)
            has_cache = any(s.get("name") in (CACHE_STEP, POST_CACHE_STEP) for s in steps)
            has_vectors = any(s.get("name") == VECTOR_CACHE_STEP for s in steps)
            need_log = has_cache or has_vectors or durations
            text = gh("run", "view", str(run["id"]), "--attempt", str(n), "--log") if need_log else ""
            row = {
                "run": run["id"],
                "attempt": n,
                "event": run["event"],
                "conclusion": jobs["jobs"][0]["conclusion"] if jobs["jobs"] else None,
                "semantic_step": step and step["conclusion"],
                "semantic_seconds": step and seconds(step),
                "cache": cache_status(text) if has_cache else "none",
                "cache_seconds": step_seconds(steps, CACHE_STEP, POST_CACHE_STEP),
                "cache_restore_seconds": step_seconds(steps, CACHE_STEP),
                "cache_save_seconds": step_seconds(steps, POST_CACHE_STEP),
            }
            if has_vectors:
                row["vector_cache"] = cache_status(text, VECTOR_CACHE_KEY)
                row["vector_cache_exact"] = exact_cache_hit(text, VECTOR_CACHE_KEY)
                row["kept_vectors"] = step_kept_vectors(text)
                for field, name in (("restore", VECTOR_CACHE_STEP), ("save", POST_VECTOR_CACHE_STEP)):
                    sec = log_step_seconds(text, name)
                    row[f"vector_cache_{field}_seconds"] = step_seconds(steps, name) if sec is None else sec
            if durations:
                row["durations"] = pytest_durations(text)
                row["model_timing"] = model_timing(text)
            rows.append(row)
    rows.sort(key=lambda r: (r["run"], r["attempt"]))
    return rows


def cache_step_seconds(row: dict[str, Any]) -> float:
    """Restore plus save time of every cache step of a run (the model's and the benchmark vectors')."""
    keys = ("cache_seconds", "vector_cache_restore_seconds", "vector_cache_save_seconds")
    return sum(float(row.get(k) or 0.0) for k in keys)


def median_phase_seconds(rows: list[dict[str, Any]], phase: str = "call", add_cache: bool = False) -> float | None:
    """Median summed pytest phase (call, setup or total) of the rows that have a durations table,
    with each run's cache step time on top when ``add_cache``."""
    vals = [
        r["durations"][f"{phase}_seconds"] + (cache_step_seconds(r) if add_cache else 0.0)
        for r in rows
        if r.get("durations")
    ]
    return round(statistics.median(vals), 2) if vals else None


def summarize(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate semantic and cache step durations separately for successful cache misses and hits."""
    ok = [
        r
        for r in rows
        if r.get("conclusion") == "success"
        and r.get("semantic_step") == "success"
        and r.get("semantic_seconds") is not None
    ]
    out: dict[str, dict[str, Any]] = {}
    for kind in ("miss", "hit"):
        group = [r for r in ok if r.get("cache") == kind]
        if not group:
            continue
        sem = round(statistics.fmean(float(r["semantic_seconds"]) for r in group), 2)
        cache_sec = round(statistics.fmean(float(r.get("cache_seconds") or 0.0) for r in group), 2)
        restore = round(statistics.fmean(float(r.get("cache_restore_seconds") or 0.0) for r in group), 2)
        save = round(statistics.fmean(float(r.get("cache_save_seconds") or 0.0) for r in group), 2)
        out[kind] = {
            "count": len(group),
            "semantic_seconds": sem,
            "cache_seconds": cache_sec,
            "restore_seconds": restore,
            "save_seconds": save,
            "total_seconds": round(sem + cache_sec, 2),
        }
    if "miss" in out and "hit" in out:
        sem_saved = round(out["miss"]["semantic_seconds"] - out["hit"]["semantic_seconds"], 2)
        hit_cache = out["hit"]["cache_seconds"]
        net_saved = round(out["miss"]["semantic_seconds"] - out["hit"]["total_seconds"], 2)
        out["delta"] = {
            "semantic_saved_seconds": sem_saved,
            "hit_cache_seconds": hit_cache,
            "net_saved_seconds": net_saved,
        }
    return out


def format_report(rows: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for r in rows:
        if r.get("cache_seconds") is not None:
            cache_part = (
                f"cache step {r['cache_seconds']}s "
                f"(restore {r.get('cache_restore_seconds') or 0.0}s, save {r.get('cache_save_seconds') or 0.0}s)"
            )
        else:
            cache_part = "cache step 0.0s"
        lines.append(
            f"run {r['run']} attempt {r['attempt']} ({r['event']}): {r['conclusion']}, "
            f"semantic step {r['semantic_step']} in {r['semantic_seconds']}s, "
            f"fastembed cache {r['cache']}, {cache_part}"
        )
        if "vector_cache" in r:
            lines.append(
                f"run {r['run']} attempt {r['attempt']} vector cache {r['vector_cache']}: "
                f"restore {r.get('vector_cache_restore_seconds') or 0.0}s, save {r.get('vector_cache_save_seconds') or 0.0}s"
                + (" (exact key)" if r.get("vector_cache_exact") else "")
            )
        if "durations" in r:
            d = r["durations"]
            if d is None:
                lines.append(f"run {r['run']} attempt {r['attempt']}: no pytest slowest durations table in the log")
            else:
                lines.append(
                    f"run {r['run']} attempt {r['attempt']} durations ({d['tests']} tests): "
                    f"model setup {d['setup_seconds']}s (slowest {d['slowest_setup_seconds']}s "
                    f"{d['slowest_setup_test']}), test call {d['call_seconds']}s, "
                    f"teardown {d['teardown_seconds']}s"
                )
        for t in r.get("model_timing") or ():
            values = " ".join(f"{k}={v:g}s" if k not in ("calls", "texts", "threads", "reused", "embedded") else f"{k}={v:g}"
                              for k, v in t["values"].items())
            lines.append(f"run {r['run']} attempt {r['attempt']} model timing: {t['kind']} in {t['phase']} {t['test']} {values}")
    summary = summarize(rows)
    for kind in ("miss", "hit"):
        if kind in summary:
            s = summary[kind]
            lines.append(
                f"successful cache {kind} (n={s['count']}): semantic {s['semantic_seconds']}s, "
                f"cache step {s['cache_seconds']}s "
                f"(restore {s['restore_seconds']}s, save {s['save_seconds']}s, total {s['total_seconds']}s)"
            )
    if "delta" in summary:
        d = summary["delta"]
        lines.append(
            f"cache net vs uncached semantic: {d['net_saved_seconds']:+.1f}s "
            f"(semantic saved {d['semantic_saved_seconds']:+.1f}s, hit cache step {d['hit_cache_seconds']:.1f}s)"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sha", required=True)
    ap.add_argument("--event")
    ap.add_argument("--require-miss-and-hit", action="store_true")
    ap.add_argument("--require-success", action="store_true")
    ap.add_argument("--require-durations", action="store_true")
    ap.add_argument("--max-seconds", "--max-call-seconds", dest="max_call_seconds", type=float)
    ap.add_argument("--phase", choices=("call", "setup", "total"), default="call")
    ap.add_argument("--baseline-sha")
    ap.add_argument("--min-runs", type=int, default=0)
    ap.add_argument("--add-cache-steps", action="store_true")
    ap.add_argument("--max-hit-embedded", type=int)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(message)s")

    if a.max_call_seconds is not None or a.baseline_sha or a.max_hit_embedded is not None:
        a.require_durations = True
    rows = attempts(a.sha, a.event, durations=a.require_durations)
    for line in format_report(rows):
        log.info("%s", line)
    ok = [r for r in rows if r["conclusion"] == "success" and r["semantic_step"] == "success"]
    if not rows:
        log.error("no ci runs for %s", a.sha)
        return 1
    if a.require_success and not ok:
        log.error("no successful ci run with a passing semantic step")
        return 1
    if a.require_durations and not any(r.get("durations") for r in ok):
        log.error("no successful ci run with a pytest slowest durations table")
        return 1
    sampled = [r for r in ok if r.get("durations")] if a.require_durations else ok
    if len(sampled) < a.min_runs:
        log.error("only %d successful runs, need at least %d", len(sampled), a.min_runs)
        return 1
    what = {"call": "test call", "setup": "model setup", "total": "setup and call"}[a.phase]
    if a.add_cache_steps:
        what += " plus cache steps"
    median = median_phase_seconds(ok, a.phase, a.add_cache_steps)
    if a.max_call_seconds is not None or a.baseline_sha:
        log.info("median %s %ss over %d successful runs", what, median, len(ok))
    if a.max_call_seconds is not None and (median is None or median > a.max_call_seconds):
        log.error("median %s over budget: %ss > %.2fs", what, median, a.max_call_seconds)
        return 1
    if a.baseline_sha:
        base_rows = attempts(a.baseline_sha, a.event, durations=True)
        for line in format_report(base_rows):
            log.info("baseline %s", line)
        base = median_phase_seconds(
            [r for r in base_rows if r["conclusion"] == "success" and r["semantic_step"] == "success"],
            a.phase, a.add_cache_steps,
        )
        if base is None:
            log.error("no successful baseline ci run with a pytest slowest durations table")
            return 1
        log.info("median %s %ss vs baseline %ss (%+.2fs)", what, median, base, (median or 0.0) - base)
        if median is None or median >= base:
            log.error("median %s is not below the baseline", what)
            return 1
    if a.max_hit_embedded is not None:
        errors = hit_embedded_errors(ok, a.max_hit_embedded)
        for e in errors:
            log.error("%s", e)
        if errors:
            return 1
        log.info("kept vectors: every exact vector cache hit embedded at most %d documents", a.max_hit_embedded)
    if a.require_miss_and_hit:
        miss = [r for r in ok if r["cache"] == "miss"]
        hit = [r for r in ok if r["cache"] == "hit"]
        if not (
            miss
            and hit
            and min(h["run"] * 100 + h["attempt"] for h in hit) > min(m["run"] * 100 + m["attempt"] for m in miss)
        ):
            log.error("need a successful cache miss followed by a successful cache hit")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
