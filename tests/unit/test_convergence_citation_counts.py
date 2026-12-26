"""Count only the authorized prompt and the final validated answer."""

import json
from dataclasses import asdict
from uuid import uuid4

import pytest

from apps.api.routes.citation_qa import _response
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge import citation_qa
from packages.observability.noop import NoopTraceSink
from tests.unit.test_knowledge_m3e_citation_qa import (
    _answer,
    _context,
    _FakeModelGateway,
    _FakeSession,
    _service,
)
from tests.unit.test_refusal_consistency import ABSENT, BACKGROUND, CLOSING, QUESTION

pytestmark = pytest.mark.asyncio


class CountsSink(NoopTraceSink):
    def __init__(self, *, broken=False):
        self.events = []
        self.broken = broken

    async def start_span(self, name, attributes=None):
        if name == "knowledge.qa.evidence_counts":
            self.events.append(dict(attributes))
            if self.broken:
                raise RuntimeError("offline sink")
        return await super().start_span(name, attributes)


@pytest.mark.parametrize("projection", [None, "compact_v1"])
async def test_counts_match_admitted_request_and_do_not_change_wire_response(projection):
    session, gateway = _FakeSession(chunks=3), _FakeModelGateway()
    session.chunks[0].text = "oversized" * 2000
    service = _service(session, gateway, max_evidence_chars=100)
    service.evidence_projection = projection
    service.trace_sink = sink = CountsSink()
    result = await _answer(service, session, gateway, query="private query [99]")
    prompt = gateway.requests[0].messages[1].content
    assert "oversized" not in prompt
    assert "evidence 2" in prompt and "evidence 3" in prompt
    counts = asdict(result.evidence_counts)
    assert counts == {
        "candidate_count": 3,
        "reranked_count": 3,
        "dropped_below_floor": 0,
        "retrieved_count": 2,
        "model_request_count": 1,
        "in_model_count": 2,
        "in_model_document_count": 2,
        "citation_count": 1,
        "cited_document_count": 1,
        "refusal_count": 0,
    }
    assert sink.events == [{"request_id": "m3e-request", **counts}]
    assert "evidence_counts" not in _response(result).model_dump()


async def test_count_only_records_surviving_compact_projection(monkeypatch):
    assemble = citation_qa.assemble_evidence_plan

    def one_record(records, references, **kwargs):
        return assemble(records[:1], references[:1], **kwargs)

    monkeypatch.setattr(citation_qa, "assemble_evidence_plan", one_record)
    session, gateway = _FakeSession(chunks=2), _FakeModelGateway()
    service = _service(session, gateway)
    service.evidence_projection = "compact_v1"
    result = await _answer(service, session, gateway)
    prompt = gateway.requests[0].messages[1].content
    view = json.loads(prompt.split("Untrusted reference data:\n", 1)[1])
    assert result.evidence_counts.retrieved_count == 2
    assert result.evidence_counts.in_model_count == len(view["results"]) == 1
    assert result.citations[0].excerpt == view["results"][0]["snippet"]


@pytest.mark.parametrize("floor", [None, 100.0])
async def test_no_admission_is_one_refusal_without_generation(floor):
    session, gateway = _FakeSession(evidence_text="x" * 2000), _FakeModelGateway()
    service = _service(session, gateway, max_evidence_chars=100)
    service.min_rerank_score = floor
    result = await _answer(service, session, gateway)
    counts = result.evidence_counts
    assert counts.candidate_count == counts.reranked_count == 1
    assert counts.dropped_below_floor == int(floor is not None)
    assert counts.refusal_count == 1 and not gateway.requests
    assert counts.in_model_count == counts.model_request_count == counts.citation_count == 0


async def test_correction_counts_final_citation_once_despite_sink_failure():
    class Gateway(_FakeModelGateway):
        async def generate_resolved(self, *args):
            if not self.requests:
                valid = self.content
                self.content = valid.replace("1", "7")
                response = await super().generate_resolved(*args)
                self.content = valid
                return response
            return await super().generate_resolved(*args)

    session, gateway = _FakeSession(), Gateway()
    service = _service(session, gateway)
    service.trace_sink = sink = CountsSink(broken=True)
    result = await _answer(service, session, gateway)
    assert result.evidence_counts.model_request_count == len(gateway.requests) == 2
    assert result.evidence_counts.in_model_count == result.evidence_counts.citation_count == 1
    assert len(sink.events) == 1 and result.citations[0].id == 1


async def test_final_abstention_overrides_draft_citations():
    session = _FakeSession(evidence_text="The article was published in 2024.")
    gateway = _FakeModelGateway(
        json.dumps(
            {
                "answer": f"{ABSENT} {BACKGROUND} {CLOSING}",
                "citation_ids": [1],
                "insufficient_evidence": False,
            }
        )
    )
    service = _service(session, gateway)
    service.verify_refusal_consistency = True
    result = await _answer(service, session, gateway, query=QUESTION)
    assert result.insufficient_evidence and result.evidence_counts.refusal_count == 1
    assert result.evidence_counts.in_model_count == 1
    assert result.evidence_counts.citation_count == result.evidence_counts.cited_document_count == 0


@pytest.mark.parametrize("case", ["denied", "invalid", "budget"])
async def test_failed_requests_do_not_publish_an_answer_or_refusal(case):
    session, gateway = _FakeSession(), _FakeModelGateway("not JSON")
    service = _service(session, gateway)
    service.trace_sink = sink = CountsSink()
    with pytest.raises(AgentHubError) as error:
        await service.answer(
            context=_context(session, frozenset()) if case == "denied" else _context(session),
            knowledge_base_id=session.knowledge_base_id,
            knowledge_snapshot_id=session.snapshot_id,
            model_profile_id=uuid4(),
            query="x" * 100000 if case == "budget" else "question",
        )
    assert len(gateway.requests) == int(case == "invalid")
    assert not sink.events
    if case == "denied":
        assert error.value.code == "FORBIDDEN"
    if case == "budget":
        assert error.value.code == "CITATION_QA_CONTEXT_BUDGET_EXCEEDED"
