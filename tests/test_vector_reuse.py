"""Vector sync embeds each text once: same-hash vectors are copied across partitions, batched
syncs flush in one embedding call, and fastembed runs texts sorted by length."""

from __future__ import annotations

import importlib.util
import json
import traceback
from pathlib import Path

import pytest

from auto_ontology_mcp import semantic
from auto_ontology_mcp.semantic import VectorIndex

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "benchmarks" / "run_benchmark.py"


class CountingEmbedder:
    model_name = "stub-model"

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    @staticmethod
    def _vec(text: str) -> list[float]:
        return [float(len(text)), 1.0, float(sum(map(ord, text)) % 7)]

    def embed_documents(self, texts):
        texts = list(texts)
        self.calls.append(texts)
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


def _backends() -> list[bool]:
    probe = VectorIndex(Path("/nonexistent"), enabled=True, embedder=CountingEmbedder(), use_sqlite_vec=True)
    return [False, True] if probe._can_load_sqlite_vec() else [False]


@pytest.mark.parametrize("use_vec0", _backends())
def test_reuse_same_hash_vector_from_another_partition(tmp_path, use_vec0):
    emb = CountingEmbedder()
    index = VectorIndex(tmp_path / "v.sqlite", enabled=True, embedder=emb, use_sqlite_vec=use_vec0)
    index.sync_items("knowledge", "term", {"k1": "Order Status", "k2": "Customer"})
    assert emb.calls == [["Order Status", "Customer"]]

    stats = index.sync_items("ontology:ds", "term", {"t1": "Order Status", "t2": "Revenue", "t3": "Revenue"})
    assert stats == {"embedded": 3, "deleted": 0, "unchanged": 0}
    # Only the new text is embedded, once, although two items carry it.
    assert emb.calls[1:] == [["Revenue"]]
    hits = index.search("ontology:ds", ["term"], "Order Status", min_similarity=0.99)
    assert [h.item_id for h in hits][:1] == ["t1"]
    # The copied vector lives in its own partition: deleting the source keeps it.
    index.sync_items("knowledge", "term", {})
    assert [h.item_id for h in index.search("ontology:ds", ["term"], "Order Status", min_similarity=0.99)][:1] == ["t1"]
    assert len(emb.calls) == 2


def test_reuse_skipped_after_model_change_and_batched_flush_is_one_call(tmp_path):
    emb = CountingEmbedder()
    index = VectorIndex(tmp_path / "v.sqlite", enabled=True, embedder=emb, use_sqlite_vec=False)
    with index.batched():
        index.sync_items("knowledge", "passage", {"p1": "first"})
        index.sync_items("knowledge", "passage", {"p1": "first", "p2": "second"})
        index.sync_items("knowledge", "term", {"t1": "first", "t2": "third"})
        with index.batched():
            index.sync_items("knowledge", "source", {"s1": "fourth"})
        assert emb.calls == []
    assert emb.calls == [["first", "second", "third", "fourth"]]

    other = CountingEmbedder()
    other.model_name = "stub-model-2"
    index2 = VectorIndex(tmp_path / "v.sqlite", enabled=True, embedder=other, use_sqlite_vec=False)
    index2.sync_items("knowledge", "term", {"t1": "first"})
    assert other.calls == [["first"]]  # the old model's vectors were dropped, not reused


def test_sorted_embedding_keeps_input_order(monkeypatch, tmp_path):
    batches: list[list[str]] = []

    class FakeTextEmbedding:
        def __init__(self, model_name, cache_dir=None):
            pass

        def passage_embed(self, texts, batch_size=256):
            texts = list(texts)
            for i in range(0, len(texts), batch_size):
                batches.append(texts[i : i + batch_size])
            for t in texts:
                yield [float(len(t)), 1.0]

    class FakeModule:
        TextEmbedding = FakeTextEmbedding

    monkeypatch.setattr(semantic, "_MODEL_CACHE", {})
    monkeypatch.setattr(semantic.importlib, "import_module", lambda name: FakeModule)
    monkeypatch.setattr(semantic.FastEmbedder, "EMBED_BATCH_SIZE", 2)
    texts = ["a long passage", "id", "mid text", "x"]
    vecs = semantic.FastEmbedder("m", cache_dir=tmp_path).embed_documents(texts)
    assert batches == [["x", "id"], ["mid text", "a long passage"]]
    assert [round(v[0] / v[1], 6) for v in vecs] == [float(len(t)) for t in texts]


def test_benchmark_hybrid_embeds_each_synced_text_once(tmp_path):
    spec = importlib.util.spec_from_file_location("run_benchmark_reuse", SCRIPT_PATH)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)

    sync_calls: list[tuple[str, list[str]]] = []

    class Stub(runner.HashEmbedder):
        model_name = "reuse-stub"

        def embed_documents(self, texts):
            texts = list(texts)
            names = [f.name for f in traceback.extract_stack()]
            if "_sync_plans" in names:
                sync_calls.append(("setup" if "batched" in names else "search", texts))
            return super().embed_documents(texts)

        def embed_queries(self, texts):
            return [self._encode(t) for t in texts]

    tasks = json.loads(runner.DEFAULT_TASKS_PATH.read_text(encoding="utf-8"))
    tasks.pop("answerable_semantic", None)
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps(tasks, ensure_ascii=False), encoding="utf-8")
    runner.run_semantic_benchmark(path, warmup=0, iterations=1, embedder=Stub())

    synced = [t for _, texts in sync_calls for t in texts]
    assert synced and len(synced) == len(set(synced)), "a text was embedded twice by vector sync"
    # The setup runs once in a lexical template store (AOM-128), so the hybrid copy embeds its
    # concepts on the first search instead of in a deferred setup batch.
    assert [phase for phase, _ in sync_calls].count("setup") == 0
    assert len(sync_calls) <= 4, [len(t) for _, t in sync_calls]
