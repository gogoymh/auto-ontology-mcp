"""The semantic model download starts at session start when a model test file is named (AOM-126)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL_FILE = "tests/test_benchmark_semantic_model.py"

# Loaded with -p before conftest: records prefetch calls and the start of collection, in order,
# and fakes the download so the run needs neither fastembed nor the network.
RECORDER = '''
import json, os
from auto_ontology_mcp import semantic

EVENTS = []
semantic.semantic_dependencies_available = lambda: True
semantic.FastEmbedder.prefetch = lambda self: EVENTS.append("prefetch")

def pytest_collectstart(collector):
    if "collect" not in EVENTS:
        EVENTS.append("collect")

def pytest_unconfigure(config):
    with open(os.environ["PREFETCH_EVENTS"], "w") as fh:
        json.dump(EVENTS, fh)
'''


def _events(tmp_path: Path, *args: str) -> list[str]:
    (tmp_path / "prefetch_recorder.py").write_text(RECORDER)
    out = tmp_path / "events.json"
    env = {**os.environ, "PREFETCH_EVENTS": str(out), "PYTHONPATH": f"{tmp_path}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-p", "prefetch_recorder", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(out.read_text())


def test_named_model_file_prefetches_before_collection(tmp_path):
    events = _events(tmp_path, "tests/test_semantic_search.py", MODEL_FILE)
    assert events[:2] == ["prefetch", "collect"], events


def test_named_model_test_id_prefetches_before_collection(tmp_path):
    events = _events(tmp_path, f"{MODEL_FILE}::test_default_model_saves_missed_korean_compound_from_the_translated_search")
    assert events[:2] == ["prefetch", "collect"], events


def test_run_without_model_file_never_prefetches(tmp_path):
    assert _events(tmp_path, "tests/test_semantic_search.py", "tests/test_ci_semantic_timing.py") == ["collect"]


def test_folder_run_prefetches_after_collection(tmp_path):
    events = _events(tmp_path, "tests")
    assert events == ["collect", "prefetch"], events
