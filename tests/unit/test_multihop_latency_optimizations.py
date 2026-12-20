"""Pure production unit tests for adapter pooling, concurrent rerank, and latency hiding."""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import httpx
import pytest

from packages.knowledge.adapters.api_embeddings import OpenAICompatibleDenseEmbedder
from packages.knowledge.adapters.api_reranker import OpenAICompatibleReranker
from packages.knowledge.contracts import RerankCandidate, RetrievedEvidence
from packages.knowledge.multihop_strategies import (
    Tier3SemanticRouter,
    parallel_route_and_retrieve,
    parse_tier3_route,
    round_robin_rerank,
)


def _evidence(idx: int) -> RetrievedEvidence:
    return RetrievedEvidence(
        document_id=str(uuid4()),
        document_revision_id=str(uuid4()),
        chunk_id=str(uuid4()),
        source=f"Doc {idx}",
        locator={"chunk_index": idx},
        text=f"Evidence body {idx}",
        retrieval_score=1.0 / (idx + 1),
        rerank_score=0.5,
        metadata={},
    )


def test_api_reranker_and_embedder_reuse_owned_client_and_respect_injected_client() -> None:
    def rerank_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.9},
                    {"index": 1, "relevance_score": 0.2},
                ]
            },
        )

    injected = httpx.Client(transport=httpx.MockTransport(rerank_handler))
    with OpenAICompatibleReranker(
        base_url="https://example.test/v1", api_key="k", model_name="m", client=injected
    ) as rr:
        scores = rr.rerank("q", (RerankCandidate(uuid4(), "a"), RerankCandidate(uuid4(), "b")))
        assert scores == (0.9, 0.2)
    # Injected client must NOT be closed by adapter context exit
    assert not injected.is_closed
    injected.close()

    # Owned client IS created once, reused across calls, and closed on exit
    owned_rr = OpenAICompatibleReranker(
        base_url="https://example.test/v1", api_key="k", model_name="m"
    )
    client_ref = owned_rr._client
    assert not client_ref.is_closed
    owned_rr.close()
    assert client_ref.is_closed

    owned_emb = OpenAICompatibleDenseEmbedder(
        base_url="https://example.test/v1", api_key="k", model_name="m", expected_dimension=4
    )
    emb_client_ref = owned_emb._client
    assert not emb_client_ref.is_closed
    with owned_emb:
        pass
    assert emb_client_ref.is_closed


def test_round_robin_rerank_concurrent_matches_serial_byte_for_byte_with_ties() -> None:
    pool = tuple(_evidence(i) for i in range(8))
    questions = ("subq-0", "subq-1", "subq-2", "subq-3")

    # Deliberately include ties and reverse sleep delays so subq-3 finishes before subq-0
    score_table = {
        "subq-0": (0.8, 0.8, 0.5, 0.5, 0.1, 0.1, 0.1, 0.1),
        "subq-1": (0.2, 0.9, 0.9, 0.4, 0.4, 0.1, 0.1, 0.1),
        "subq-2": (0.1, 0.1, 0.7, 0.7, 0.7, 0.2, 0.1, 0.1),
        "subq-3": (0.1, 0.1, 0.1, 0.1, 0.95, 0.95, 0.95, 0.0),
    }
    delays = {"subq-0": 0.04, "subq-1": 0.03, "subq-2": 0.02, "subq-3": 0.005}

    class _FakeReranker:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0
            self.lock = threading.Lock()

        def rerank(self, query: str, candidates: tuple[RerankCandidate, ...]) -> tuple[float, ...]:
            assert len(candidates) == len(pool)
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(delays[query])
                return score_table[query]
            finally:
                with self.lock:
                    self.active -= 1

    serial = round_robin_rerank(_FakeReranker(), questions, pool, limit=5, max_workers=1)
    conc_rr = _FakeReranker()
    concurrent = round_robin_rerank(conc_rr, questions, pool, limit=5, max_workers=4)

    assert concurrent == serial
    assert [x.chunk_id for x in concurrent] == [x.chunk_id for x in serial]
    assert conc_rr.max_active >= 2


def test_round_robin_rerank_propagates_subquestion_exception() -> None:
    pool = tuple(_evidence(i) for i in range(4))

    class _FailingReranker:
        def rerank(self, query: str, candidates: tuple[RerankCandidate, ...]) -> tuple[float, ...]:
            if query == "bad-q":
                raise RuntimeError("rerank boom")
            return (0.9, 0.8, 0.7, 0.6)

    with pytest.raises(RuntimeError, match="rerank boom"):
        round_robin_rerank(_FailingReranker(), ("good-q", "bad-q", "good-q2"), pool, limit=3)


def test_parallel_route_and_retrieve_hides_latency_and_propagates_errors() -> None:
    router = Tier3SemanticRouter(lambda _msgs: (time.sleep(0.05), "3")[1])

    def retrieve(_q: str) -> str:
        time.sleep(0.05)
        return "retrieved-top5"

    t0 = time.perf_counter()
    decision, retrieved = parallel_route_and_retrieve(
        "Which director was born earlier?",
        route_fn=router.route,
        retrieve_fn=retrieve,
    )
    elapsed = time.perf_counter() - t0
    assert decision.tier == 3 and decision.arm == "R6b"
    assert retrieved == "retrieved-top5"
    # Concurrent execution takes ~50ms rather than ~100ms serial
    assert elapsed < 0.09
    assert parse_tier3_route("Tier 1") == 1
    assert parse_tier3_route(None) == 2

    with pytest.raises(ValueError, match="route failure"):
        parallel_route_and_retrieve(
            "q",
            route_fn=lambda _q: (_ for _ in ()).throw(ValueError("route failure")),
            retrieve_fn=lambda _q: "ok",
        )
