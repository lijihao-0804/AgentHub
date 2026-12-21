"""Lazy multilingual lexical adapter based on the BGE-M3 tokenizer."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from functools import cached_property
from platform import python_version
from threading import Lock
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.adapters.encoder_identity import tokenizer_identity
from packages.knowledge.contracts import KnowledgeProviderError, SparseEncoding


@dataclass(frozen=True)
class BM25:
    """Document-side saturation. The index supplies IDF, queries retain log TF."""

    k1: float = 1.2
    b: float = 0.75
    avgdl: float = 256.0

    def __post_init__(self) -> None:
        if not all(math.isfinite(v) for v in (self.k1, self.b, self.avgdl)) or not (
            0 < self.k1 <= 100 and 0 <= self.b <= 1 and 1 <= self.avgdl <= 1e9
        ):
            raise ValueError("Invalid BM25 k1, b or average token length")

    def identity(self) -> dict[str, object]:
        return {"encoder": "bge-bm25-v1", **asdict(self)}


class BgeM3SparseEncoder:
    def __init__(self, *, model_name: str = "BAAI/bge-m3", bm25: BM25 | None = None) -> None:
        self._bm25 = bm25
        self.model_name = model_name
        self._tokenizer: Any | None = None
        self._load_lock = Lock()

    @cached_property
    def _loaded_identity(self) -> str | None:
        try:
            return canonical_json_hash(
                {
                    **(
                        self._bm25.identity()
                        if self._bm25
                        else {"encoder": "bge-token-count-one-plus-ln-v1"}
                    ),
                    "tokenizer": tokenizer_identity(self._tokenizer),
                    "python": python_version(),
                    "add_special_tokens": True,
                    "exclude_special_ids": True,
                    "truncation": True,
                }
            )
        except Exception:
            return None

    def document_cache_fingerprint(self) -> str | None:
        self._load_tokenizer()
        with self._load_lock:
            return self._loaded_identity

    def _load_tokenizer(self) -> Any:
        if self._tokenizer is not None:
            return self._tokenizer
        with self._load_lock:
            if self._tokenizer is not None:
                return self._tokenizer
            try:
                from transformers import AutoTokenizer
            except ImportError as exc:
                raise KnowledgeProviderError(
                    "SPARSE_ENCODER_UNAVAILABLE",
                    "The sparse tokenizer runtime is not installed.",
                ) from exc
            try:
                self._tokenizer = AutoTokenizer.from_pretrained(self.model_name)
            except Exception as exc:
                raise KnowledgeProviderError(
                    "SPARSE_TOKENIZER_LOAD_FAILED",
                    "The multilingual sparse tokenizer could not be loaded.",
                ) from exc
            return self._tokenizer

    def encode_documents(self, texts: Sequence[str]) -> tuple[SparseEncoding, ...]:
        return tuple(self._encode(text, self._bm25) for text in texts)

    def encode_query(self, text: str) -> SparseEncoding:
        return self._encode(text, None)

    def _encode(self, text: str, bm25: BM25 | None) -> SparseEncoding:
        tokenizer = self._load_tokenizer()
        try:
            encoded = tokenizer(text, add_special_tokens=True, truncation=True)
            token_ids = encoded["input_ids"]
            special_ids = set(tokenizer.all_special_ids)
        except Exception as exc:
            raise KnowledgeProviderError(
                "SPARSE_ENCODING_FAILED",
                "The sparse tokenizer failed.",
            ) from exc
        counts = Counter(
            int(token_id) for token_id in token_ids if int(token_id) not in special_ids
        )
        indices = tuple(sorted(counts))
        if bm25:
            norm = bm25.k1 * (1 - bm25.b + bm25.b * counts.total() / bm25.avgdl)
            values = tuple(counts[i] * (bm25.k1 + 1) / (counts[i] + norm) for i in indices)
        else:
            values = tuple(1.0 + math.log(counts[index]) for index in indices)
        return SparseEncoding(indices=indices, values=values)

    def warm(self) -> None:
        """Fetch and build the tokenizer ahead of the first query."""

        self._load_tokenizer()


__all__ = ["BM25", "BgeM3SparseEncoder"]
