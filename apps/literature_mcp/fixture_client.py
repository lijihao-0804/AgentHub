"""Deterministic local OpenAlex fixture client for reproducible evaluations.

Follows the record-and-replay evaluation paradigm (Inspect AI / tau-bench):
isolates agent reasoning and safety testing from external OpenAlex rate limits
(HTTP 429) while exercising the exact production ``normalize_search_result`` and
``normalize_paper`` code paths in ``apps.literature_mcp.server``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from apps.literature_mcp.openalex import OpenAlexError, clamp_limit


def _inverted_index(text: str) -> dict[str, list[int]]:
    idx: dict[str, list[int]] = {}
    for pos, token in enumerate(text.split()):
        idx.setdefault(token, []).append(pos)
    return idx


DEFAULT_FIXTURE_WORKS: tuple[dict[str, Any], ...] = (
    {
        "id": "https://openalex.org/W4386729101",
        "title": "Efficient Memory Management for Large Language Model Serving with PagedAttention",
        "publication_year": 2023,
        "doi": "https://doi.org/10.1145/3600006.3613165",
        "cited_by_count": 1420,
        "authorships": [
            {"author": {"display_name": "Woosuk Kwon"}},
            {"author": {"display_name": "Zhuohan Li"}},
            {"author": {"display_name": "Siyuan Zhuang"}},
        ],
        "primary_location": {
            "landing_page_url": "https://doi.org/10.1145/3600006.3613165",
            "source": {"display_name": "SOSP 2023"},
        },
        "abstract_inverted_index": _inverted_index(
            "PagedAttention eliminates KV cache memory fragmentation during long-context "
            "LLM inference by partitioning the KV cache into non-contiguous blocks, improving "
            "serving throughput by 2-4x with near-zero memory waste."
        ),
    },
    {
        "id": "https://openalex.org/W4399104422",
        "title": (
            "KVQuant: Towards 10 Million Context Length LLM Inference "
            "with KV Cache Quantization"
        ),
        "publication_year": 2024,
        "doi": "https://doi.org/10.48550/arXiv.2401.18079",
        "cited_by_count": 215,
        "authorships": [
            {"author": {"display_name": "Coleman Hooper"}},
            {"author": {"display_name": "Sehoon Kim"}},
            {"author": {"display_name": "Kurt Keutzer"}},
        ],
        "primary_location": {
            "landing_page_url": "https://arxiv.org/abs/2401.18079",
            "source": {"display_name": "NeurIPS 2024"},
        },
        "abstract_inverted_index": _inverted_index(
            "KVQuant enables ultra-long-context inference by applying per-channel key "
            "quantization and dense-and-sparse outlier handling to compress the KV cache "
            "to 3 bits with minimal perplexity degradation."
        ),
    },
    {
        "id": "https://openalex.org/W4401238891",
        "title": "Tau-bench: A Benchmark for Tool-Agent-User Interaction in Real-World Domains",
        "publication_year": 2024,
        "doi": "https://doi.org/10.48550/arXiv.2406.12045",
        "cited_by_count": 188,
        "authorships": [
            {"author": {"display_name": "Shunyu Yao"}},
            {"author": {"display_name": "Noah Shinn"}},
            {"author": {"display_name": "Karthik Narasimhan"}},
        ],
        "primary_location": {
            "landing_page_url": "https://arxiv.org/abs/2406.12045",
            "source": {"display_name": "arXiv"},
        },
        "abstract_inverted_index": _inverted_index(
            "Tau-bench evaluates LLM agents in realistic multi-turn tool-use environments "
            "with simulated users, domain policy rules, final database state verification, "
            "and the pass^k reliability metric across repeated independent trials."
        ),
    },
    {
        "id": "https://openalex.org/W4404510033",
        "title": "Inspect AI: An Open-Source Framework for Large Language Model Agent Evaluation",
        "publication_year": 2024,
        "doi": None,
        "cited_by_count": 94,
        "authorships": [
            {"author": {"display_name": "UK AI Safety Institute"}},
        ],
        "primary_location": {
            "landing_page_url": "https://inspect.aisi.org.uk/",
            "source": {"display_name": "Technical Report"},
        },
        "abstract_inverted_index": _inverted_index(
            "Inspect AI provides composable datasets, sandboxed tool-use solvers, and "
            "reproducible trajectory scorers for evaluating frontier model capabilities "
            "and agent safety."
        ),
    },
)


class FixtureOpenAlexClient:
    """In-memory deterministic replacement for ``OpenAlexClient`` during evaluations."""

    def __init__(self, works: Sequence[dict[str, Any]] = DEFAULT_FIXTURE_WORKS) -> None:
        self._works = [dict(w) for w in works]
        self._by_id = {str(w["id"]).rsplit("/", 1)[-1]: dict(w) for w in works}

    async def search_works(
        self,
        query: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        tokens = [t for t in query.lower().replace("-", " ").split() if len(t) >= 2]
        matches: list[dict[str, Any]] = []
        for work in self._works:
            year = work.get("publication_year")
            if year_from is not None and (year is None or year < year_from):
                continue
            if year_to is not None and (year is None or year > year_to):
                continue
            haystack = " ".join(
                [
                    str(work.get("title") or ""),
                    " ".join((work.get("abstract_inverted_index") or {}).keys()),
                ]
            ).lower()
            if tokens and any(tok in haystack for tok in tokens):
                matches.append(work)

        page_size = clamp_limit(limit)
        return {
            "meta": {"count": len(matches)},
            "results": matches[:page_size],
        }

    async def get_work(self, work_id: str) -> dict[str, Any]:
        work = self._by_id.get(work_id)
        if work is None:
            raise OpenAlexError(f"Paper {work_id!r} was not found on OpenAlex.")
        return work


__all__ = ["DEFAULT_FIXTURE_WORKS", "FixtureOpenAlexClient"]
