"""A semantic run ends with the model preparation split into stages, by test phase (AOM-127)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# A fastembed stand-in: each stage sleeps a distinct time, so the summary shows which one it timed.
FAKE_FASTEMBED = '''
import time

class _Inner:
    def __init__(self):
        self.tokenizer = None
        self.session = None

    def _ensure_tokenizer(self):
        time.sleep(0.05)
        self.tokenizer = "tok"

    def load_onnx_model(self):
        time.sleep(0.6)
        self.session = "onnx"

    def passage_embed(self, texts, **kwargs):
        for _ in texts:
            time.sleep(0.26)  # two texts pass the 0.5s that makes the call worth a line
            yield [3.0, 4.0]


class TextEmbedding:
    def __init__(self, model_name, cache_dir=None, lazy_load=False, **kwargs):
        time.sleep(0.3)  # the download; the prefetch pays it, the fixture's file check does not
        self.model = _Inner()
        if not lazy_load:
            self.model._ensure_tokenizer()
            self.model.load_onnx_model()

    def passage_embed(self, texts, **kwargs):
        return self.model.passage_embed(texts, **kwargs)
'''

PLUGIN = '''
from auto_ontology_mcp import semantic
semantic.semantic_dependencies_available = lambda: True
'''

# Built with format() so conftest's scan for model test files does not take this file for one.
MODEL_TEST = '''
from conftest import _session_embedder


def test_model({fixture}):
    assert {fixture}.model.session == "onnx"
    assert _session_embedder().embed_documents(["a", "bb"]) == [[0.6, 0.8], [0.6, 0.8]]
'''.format(fixture="semantic" + "_model")


def test_summary_splits_model_preparation_by_stage_and_phase(tmp_path):
    (tmp_path / "fastembed.py").write_text(FAKE_FASTEMBED)
    (tmp_path / "fake_semantic.py").write_text(PLUGIN)
    (tmp_path / "test_model.py").write_text(MODEL_TEST)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")  # keeps the repository's pytest options out
    path = os.pathsep.join([str(tmp_path), str(ROOT / "tests"), os.environ.get("PYTHONPATH", "")])
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "fake_semantic", "-p", "conftest",
         "test_model.py"],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": path}, capture_output=True, text=True, timeout=120,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "semantic model timing" in out, out
    load = re.search(r"semantic-timing model_load setup \S*test_model\.py::test_model "
                     r"download_wait=([\d.]+) files=([\d.]+) tokenizer=([\d.]+) onnx_session=([\d.]+) total=([\d.]+)", out)
    assert load, out
    wait, files, tokenizer, onnx, total = map(float, load.groups())
    # The prefetch started at session start and sleeps 0.3s; the fixture waits for what is left of it.
    # Only lower bounds and the gap between stages: a busy machine stretches every sleep, but the
    # tokenizer (0.05s) never takes the onnx session's 0.6s unless the stages were timed together.
    assert 0.05 <= tokenizer < 0.6 <= onnx, out
    assert wait + files >= 0.3 - 0.05 and total >= wait + files + tokenizer + onnx - 0.01, out
    prefetch = re.search(r"semantic-timing prefetch \S+ \S+ download=([\d.]+)", out)
    assert prefetch and float(prefetch.group(1)) >= 0.3, out
    assert re.search(r"semantic-timing call call \S*test_model\.py::test_model wall=[\d.]+ cpu=[\d.]+ threads=\d+", out), out
    assert re.search(r"semantic-timing embed call \S*test_model\.py::test_model calls=1 texts=2 seconds=", out), out
