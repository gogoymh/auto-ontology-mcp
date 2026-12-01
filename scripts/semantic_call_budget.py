"""Run the real-model semantic CLI benchmark test locally and fail when it is too slow.

Usage:
  uv run --extra semantic python scripts/semantic_call_budget.py [--max-seconds 7]
      [--kept-vectors [--max-kept-texts 100]] [--test <name in tests/test_benchmark_semantic_model.py>]

The test loads the model on first use inside its call (AOM-127; before, the session fixture loaded
it in setup), so setup plus call is budgeted.
Durations are parsed with ci_semantic_timing.pytest_durations, the same parser CI timing uses.
--kept-vectors runs the test twice with AO_SEMANTIC_VECTORS naming one temporary file, as two CI
runs sharing the vector cache do (AOM-129): the second run must embed at most --max-kept-texts
texts (its queries and the few documents whose text is new in every run) and fewer than the first.
--test runs another test of tests/test_benchmark_semantic_model.py instead, such as the second model
test whose search index keeps its vectors next to the benchmark's (AOM-130); a run of one test counts
every text the session embedded.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from ci_semantic_timing import model_timing, pytest_durations  # noqa: E402

TEST_FILE = "tests/test_benchmark_semantic_model.py"
TEST = f"{TEST_FILE}::test_cli_semantic_flag_measures_recall_gain_and_latency"
VECTORS_ENV = "AO_SEMANTIC_VECTORS"
log = logging.getLogger("semantic_call_budget")


def run_test(env: dict[str, str], max_seconds: float, test: str = TEST) -> dict | None:
    """Run the test once: its pytest durations plus the texts it embedded, or None when it failed or ran over."""
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--durations=0", "--durations-min=0", test]
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    if proc.returncode != 0:
        print(out[-3000:])
        log.error("test failed (exit %d)", proc.returncode)
        return None
    d = pytest_durations(out)
    if d is None:
        print(out[-3000:])
        log.error("no pytest durations table in output")
        return None
    # Only this test runs, so every embed line (its phases and the "other" sum) belongs to it.
    d["texts"] = int(sum(t["values"].get("texts", 0) for t in model_timing(out) if t["kind"] == "embed"))
    log.info("setup=%.2fs call=%.2fs total=%.2fs budget=%.2fs embedded texts=%d", d["setup_seconds"], d["call_seconds"],
             d["total_seconds"], max_seconds, d["texts"])
    return d if d["total_seconds"] <= max_seconds else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-seconds", "--max-call-seconds", dest="max_seconds", type=float, default=7.0)
    parser.add_argument("--kept-vectors", action="store_true")
    parser.add_argument("--max-kept-texts", type=int, default=100)
    parser.add_argument("--test", help="a test name in " + TEST_FILE)
    args = parser.parse_args(argv)
    test = f"{TEST_FILE}::{args.test}" if args.test else TEST
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    env = {**os.environ, "AO_REQUIRE_SEMANTIC": "1"}
    env.pop(VECTORS_ENV, None)
    if not args.kept_vectors:
        return 0 if run_test(env, args.max_seconds, test) else 1
    with tempfile.TemporaryDirectory(prefix="aom-kept-vectors-") as tmp:
        env[VECTORS_ENV] = str(Path(tmp) / "vectors.sqlite")
        first = run_test(env, args.max_seconds, test)
        second = first and run_test(env, args.max_seconds, test)
    if not second:
        return 1
    log.info("embedded texts: %d in the first run, %d with the kept vectors (at most %d allowed)",
             first["texts"], second["texts"], args.max_kept_texts)
    if not 0 < second["texts"] <= args.max_kept_texts or second["texts"] >= first["texts"]:
        log.error("the second run did not reuse the kept vectors")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
