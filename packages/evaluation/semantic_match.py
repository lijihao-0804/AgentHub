"""Offline, fingerprint-pinned semantic screening of frozen knowledge revisions."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterable, Iterator
from functools import lru_cache
from itertools import batched, islice
from pathlib import Path
from threading import Lock

from packages.core.config.settings import get_settings
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder

_lock = Lock()
_digest = re.compile("[0-9a-f]{64}")
_WINDOW_TOKENS = 96
_MAX_REFERENCE_WINDOWS = 256
_MAX_PASSAGE_WINDOWS = 4096
_MAX_PAIRS = 262144


def _local_directory(path: Path) -> bool:
    if not path.is_absolute() or path.anchor.startswith(("//", "\\\\")):
        return False
    if os.name == "nt":
        from ctypes import windll

        # Reject mapped network drives before any directory lookup.
        if windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6):
            return False
    return path.is_dir()


@lru_cache(maxsize=1)
def _load(path: str, device: str, batch: int, dimension: int) -> BgeM3DenseEmbedder:
    return BgeM3DenseEmbedder(
        model_name=path,
        device=device,
        batch_size=batch,
        expected_dimension=dimension,
        local_files_only=True,
    )


def _encoder() -> tuple[BgeM3DenseEmbedder, str]:
    try:
        settings = get_settings()
        path = Path(settings.knowledge_embedding_model)
        if settings.knowledge_embedding_provider != "local" or not _local_directory(path):
            raise ValueError("Expected an absolute local encoder directory")
        encoder = _load(
            str(path),
            settings.knowledge_embedding_device,
            settings.knowledge_embedding_batch_size,
            settings.knowledge_dense_vector_size,
        )
        fingerprint = encoder.document_cache_fingerprint()
        if not fingerprint or not _digest.fullmatch(fingerprint):
            raise ValueError("Missing semantic encoder fingerprint")
        return encoder, fingerprint
    except Exception as exc:
        raise ValueError("Cannot verify local semantic encoder") from exc


def current_encoder_hash() -> str:
    """Return the live document encoder fingerprint for pinning before evaluation."""
    with _lock:
        return _encoder()[1]


def _vectors(encoder: BgeM3DenseEmbedder, texts: Iterable[str]) -> Iterator[tuple[float, ...]]:
    for batch in batched(texts, encoder.batch_size):
        vectors = encoder.embed_documents(batch)
        if len(vectors) != len(batch):
            raise ValueError("Incomplete semantic vector batch")
        for vector in vectors:
            norm = math.hypot(*vector)
            if len(vector) != encoder.dimension or not math.isfinite(norm) or norm == 0:
                raise ValueError("Invalid semantic vector")
            yield tuple(value / norm for value in vector)


def _passages(documents: list[list[str]]) -> Iterator[str]:
    for chunks in documents:
        yield from chunks
        if len(chunks) > 1:
            yield " ".join(chunks)


def _valid(texts: list[str]) -> bool:
    return (
        isinstance(texts, list)
        and bool(texts)
        and all(isinstance(text, str) and text.strip() for text in texts)
    )


def matches(
    answers: list[str], documents: list[list[str]], *, encoder_hash: str, threshold: float
) -> bool:
    """Flag any answer/passage window with cosine similarity at least threshold."""
    if (
        not _valid(answers)
        or not isinstance(documents, list)
        or not documents
        or not all(_valid(chunks) for chunks in documents)
        or not isinstance(encoder_hash, str)
        or not _digest.fullmatch(encoder_hash)
        or type(threshold) not in (float, int)
        or not 0 < threshold <= 1
    ):
        raise ValueError("Invalid semantic evidence or matching policy")
    with _lock:
        encoder, fingerprint = _encoder()
        if fingerprint != encoder_hash:
            raise ValueError("Semantic encoder fingerprint mismatch")
        try:
            # Token expansion can be much larger than the input row count. Refuse
            # incomplete coverage before expensive inference or a partial clean verdict.
            questions = list(
                islice(
                    encoder.document_windows(answers, _WINDOW_TOKENS), _MAX_REFERENCE_WINDOWS + 1
                )
            )
            if not 1 <= len(questions) <= _MAX_REFERENCE_WINDOWS:
                raise ValueError("Reference window coverage unavailable")
            cap = min(_MAX_PASSAGE_WINDOWS, _MAX_PAIRS // len(questions))
            passages = list(
                islice(encoder.document_windows(_passages(documents), _WINDOW_TOKENS), cap + 1)
            )
            if not 1 <= len(passages) <= cap:
                raise ValueError("Passage window coverage unavailable")
            references = list(_vectors(encoder, questions))
            for vector in _vectors(encoder, passages):
                for reference in references:
                    score = math.sumprod(reference, vector)
                    if not math.isfinite(score):
                        raise ValueError("Invalid semantic similarity")
                    if score >= threshold or reference == vector:
                        return True
            return False
        except Exception as exc:
            raise ValueError("Cannot compare semantic evidence") from exc
