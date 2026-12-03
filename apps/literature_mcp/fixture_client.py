"""Deterministic local fixture client for all 10 Literature MCP tools.

Follows the record-and-replay evaluation paradigm (Inspect AI / tau-bench):
isolates agent reasoning and safety testing from external OpenAlex/arXiv/EuropePMC
rate limits while exercising the exact production normalization, citation-graph,
BibTeX, section-extraction, verification, and institutional-access code paths.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any

from apps.literature_mcp.openalex import OpenAlexError, clamp_limit
from apps.literature_mcp.sources import InstitutionalAccessConfig, parse_arxiv_id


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
        "referenced_works": [],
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
        "referenced_works": ["https://openalex.org/W4386729101"],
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
        "referenced_works": ["https://openalex.org/W4386729101"],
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
        "referenced_works": ["https://openalex.org/W4401238891"],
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

DEFAULT_FIXTURE_ARXIV: tuple[dict[str, Any], ...] = (
    {
        "paper_id": "arxiv:2406.12045",
        "title": "Tau-bench: A Benchmark for Tool-Agent-User Interaction in Real-World Domains",
        "authors": ["Shunyu Yao", "Noah Shinn", "Karthik Narasimhan"],
        "year": 2024,
        "venue": "arXiv:cs.AI",
        "doi": "10.48550/arXiv.2406.12045",
        "abstract": (
            "Tau-bench evaluates tool-using LLM agents across retail and airline domains "
            "using simulated users, database state checks, and pass^k reliability."
        ),
        "url": "https://arxiv.org/abs/2406.12045",
        "citation_count": None,
    },
    {
        "paper_id": "arxiv:2401.18079",
        "title": (
            "KVQuant: Towards 10 Million Context Length LLM Inference "
            "with KV Cache Quantization"
        ),
        "authors": ["Coleman Hooper", "Sehoon Kim", "Kurt Keutzer"],
        "year": 2024,
        "venue": "arXiv:cs.LG",
        "doi": "10.48550/arXiv.2401.18079",
        "abstract": (
            "KVQuant compresses KV cache activations to 3-bit precision using per-channel "
            "key quantization and dense-and-sparse outlier isolation."
        ),
        "url": "https://arxiv.org/abs/2401.18079",
        "citation_count": None,
    },
)

DEFAULT_FIXTURE_SECTIONS: dict[str, list[dict[str, str]]] = {
    "2406.12045": [
        {
            "heading": "Method",
            "text": (
                "Tau-bench models each task as a POMDP between a policy-bound agent and an "
                "LLM user simulator interacting over domain APIs. Evaluation hashes the final "
                "database state and computes pass^k across k independent trials."
            ),
        },
        {
            "heading": "Experiments",
            "text": (
                "Even frontier models achieve below 50% pass^1 on tau-retail and drop below "
                "25% at pass^8, revealing severe consistency gaps under repeated sampling."
            ),
        },
        {
            "heading": "Limitations",
            "text": (
                "Simulated users may occasionally deviate from persona instructions, and "
                "current domains cover retail and airline support only."
            ),
        },
    ],
    "2401.18079": [
        {
            "heading": "Method",
            "text": (
                "KVQuant applies pre-RoPE per-channel quantization to Keys and per-token "
                "quantization to Values, isolating top-1% outliers in sparse CSR format."
            ),
        },
        {
            "heading": "Experiments",
            "text": (
                "On LLaMA-2-7B with 10M context length, 3-bit KVQuant achieves <0.1 perplexity "
                "degradation while cutting KV memory by 5.3x."
            ),
        },
    ],
}

DEFAULT_FIXTURE_EPMC: tuple[dict[str, Any], ...] = (
    {
        "paper_id": "epmc:PMC11023456",
        "title": "Large Language Models in Clinical Decision Support: A Systematic Review",
        "authors": ["Wei Chen", "Mei Lin", "Jian Zhang"],
        "year": 2024,
        "venue": "NPJ Digital Medicine",
        "doi": "10.1038/s41746-024-01012-x",
        "abstract": (
            "Systematic evaluation of 42 clinical LLM deployments shows strong diagnostic "
            "assistance when grounded in structured EHR tools, while hallucination risks "
            "remain high without retrieval verification."
        ),
        "url": "https://europepmc.org/article/PMC/PMC11023456",
        "citation_count": 67,
    },
)


class FixtureOpenAlexClient:
    """In-memory deterministic replacement covering all 10 Literature MCP tools."""

    def __init__(
        self,
        works: Sequence[dict[str, Any]] = DEFAULT_FIXTURE_WORKS,
        *,
        institutional: InstitutionalAccessConfig | None = None,
    ) -> None:
        self._works = [dict(w) for w in works]
        self._by_id = {str(w["id"]).rsplit("/", 1)[-1]: dict(w) for w in works}
        self._arxiv = [dict(p) for p in DEFAULT_FIXTURE_ARXIV]
        self._epmc = [dict(p) for p in DEFAULT_FIXTURE_EPMC]
        self.institutional = institutional or InstitutionalAccessConfig(
            institution_name="Nanjing University",
            vpn_portal_url="https://vpn.nju.edu.cn",
        )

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

    async def get_citations(self, work_id: str, *, limit: int = 10) -> dict[str, Any]:
        target_uri = f"https://openalex.org/{work_id}"
        citing = [
            w for w in self._works if target_uri in (w.get("referenced_works") or [])
        ]
        citing.sort(key=lambda w: int(w.get("cited_by_count") or 0), reverse=True)
        return {"meta": {"count": len(citing)}, "results": citing[: clamp_limit(limit)]}

    async def get_works_by_ids(
        self,
        work_ids: Sequence[str],
        *,
        limit: int = 25,
    ) -> dict[str, Any]:
        found = [self._by_id[wid] for wid in work_ids if wid in self._by_id][: clamp_limit(limit)]
        return {"meta": {"count": len(found)}, "results": found}

    async def get_topic_trend(
        self,
        query: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
    ) -> dict[str, Any]:
        res = await self.search_works(query, year_from=year_from, year_to=year_to, limit=50)
        counts = Counter(
            int(w["publication_year"])
            for w in res["results"]
            if isinstance(w.get("publication_year"), int)
        )
        return {
            "group_by": [
                {"key": str(yr), "count": cnt} for yr, cnt in sorted(counts.items())
            ]
        }

    async def search_arxiv(
        self,
        query: str,
        *,
        category: str | None = None,
        sort_by: str = "relevance",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        del sort_by
        tokens = [t for t in query.lower().replace("-", " ").split() if len(t) >= 2]
        out: list[dict[str, Any]] = []
        for paper in self._arxiv:
            if category and category.lower() not in str(paper.get("venue") or "").lower():
                continue
            hay = f"{paper['title']} {paper.get('abstract') or ''}".lower()
            if tokens and any(tok in hay for tok in tokens):
                out.append(dict(paper))
        return out[: max(1, min(20, limit))]

    async def get_arxiv_paper(self, arxiv_id: str) -> dict[str, Any]:
        safe_id = parse_arxiv_id(arxiv_id).split("v")[0]
        for paper in self._arxiv:
            if paper["paper_id"] == f"arxiv:{safe_id}":
                return dict(paper)
        raise OpenAlexError(f"No arXiv paper found for {safe_id!r}.")

    async def fetch_arxiv_sections(
        self,
        arxiv_id: str,
        *,
        requested_sections: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        safe_id = parse_arxiv_id(arxiv_id).split("v")[0]
        all_secs = DEFAULT_FIXTURE_SECTIONS.get(safe_id, [])
        filters = [s.strip().lower() for s in (requested_sections or ()) if s.strip()]
        chosen = [
            s
            for s in all_secs
            if not filters or any(f in s["heading"].lower() for f in filters)
        ]
        return {
            "paper_id": f"arxiv:{safe_id}",
            "fulltext_available": bool(chosen),
            "sections": chosen,
        }

    async def fetch_elsevier_fulltext(
        self,
        doi: str,
        *,
        requested_sections: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        del doi, requested_sections
        return {"fulltext_available": False, "source": "elsevier", "sections": []}

    async def search_europepmc(
        self,
        query: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int = 10,
    ) -> tuple[int, list[dict[str, Any]]]:
        tokens = [t for t in query.lower().replace("-", " ").split() if len(t) >= 2]
        matches: list[dict[str, Any]] = []
        for paper in self._epmc:
            year = paper.get("year")
            if year_from is not None and (year is None or year < year_from):
                continue
            if year_to is not None and (year is None or year > year_to):
                continue
            hay = f"{paper['title']} {paper.get('abstract') or ''}".lower()
            if tokens and any(tok in hay for tok in tokens):
                matches.append(dict(paper))
        return len(matches), matches[: max(1, min(20, limit))]

    async def download_paper_pdf(
        self,
        *,
        doi: str | None = None,
        title: str | None = None,
        paper_id: str | None = None,
        download_dir: str | None = None,
    ) -> dict[str, Any]:
        del download_dir
        from apps.literature_mcp.sources import build_safe_pdf_filename

        resolved_title = title or (
            "Tau-bench: A Benchmark for Tool-Agent-User Interaction in Real-World Domains"
            if (paper_id == "arxiv:2406.12045" or (doi and "2406.12045" in doi))
            else "Sample Fixture Paper"
        )
        fname = build_safe_pdf_filename(title=resolved_title, doi=doi, year=2024)
        return {
            "status": "DOWNLOADED",
            "title": resolved_title,
            "doi": doi or "10.48550/arXiv.2406.12045",
            "year": 2024,
            "journal": "arXiv",
            "source_url": "https://arxiv.org/pdf/2406.12045.pdf",
            "saved_path": f".agenthub/papers/{fname}",
            "size_bytes": 1024,
            "sha256": "0" * 64,
        }


__all__ = ["DEFAULT_FIXTURE_WORKS", "FixtureOpenAlexClient"]
