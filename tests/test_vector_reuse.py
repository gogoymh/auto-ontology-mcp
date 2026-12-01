"""Vector sync embeds each text once: same-hash vectors are copied across partitions, batched
syncs flush in one embedding call, and fastembed runs texts sorted by length."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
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


def _load_runner():
    spec = importlib.util.spec_from_file_location("run_benchmark_reuse", SCRIPT_PATH)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


def test_benchmark_hybrid_embeds_each_synced_text_once(tmp_path):
    runner = _load_runner()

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


def _semantic_tasks(runner, path: Path, edit=None) -> Path:
    tasks = json.loads(runner.DEFAULT_TASKS_PATH.read_text(encoding="utf-8"))
    tasks.pop("answerable_semantic", None)
    if edit:
        edit(tasks)
    path.write_text(json.dumps(tasks, ensure_ascii=False), encoding="utf-8")
    return path


def _counting_embedder(runner, model: str = "kept-stub"):
    class Counting(runner.HashEmbedder):
        model_name = model

        def __init__(self) -> None:
            self.documents: list[str] = []
            self.queries: list[str] = []

        def embed_documents(self, texts):
            texts = list(texts)
            self.documents += texts
            return super().embed_documents(texts)

        def embed_query(self, text):
            self.queries.append(text)
            return super().embed_query(text)

    return Counting()


def _run_kept(runner, tasks: Path, kept: Path | None, model: str = "kept-stub"):
    emb = _counting_embedder(runner, model)
    result = runner.run_semantic_benchmark(tasks, warmup=0, iterations=1, embedder=emb, vectors=kept)
    return emb, result


def _scores(result: dict) -> dict:
    return {
        mode: {**{k: m[k] for k in ("recall_at_3", "mrr", "recall_by_group", "negative_precision")}, "tasks": m["tasks"]}
        for mode, m in result["modes"].items()
    }


# The knowledge store's own columns carry sample values that are new in every run (random Term ids,
# capture times), so their four or five documents are embedded again whatever the file holds.
VOLATILE = re.compile(r"term_[0-9a-f]{6}|\d{4}-\d\d-\d\dT\d\d:")
MAX_VOLATILE = 6


def _stable(texts: list[str]) -> list[str]:
    assert len([t for t in texts if VOLATILE.search(t)]) <= MAX_VOLATILE
    return [t for t in texts if not VOLATILE.search(t)]


@pytest.fixture(scope="module")
def kept_run(tmp_path_factory):
    """One benchmark run that wrote its document vectors to a file; each test works on a copy."""
    runner = _load_runner()
    root = tmp_path_factory.mktemp("kept-vectors")
    tasks = _semantic_tasks(runner, root / "tasks.json")
    emb, result = _run_kept(runner, tasks, root / "cache" / "vectors.sqlite")
    texts = len(set(emb.documents))
    assert texts > 100 and len(emb.documents) == texts
    assert result["modes"]["hybrid"]["kept_vectors"] == {"reused": 0, "embedded": texts}
    return {"runner": runner, "tasks": tasks, "file": root / "cache" / "vectors.sqlite", "texts": texts, "result": result}


def _copy(kept_run: dict, tmp_path: Path) -> Path:
    return Path(shutil.copy(kept_run["file"], tmp_path / "vectors.sqlite"))


def test_benchmark_kept_vectors_skip_document_embedding_on_the_next_run(kept_run, tmp_path):
    runner, tasks, texts = kept_run["runner"], kept_run["tasks"], kept_run["texts"]
    assert sorted(p.name for p in kept_run["file"].parent.iterdir()) == ["vectors.sqlite"]
    kept = _copy(kept_run, tmp_path)

    # The store of this run is new (new item ids), yet its documents find their vectors by content hash.
    emb, second = _run_kept(runner, tasks, kept)
    assert _stable(emb.documents) == []  # only the texts that are new in every run were embedded
    assert emb.queries  # queries still go to the model
    again = len(emb.documents)
    assert second["modes"]["hybrid"]["kept_vectors"] == {"reused": texts - again, "embedded": again}
    assert _scores(second) == _scores(kept_run["result"])


def test_benchmark_kept_vectors_reembed_only_changed_texts(kept_run, tmp_path):
    runner, texts = kept_run["runner"], kept_run["texts"]

    def edit(tasks: dict) -> None:
        tasks["setup"]["terms"]["regions"][0]["description"] = "A sales territory that groups several US states."

    emb, result = _run_kept(runner, _semantic_tasks(runner, tmp_path / "edited.json", edit), _copy(kept_run, tmp_path))
    changed = _stable(emb.documents)
    assert 0 < len(changed) <= 5 and all("sales territory" in t for t in changed), changed
    stats = result["modes"]["hybrid"]["kept_vectors"]
    assert stats["embedded"] == len(emb.documents) and stats["reused"] == texts - len(emb.documents)


def test_benchmark_kept_vectors_reembed_everything_for_another_model_or_a_broken_file(kept_run, tmp_path):
    runner, tasks, texts = kept_run["runner"], kept_run["tasks"], kept_run["texts"]
    kept = _copy(kept_run, tmp_path)
    other, result = _run_kept(runner, tasks, kept, model="kept-stub-2")
    assert len(set(other.documents)) == texts  # another model's vectors are not reused
    assert result["modes"]["hybrid"]["kept_vectors"] == {"reused": 0, "embedded": texts}

    def embedded(model: str) -> int:
        inner = _counting_embedder(runner, model)
        wrapper = runner.KeptVectors(inner, kept)
        wrapper.embed_documents(other.documents)
        wrapper.save()
        return len(inner.documents)

    assert embedded("kept-stub-2") == 0  # the file now belongs to the new model
    assert embedded("kept-stub") == texts
    whole = kept.read_bytes()
    for broken in (b"not a database", whole[: len(whole) // 2], b""):
        kept.write_bytes(broken)
        assert embedded("kept-stub") == texts, "a broken file must not be used"
        assert embedded("kept-stub") == 0  # and it was replaced by a good one


def test_kept_vectors_file_is_left_alone_until_the_texts_change(tmp_path):
    runner = _load_runner()
    kept = tmp_path / "vectors.sqlite"

    def run(texts: list[str]) -> tuple[list[str], list[list[float]]]:
        inner = _counting_embedder(runner)
        wrapper = runner.KeptVectors(inner, kept)
        vectors = wrapper.embed_documents(texts)
        assert wrapper.embed_query("q") == inner.embed_query("q") and not hasattr(wrapper, "embed_queries")
        wrapper.save()
        return inner.documents, vectors

    embedded, first = run(["alpha", "beta", "alpha"])
    assert embedded == ["alpha", "beta"] and first[0] == first[2]
    # The index stores float32: a vector from the wrapper is stored exactly like the model's own.
    plain = runner.HashEmbedder().embed_documents(["alpha", "beta"])
    assert [semantic.serialize_float32(v) for v in first[:2]] == [semantic.serialize_float32(v) for v in plain]
    written = kept.read_bytes()
    embedded, second = run(["beta", "alpha", "alpha"])
    assert embedded == [] and second == [first[1], first[0], first[0]]
    assert kept.read_bytes() == written and sorted(p.name for p in tmp_path.iterdir()) == ["vectors.sqlite"]
    embedded, _ = run(["alpha", "gamma"])  # beta is dropped, gamma added
    assert embedded == ["gamma"] and kept.read_bytes() != written
    assert run(["beta"])[0] == ["beta"]

    # A file that cannot be written costs the next run its embedding, not this run its result.
    blocked = runner.KeptVectors(_counting_embedder(runner), tmp_path / "vectors.sqlite" / "inside.sqlite")
    assert len(blocked.embed_documents(["alpha"])) == 1
    blocked.save()
    assert kept.is_file()
