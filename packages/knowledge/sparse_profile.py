"""Sparse identity shared by publication and indexing without loading model adapters."""

import math
from dataclasses import asdict, dataclass

from packages.core.config.settings import Settings

SPARSE_FIELDS = frozenset({"sparse_model", "sparse_mode", "bm25_k1", "bm25_b", "bm25_avgdl"})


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


@dataclass(frozen=True)
class SparseProfile:
    model_name: str
    bm25: BM25 | None

    @classmethod
    def from_settings(cls, settings: Settings) -> "SparseProfile":
        provider = getattr(settings, "knowledge_embedding_provider", "local") or "local"
        model = settings.knowledge_embedding_model if provider == "local" else "BAAI/bge-m3"
        mode = getattr(settings, "knowledge_sparse_mode", "log_tf")
        if mode == "log_tf":
            return cls(model, None)
        if mode != "bm25":
            raise ValueError("Unsupported knowledge_sparse_mode")
        return cls(
            model,
            BM25(
                float(settings.knowledge_bm25_k1),
                float(settings.knowledge_bm25_b),
                float(settings.knowledge_bm25_avgdl),
            ),
        )

    def projection(self) -> dict[str, str | float]:
        values: dict[str, str | float] = {
            "sparse_model": self.model_name,
            "sparse_mode": "bm25" if self.bm25 else "log_tf",
        }
        if self.bm25:
            values.update({f"bm25_{key}": value for key, value in asdict(self.bm25).items()})
        return values
