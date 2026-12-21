from math import log
from types import SimpleNamespace

import pytest

from packages.core.config.settings import Settings
from packages.knowledge import composition
from packages.knowledge.adapters.sparse import BM25, BgeM3SparseEncoder


class Tokenizer:
    all_special_ids = [0]

    def __call__(self, text, **kwargs):
        return {"input_ids": [0, *map(int, text.split()), 0]}


def test_bm25_documents_only(monkeypatch):
    monkeypatch.setattr("packages.knowledge.adapters.sparse.tokenizer_identity", lambda _: "fixed")
    legacy = BgeM3SparseEncoder()
    normalized = BgeM3SparseEncoder(bm25=BM25(k1=2, b=1, avgdl=2))
    legacy._tokenizer = normalized._tokenizer = Tokenizer()
    assert legacy.document_cache_fingerprint() != normalized.document_cache_fingerprint()
    assert normalized.encode_query("1 1") == legacy.encode_documents(["1 1"])[0]
    assert legacy.encode_query("1 1").values == (1 + log(2),)
    short, long, empty = normalized.encode_documents(["1 1", "2 1 1 3", ""])
    assert short.values == (1.5,)
    assert long.indices == (1, 2, 3)
    assert long.values[0] == 1
    assert empty.indices == empty.values == ()


@pytest.mark.parametrize(
    "values",
    [(0, 1, 1), (1, 1.1, 1), (1, -1, 1), (1, 1, 0), (float("nan"), 1, 1), (1, 1, float("inf"))],
)
def test_invalid_parameters(values):
    with pytest.raises(ValueError):
        BM25(*values)


def test_opt_in_isolates_collections(monkeypatch):
    monkeypatch.setattr(composition, "_components_cache", {})
    monkeypatch.setattr(composition, "QdrantVectorIndex", SimpleNamespace)
    settings = Settings(testing=True)

    def components(mode, b):
        return composition.production_retrieval_components(
            settings.model_copy(
                update={
                    "knowledge_sparse_mode": mode,
                    "knowledge_bm25_b": b,
                }
            )
        )

    initial = components("log_tf", 0.75)
    a = components("bm25", 0.75)
    assert a is components("bm25", 0.75)
    assert initial.index.collection_name == settings.knowledge_qdrant_collection
    assert len({x.index.collection_name for x in (initial, a, components("bm25", 0.2))}) == 3
    assert initial.dense.model_name == a.dense.model_name
    with pytest.raises(ValueError):
        components("unknown", 1)
