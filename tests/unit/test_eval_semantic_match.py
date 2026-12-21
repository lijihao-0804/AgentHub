import math
import re
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from packages.evaluation import semantic_match as sm

PIN = "a" * 64


class Tokenizer:
    model_max_length = 6

    def num_special_tokens_to_add(self, *, pair):
        return 2

    def __call__(self, text, *, truncation, add_special_tokens=True, **kwargs):
        assert truncation is False
        spans = [match.span() for match in re.finditer(r"\S+", text)]
        return {"offset_mapping": spans, "input_ids": [1] * (len(spans) + 2 * add_special_tokens)}


@pytest.fixture
def local(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        knowledge_embedding_model=str(tmp_path),
        knowledge_embedding_device="cpu",
        knowledge_embedding_provider="local",
        knowledge_embedding_batch_size=2,
        knowledge_dense_vector_size=2,
    )
    batches = []

    def encode(texts, **kwargs):
        assert 0 < len(texts) <= kwargs["batch_size"] == 2
        assert all(len(text.split()) <= 4 for text in texts)
        batches.append(texts)

        def vector(text):
            if "close account" in text or "terminate membership" in text:
                return (3, 0)
            if "intro" in text:
                return (0, -2)
            return (0, 2)

        return [vector(text) for text in texts]

    model = SimpleNamespace(
        tokenizer=Tokenizer(),
        max_seq_length=6,
        default_prompt_name=None,
        get_sentence_embedding_dimension=lambda: 2,
        encode=encode,
    )
    constructor = Mock(return_value=model)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=constructor)
    )
    monkeypatch.setattr(sm, "get_settings", lambda: settings)
    fingerprint = Mock(return_value=PIN)
    monkeypatch.setattr(sm.BgeM3DenseEmbedder, "document_cache_fingerprint", fingerprint)
    sm._load.cache_clear()
    yield SimpleNamespace(
        settings=settings, batches=batches, constructor=constructor, model=model, pin=fingerprint
    )
    sm._load.cache_clear()


def check(documents, **overrides):
    return sm.matches(
        **{
            "answers": ["close account"],
            "documents": documents,
            "encoder_hash": PIN,
            "threshold": 1.0,
            **overrides,
        }
    )


def test_offline_reuse_and_revision_boundaries(local):
    assert sm.current_encoder_hash() == PIN
    assert not check([["terminate"], ["membership"]])
    assert check([["terminate", "membership"]])
    local.constructor.assert_called_once_with(
        local.settings.knowledge_embedding_model,
        device="cpu",
        local_files_only=True,
        trust_remote_code=False,
        model_kwargs={},
    )
    local.pin.return_value = "b" * 64
    with pytest.raises(ValueError, match="mismatch"):
        check([["terminate membership"]])


def test_overlap_long_tail_and_bounded_batches(local):
    assert check(
        [["x y z a b c d terminate", "membership now"]],
        answers=["intro intro intro intro intro close account"],
    )
    assert any("terminate membership" in text for batch in local.batches for text in batch)


def test_reject_retokenization_overflow(local):
    local.model.tokenizer.num_special_tokens_to_add = lambda **kwargs: 0
    with pytest.raises(ValueError):
        check([["one two three four five six"]])


def test_provider_and_empty_answers(local):
    with pytest.raises(ValueError):
        check([["text"]], answers=[])
    local.settings.knowledge_embedding_provider = "remote"
    with pytest.raises(ValueError):
        sm.current_encoder_hash()
    local.constructor.assert_not_called()


@pytest.mark.parametrize("model", ["BAAI/bge-m3", "//server/share/model"])
def test_reject_remote_before_stat(local, monkeypatch, model):
    local.settings.knowledge_embedding_model = model
    stat = Mock()
    monkeypatch.setattr(sm.Path, "is_dir", stat)
    with pytest.raises(ValueError):
        sm.current_encoder_hash()
    stat.assert_not_called()
    local.constructor.assert_not_called()


def test_missing_identity(local):
    local.pin.return_value = None
    with pytest.raises(ValueError):
        sm.current_encoder_hash()
    assert not local.batches


@pytest.mark.parametrize("threshold", [0, -1, True, 1.1, math.nan, math.inf])
def test_invalid_threshold(local, threshold):
    with pytest.raises(ValueError):
        check([["text"]], threshold=threshold)
    local.constructor.assert_not_called()


@pytest.mark.parametrize("documents", [[], [[]], [["text", " "]], ["text"]])
def test_missing_evidence(local, documents):
    with pytest.raises(ValueError):
        check(documents)


@pytest.mark.parametrize("vectors", [[], [(0, 0)], [(math.nan, 1)], [(math.inf, 1)], [(1,)]])
def test_invalid_embeddings(local, vectors):
    local.model.encode = lambda *args, **kwargs: vectors
    with pytest.raises(ValueError):
        check([["text"]])


@pytest.mark.parametrize("cap", ["_MAX_REFERENCE_WINDOWS", "_MAX_PASSAGE_WINDOWS", "_MAX_PAIRS"])
def test_expansion_cannot_silently_truncate_screen(local, monkeypatch, cap):
    monkeypatch.setattr(sm, cap, 0)
    with pytest.raises(ValueError):
        check([["neutral"]])
    assert not local.batches
