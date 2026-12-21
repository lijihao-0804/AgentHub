"""Lazy BGE-M3 dense embedding adapter."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Sequence
from functools import cached_property
from threading import Lock
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.adapters.encoder_identity import dense_model_identity, inference_precision
from packages.knowledge.contracts import KnowledgeProviderError


def _resolve_device(requested: str, torch: Any) -> str:
    if requested == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    if requested == "cuda" and not torch.cuda.is_available():
        raise KnowledgeProviderError("CUDA_UNAVAILABLE", "CUDA was requested but is unavailable.")
    return requested


class BgeM3DenseEmbedder:
    def __init__(
        self,
        *,
        model_name: str = "BAAI/bge-m3",
        device: str = "auto",
        batch_size: int = 8,
        expected_dimension: int = 1024,
        local_files_only: bool = False,
    ) -> None:
        self.model_name = model_name
        self.local_files_only = local_files_only
        self.device_request = device
        self.batch_size = batch_size
        self.expected_dimension = expected_dimension
        self._model: Any | None = None
        self._device: str | None = None
        self._load_lock = Lock()

    @property
    def dimension(self) -> int:
        return self.expected_dimension

    @cached_property
    def _loaded_identity(self) -> str | None:
        try:
            return dense_model_identity(self._model)
        except Exception:
            # Unsupported model implementations can still encode without reuse.
            return None

    def document_cache_fingerprint(self) -> str | None:
        model = self._load_model()
        with self._load_lock:
            identity = self._loaded_identity
        if identity is None:
            return None
        try:
            return canonical_json_hash(
                {
                    "encoder": "sentence-transformer-encode-document-v1",
                    "model": identity,
                    "normalize_embeddings": True,
                    "batch_size": self.batch_size,
                    "dimension": self.expected_dimension,
                    "inference": inference_precision(model.device),
                }
            )
        except Exception:
            return None

    def _load_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            try:
                import torch
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise KnowledgeProviderError(
                    "EMBEDDER_UNAVAILABLE",
                    "The dense embedding runtime is not installed.",
                ) from exc
            self._device = _resolve_device(self.device_request, torch)
            model_kwargs: dict[str, Any] = {}
            if self._device == "cuda":
                model_kwargs["torch_dtype"] = torch.float16
            try:
                model = SentenceTransformer(
                    self.model_name,
                    device=self._device,
                    model_kwargs=model_kwargs,
                    **(
                        {"local_files_only": True, "trust_remote_code": False}
                        if self.local_files_only
                        else {}
                    ),
                )
            except Exception as exc:
                raise KnowledgeProviderError(
                    "EMBEDDER_LOAD_FAILED",
                    "The dense embedding model could not be loaded.",
                ) from exc
            get_dimension = getattr(model, "get_embedding_dimension", None)
            actual_dimension = (
                get_dimension() if get_dimension else model.get_sentence_embedding_dimension()
            )
            if actual_dimension != self.expected_dimension:
                raise KnowledgeProviderError(
                    "EMBEDDER_DIMENSION_MISMATCH",
                    "The dense embedding model dimension is incompatible.",
                )
            self._model = model
            return model

    def document_windows(self, texts: Iterable[str], width: int) -> Iterator[str]:
        """Yield overlapping token windows, preserving text boundaries without truncation."""
        model = self._load_model()
        if model.default_prompt_name:
            raise ValueError("Implicit document prompts are not supported")
        tokenizer = model.tokenizer
        limit = min(model.max_seq_length, tokenizer.model_max_length)
        width = min(width, limit - tokenizer.num_special_tokens_to_add(pair=False))
        if width < 1:
            raise ValueError("No usable semantic token budget")
        for text in texts:
            offsets = tokenizer(
                text, add_special_tokens=False, truncation=False, return_offsets_mapping=True
            )["offset_mapping"]
            if not offsets:
                raise ValueError("Empty semantic token sequence")
            start = 0
            while start < len(offsets):
                end = min(start + width, len(offsets))
                left = offsets[start][0] if start else 0
                right = offsets[end - 1][1] if end < len(offsets) else len(text)
                window = text[left:right].strip()
                # A substring can retokenize differently at a WordPiece boundary.
                if not window or len(tokenizer(window, truncation=False)["input_ids"]) > limit:
                    raise ValueError("Cannot encode semantic window without truncation")
                yield window
                if end == len(offsets):
                    break
                start += max(1, width // 2)

    @staticmethod
    def _validate(vector: Any, expected_dimension: int) -> tuple[float, ...]:
        values = tuple(float(value) for value in vector)
        if len(values) != expected_dimension or not all(math.isfinite(value) for value in values):
            raise KnowledgeProviderError(
                "EMBEDDER_INVALID_VECTOR",
                "The dense embedding provider returned an invalid vector.",
            )
        return values

    def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if not texts:
            return ()
        model = self._load_model()
        try:
            vectors = model.encode(
                list(texts),
                batch_size=self.batch_size,
                convert_to_numpy=True,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
        except Exception as exc:
            raise KnowledgeProviderError(
                "EMBEDDER_INFERENCE_FAILED",
                "The dense embedding provider failed.",
            ) from exc
        return tuple(self._validate(vector, self.expected_dimension) for vector in vectors)

    def embed_query(self, text: str) -> tuple[float, ...]:
        return self.embed_documents((text,))[0]

    def warm(self) -> None:
        """Load the weights now, so the first real query does not pay for them.

        Loading BGE-M3 takes tens of seconds; inside a tool call that is longer
        than the tool timeout, so the first retrieval after a process start
        fails rather than being slow.
        """

        self._load_model()


__all__ = ["BgeM3DenseEmbedder"]
