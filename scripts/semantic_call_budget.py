"""Run the real-model semantic CLI benchmark test locally and fail when it is too slow.

Usage:
  uv run --extra semantic python scripts/semantic_call_budget.py [--max-seconds 7]

The test loads the model on first use inside its call (AOM-127; before, the session fixture loaded
it in setup), so setup plus call is budgeted.
Durations are parsed with ci_semantic_timing.pytest_durations, the same parser CI timing uses.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from ci_semantic_timing import pytest_durations  # noqa: E402

TEST = "tests/test_benchmark_semantic_model.py::test_cli_semantic_flag_measures_recall_gain_and_latency"
log = logging.getLogger("semantic_call_budget")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-seconds", "--max-call-seconds", dest="max_seconds", type=float, default=7.0)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    env = {**os.environ, "AO_REQUIRE_SEMANTIC": "1"}
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--durations=0", "--durations-min=0", TEST]
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    if proc.returncode != 0:
        print(out[-3000:])
        log.error("test failed (exit %d)", proc.returncode)
        return 1
    d = pytest_durations(out)
    if d is None:
        print(out[-3000:])
        log.error("no pytest durations table in output")
        return 1
    log.info("setup=%.2fs call=%.2fs total=%.2fs budget=%.2fs", d["setup_seconds"], d["call_seconds"],
             d["total_seconds"], args.max_seconds)
    return 0 if d["total_seconds"] <= args.max_seconds else 1


if __name__ == "__main__":
    sys.exit(main())
