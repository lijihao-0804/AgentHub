"""Frozen, opt-in retrieval policies. Operates only on authorized candidates."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
from collections.abc import Callable, Coroutine, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
from time import perf_counter
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.contracts import RerankCandidate, Reranker, RetrievedEvidence

MULTIHOP_SELECTORS = frozenset({"adaptive_complementary", "per_hop_rerank", "anchored_per_hop"})
MODEL_EVIDENCE_SELECTORS = MULTIHOP_SELECTORS | {"complementary_v1", "tier3_adaptive"}
_WORDS = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    (
        "a an and are as at be been being but by can could did do does for from had has have "
        "he her here hers him his how i if in into is it its may might must of on or our ours "
        "she should than that the their theirs them then there these they this those through "
        "to us was we were what when where which who whom whose why will with would you your yours"
    ).split()
)
_TIER_TO_ARM: dict[int, str] = {1: "R1", 2: "R3", 3: "R6b"}
_TIER_RESPONSE = re.compile(r"(?:Tier\s+)?([123])", re.IGNORECASE)


def retrieval_features(question: str, ranked: Sequence[RetrievedEvidence]) -> tuple[float, ...]:
    scores = [item.rerank_score for item in ranked[:12]]
    if len(scores) < 12 or any(score is None or not math.isfinite(score) for score in scores):
        raise ValueError("adaptive routing requires twelve finite rerank scores")
    top = ranked[:5]
    tokens = [_WORDS.findall(item.text.casefold()) for item in top]
    terms = {
        term
        for term in _WORDS.findall(question.casefold())
        if term not in _STOP and (len(term) > 1 or term.isdigit())
    }
    visible = set().union(*map(set, tokens))
    bigrams = [set(zip(words, words[1:], strict=False)) for words in tokens]
    overlaps = [len(a & b) / len(a | b) if a or b else 0.0 for a, b in combinations(bigrams, 2)]
    return (
        sum(scores[:5]) / 5,
        len({item.document_id for item in top}),
        scores[0] - scores[4],
        scores[4] - scores[11],
        len(terms & visible) / len(terms) if terms else 0.0,
        sum(overlaps) / len(overlaps),
    )


def should_select(question: str, ranked: Sequence[RetrievedEvidence]) -> bool:
    """Apply the fixed R4.1 rule calibrated against Qwen3-Reranker-0.6B scores."""
    similarity, docs, gap_1_5, gap_5_12, coverage, duplication = retrieval_features(
        question, ranked
    )
    conditions = (
        (similarity <= 0.8734375000000001, 0.023493230435284063),
        (docs <= 4.5, 0.015524951047340863),
        (gap_1_5 >= 8.12109375, 0.026519856873826964),
        (gap_5_12 <= 3.29296875, 0.04768845999263749),
        (coverage >= 0.4083333333333333, 0.0063567611884217945),
        (duplication <= 0.0884951790454015, 0.010465095287502904),
    )
    return sum(weight for matched, weight in conditions if matched) >= 0.08518172086811142


def parse_subquestions(output: str) -> tuple[str, ...]:
    value = json.loads(output)
    if (
        not isinstance(value, list)
        or not 2 <= len(value) <= 4
        or any(not isinstance(item, str) or not 1 <= len(item.strip()) <= 500 for item in value)
        or len({item.strip().casefold() for item in value}) != len(value)
    ):
        raise ValueError("expected two to four distinct subquestions")
    return tuple(item.strip() for item in value)


def interleave_rankings[T](rankings: Sequence[Iterable[T]]) -> Iterator[T]:
    """Take one local rank per nonempty source, without comparing score scales."""
    active = [iter(rows) for rows in rankings]
    while active:
        remaining = []
        for source in active:
            try:
                row = next(source)
            except StopIteration:
                continue
            yield row
            remaining.append(source)
        active = remaining


def _facets(text: str) -> set[str]:
    """Literal query anchors. Keep Chinese bigrams and exact ASCII identifiers."""
    terms = set(_WORDS.findall(text.casefold())) - _STOP
    for word in re.findall(r"[\u3400-\u9fff]{2,}", text):
        terms.update(word[i : i + 2] for i in range(len(word) - 1))
    return terms


def _anchored_order(
    pool: tuple[RetrievedEvidence, ...],
    winners: Sequence[int],
    limit: int,
    questions: Sequence[str],
) -> tuple[RetrievedEvidence, ...]:
    """Keep the baseline prefix through its last new document or hop winner.

    Only a trailing repeated source can yield a slot. Require agreement on
    an existing anchor and promote at most one winner per unseen document.
    Preserve even intervening repeats so a smaller downstream prefix cannot
    displace a protected item. No comparison across reranker score scales.
    """
    documents = set()
    revisions = set()
    uncovered = set().union(*(_facets(q) for q in questions))
    boundary = 0
    for index, item in enumerate(pool[:limit]):
        # Different chunks of one document can answer independent parts of
        # the question. Never trade away the first support for a facet or
        # revision merely because another chunk has the same document ID.
        revision = item.document_id, item.document_revision_id
        gained = uncovered.intersection(_facets(item.text)) if uncovered else set()
        if revision not in revisions or index in winners or gained:
            boundary = index + 1
        documents.add(item.document_id)
        revisions.add(revision)
        uncovered.difference_update(gained)
    if not any(index < boundary for index in winners):
        return pool[:limit]
    promoted = []
    for index in winners:
        if boundary + len(promoted) >= limit:
            break
        item = pool[index]
        if item.document_id not in documents:
            promoted.append(item)
            documents.add(item.document_id)
    return pool[:boundary] + tuple(promoted) + pool[boundary : limit - len(promoted)]


def round_robin_rerank(
    reranker: Reranker,
    questions: Sequence[str],
    pool: tuple[RetrievedEvidence, ...],
    *,
    limit: int,
    max_workers: int | None = None,
    protect_baseline: bool = False,
) -> tuple[RetrievedEvidence, ...]:
    """Per-hop reranking with bounded concurrency and deterministic round-robin merge.

    Subquestions are scored concurrently (up to ``min(4, len(questions))`` workers)
    and collected strictly in the original ``questions`` order so output is 100%
    identical to serial execution, including exact tie-breaking by pool index.
    With protect_baseline, use only strict hop winners to supplement the
    original ranking instead of interleaving the top three from each hop.
    """
    if not questions or not pool or limit <= 0:
        return ()
    candidates = tuple(RerankCandidate(item.chunk_id, item.text) for item in pool)
    workers = (
        min(4, len(questions))
        if max_workers is None
        else max(1, min(int(max_workers), len(questions)))
    )
    if workers <= 1 or len(questions) == 1:
        raw_scores = [reranker.rerank(question, candidates) for question in questions]
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(reranker.rerank, question, candidates) for question in questions
            ]
            raw_scores = [future.result() for future in futures]

    rankings = []
    winners = []
    for scores in raw_scores:
        if len(scores) != len(pool) or any(not math.isfinite(score) for score in scores):
            raise ValueError("reranker returned invalid scores")
        rankings.append(sorted(range(len(pool)), key=lambda i: (-scores[i], i))[:3])
        if protect_baseline and len(pool) > 1:
            first, second = rankings[-1][:2]
            if scores[first] > scores[second]:
                winners.append(first)
    if protect_baseline:
        return _anchored_order(pool, winners, limit, questions)
    seen: set[int] = set()

    def distinct(ranking):
        # Skip shared hits within this hop's turn, retaining its top-three cap.
        for index in ranking:
            if index not in seen:
                seen.add(index)
                yield index

    selected = []
    for index in interleave_rankings([distinct(ranking) for ranking in rankings]):
        selected.append(pool[index])
        if len(selected) == limit:
            break
    return tuple(selected)


def parse_tier3_route(output: str | None) -> int:
    """Parse a 16-token semantic router response into Tier 1, 2, or 3 (fallback 2)."""
    if not isinstance(output, str):
        return 2
    match = _TIER_RESPONSE.fullmatch(output.strip())
    return int(match.group(1)) if match else 2


@dataclass(frozen=True, slots=True)
class Tier3RouteDecision:
    tier: int
    arm: str
    raw_output: str
    latency_ms: float

    @property
    def defaulted(self) -> bool:
        return _TIER_RESPONSE.fullmatch(self.raw_output.strip()) is None


class Tier3SemanticRouter:
    """Opt-in lightweight semantic complexity router (zero benchmark dependencies)."""

    SYSTEM_PROMPT = (
        "You are a fast retrieval-tier router. Given a question, decide the minimum retrieval "
        "tier needed to answer accurately:\n"
        "- 1: Direct single-hop or simple lookup.\n"
        "- 2: Moderate multi-fact question needing LLM passage selection.\n"
        "- 3: Complex multi-entity bridge or comparison needing decomposition + multi-hop.\n"
        "Reply with ONLY a single digit: 1, 2, or 3."
    )

    def __init__(self, complete_fn: Callable[[list[dict[str, str]]], str]) -> None:
        self._complete_fn = complete_fn

    @classmethod
    def messages(cls, question: str) -> list[dict[str, str]]:
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question must be a non-empty string")
        return [
            {"role": "system", "content": cls.SYSTEM_PROMPT},
            {"role": "user", "content": f"Question: {question.strip()}"},
        ]

    def route(self, question: str) -> Tier3RouteDecision:
        messages = self.messages(question)
        started = perf_counter()
        raw = self._complete_fn(messages)
        return self.decision(raw, started)

    @staticmethod
    def decision(raw: str, started: float) -> Tier3RouteDecision:
        elapsed_ms = (perf_counter() - started) * 1000.0
        tier = parse_tier3_route(raw)
        return Tier3RouteDecision(
            tier=tier,
            arm=_TIER_TO_ARM[tier],
            raw_output=raw if isinstance(raw, str) else "",
            latency_ms=elapsed_ms,
        )


async def gather_scoped[T](*calls: Coroutine[Any, Any, T]) -> tuple[T, ...]:
    """Cancel and drain siblings on failure, including child or caller cancellation."""
    tasks = [asyncio.create_task(call) for call in calls]
    try:
        return tuple(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def parallel_route_and_retrieve[TRoute, TRetrieve](
    question: str,
    *,
    route_fn: Callable[[str], TRoute],
    retrieve_fn: Callable[[str], TRetrieve],
) -> tuple[TRoute, TRetrieve] | Coroutine[Any, Any, tuple[Any, ...]]:
    """Run semantic routing and initial retrieval/rerank concurrently to hide routing latency."""
    # Native async dispatch preserves the deadline, usage ledger and cancellation scope.
    if inspect.iscoroutinefunction(route_fn) and inspect.iscoroutinefunction(retrieve_fn):
        return gather_scoped(route_fn(question), retrieve_fn(question))
    with ThreadPoolExecutor(max_workers=2) as executor:
        route_future = executor.submit(route_fn, question)
        retrieve_future = executor.submit(retrieve_fn, question)
        return route_future.result(), retrieve_future.result()


def context_receipt(records: Sequence[dict]) -> dict:
    """Hash the exact ordered tool context records without persisting plaintext in a trace."""
    return {
        "selected_passages": [
            {
                "chunk_id": row["chunk_id"],
                "body_sha256": sha256(row["snippet"].encode()).hexdigest(),
            }
            for row in records
        ],
        "final_prompt_context_hash": canonical_json_hash(list(records)),
    }


__all__ = [
    "MODEL_EVIDENCE_SELECTORS",
    "MULTIHOP_SELECTORS",
    "Tier3RouteDecision",
    "Tier3SemanticRouter",
    "context_receipt",
    "gather_scoped",
    "interleave_rankings",
    "parallel_route_and_retrieve",
    "parse_subquestions",
    "parse_tier3_route",
    "retrieval_features",
    "round_robin_rerank",
    "should_select",
]
