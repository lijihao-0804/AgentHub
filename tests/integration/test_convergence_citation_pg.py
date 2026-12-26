"""Isolated, already migrated PostgreSQL. Vector search and generation stay synthetic."""

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.citation_qa import CitationQaService
from tests.integration.test_m3e_citation_qa import _seed
from tests.integration.test_thread_history_m3 import TEST_DATABASE_URL, db_factory
from tests.unit.test_convergence_citation_counts import CountsSink
from tests.unit.test_knowledge_m3e_citation_qa import (
    _context,
    _FakeModelGateway,
    _FakeSession,
    _resolve_plan,
    _service,
)

__all__ = ["db_factory"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_only_snapshot_hydrated_candidates_reach_prompt_and_counts(db_factory):
    _, workspace, kb, snapshot, local = await _seed(db_factory)
    _, _, other_kb, other_snapshot, foreign = await _seed(db_factory)
    # The index returns the foreign hit first. Only the real SQL joins decide scope.
    index_data = _FakeSession()
    index_data.workspace_id = workspace
    index_data.chunks = [foreign, local]
    gateway = _FakeModelGateway()
    sink = CountsSink()
    service = CitationQaService(
        session_factory=db_factory,
        retrieval_components=_service(index_data, gateway).retrieval_components,
        model_gateway=gateway,
        model_plan_resolver=_resolve_plan,
        max_evidence_chars=1000,
        trace_sink=sink,
    )
    context = _context(index_data)

    async def ask(base_id, snapshot_id):
        return await service.answer(
            context=context,
            knowledge_base_id=base_id,
            knowledge_snapshot_id=snapshot_id,
            model_profile_id=uuid4(),
            query="alpha",
        )

    for base_id in (kb, other_kb):
        with pytest.raises(AgentHubError) as error:
            await ask(base_id, other_snapshot)
        assert error.value.code == "SNAPSHOT_NOT_FOUND"
    assert not gateway.requests and not sink.events

    result = await ask(kb, snapshot)
    assert len(result.retrieval_trace.fusion.results) == 2
    counts = result.evidence_counts
    assert counts.candidate_count == counts.in_model_count == counts.citation_count == 1
    assert result.citations[0].chunk_id == local.chunk_id
    assert len(gateway.requests) == len(sink.events) == 1
    prompt = gateway.requests[0].messages[1].content
    assert str(local.document_id) in prompt and str(foreign.document_id) not in prompt
    assert sink.events[0]["candidate_count"] == 1
