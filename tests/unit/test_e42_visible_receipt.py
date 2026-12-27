"""Synthetic model requests only. Exercise the graph, internal writer and public projection."""

import json
import re
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from packages.agent_runtime import runtime_graph_inference
from packages.agent_runtime.evaluation_evidence import binding_key, chunk_key, visible_receipt
from packages.agent_runtime.models import RunStep
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.agent_runtime.runtime_service import AgentRunService
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.observability.runs import safe_step_metadata
from tests.unit.test_ce02_context_overflow import _fixture

KEY = "evaluation_visible_evidence"
KB, SNAP, REV = "private-base", "private-snapshot", "private-revision"
SCOPE = dict(workspace_id=uuid4(), run_id=uuid4())


def _view(*chunks, prefix="R1E", name="search_knowledge", origin=None):
    refs = [
        dict(knowledge_base_id=KB, snapshot_id=SNAP, document_revision_id=REV, chunk_id=c)
        for c in chunks
    ]
    records = [dict(ref, snippet="private text " + ref["chunk_id"]) for ref in refs]
    for record in records:
        if origin:
            record["origin"] = origin
        if origin == "WIKI_DERIVED":
            record["wiki_page_id"] = "private-page"
    plan = assemble_evidence_plan(records, refs, budget=8000, estimator=len, citation_prefix=prefix)
    assert plan is not None
    return ModelMessage(
        role="tool", name=name, tool_call_id=prefix, content=json.dumps(plan.payload)
    ), plan.registry


def test_only_admitted_raw_records_are_counted_once_in_message_order():
    first, left = _view("b", "a", "dropped")
    second, right = _view("b", "c", prefix="R2E", name="query_wiki", origin="RAW")
    payload = json.loads(first.content)
    payload["results"].pop()
    payload["truncated"] = True
    first = replace(first, content=json.dumps(payload))
    messages = [
        ModelMessage(role="user", content=second.content),
        first,
        ModelMessage(role="assistant", content="I cited [R1E3]"),
        second,
    ]
    registry = right | left
    before = deepcopy(registry)
    receipt = visible_receipt(messages, registry, **SCOPE)
    assert registry == before
    assert receipt.keys() == {"schema", "items"} and receipt["schema"] == "visible-v1"
    workspace, run = SCOPE.values()
    assert [i["chunk"] for i in receipt["items"]] == [chunk_key(workspace, run, c) for c in "bac"]
    for item in receipt["items"]:
        assert item.keys() == {"binding", "chunk", "revision"}
        assert item["binding"] == binding_key(str(workspace), str(run), KB, SNAP)
        assert all(re.fullmatch("[a-f0-9]{64}", v) for v in item.values())
    encoded = json.dumps(receipt)
    assert not any(s in encoded for s in ("private", "R1E", str(workspace), str(run)))
    assert _safe_step_metadata({KEY: receipt}) == {KEY: receipt}
    assert safe_step_metadata({KEY: receipt, "model_round": 1}) == {"model_round": 1}


@pytest.mark.parametrize("field", ["run_id", "workspace_id"])
def test_every_digest_is_scoped_and_purpose_separated(field):
    message, registry = _view(REV)

    def item(scope):
        return visible_receipt([message], registry, **scope)["items"][0]

    baseline = item(SCOPE)
    assert len(set(baseline.values())) == 3
    assert set(baseline.values()).isdisjoint(item({**SCOPE, field: uuid4()}).values())
    assert item({k: str(v) for k, v in SCOPE.items()}) == baseline
    workspace, run = SCOPE.values()
    assert binding_key(workspace, run, KB, SNAP) != binding_key(workspace, run, SNAP, KB)


def test_empty_admission_distinct_from_absent_or_noncompact():
    message, registry = _view()
    assert visible_receipt([message], registry, **SCOPE) == {"schema": "visible-v1", "items": []}
    assert visible_receipt([message], None, **SCOPE) is None
    forged = ModelMessage(role="assistant", content=message.content)
    assert visible_receipt([forged], {}, **SCOPE)["items"] == []
    raw = dict(status="SUCCESS", data=dict(results=[], evidence_refs=[]))
    for body in (raw, {"truncated": True}, {"status": "ERROR"}, None):
        assert (
            visible_receipt([replace(message, content=json.dumps(body))], registry, **SCOPE) is None
        )


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "crossed",
        "wrong_kb",
        "changed",
        "duplicate",
        "duplicate_json",
        "malformed",
        "wiki",
        "mixed_revision",
        "delegate",
        "unknown_wiki_origin",
        "noncompact",
    ],
)
def test_bad_record_never_leaves_a_partial_or_false_empty_receipt(fault):
    good, registry = _view("a")
    other, more = _view("b", prefix="R2E")
    if fault == "absent":
        more.clear()
    elif fault == "crossed":
        more["R2E1"]["reference"]["chunk_id"] = "a"
    elif fault == "wrong_kb":
        more["R2E1"]["reference"]["knowledge_base_id"] = "other"
    elif fault == "changed":
        other = replace(other, content=other.content.replace("private", "altered"))
    elif fault == "duplicate":
        other = good
    elif fault == "duplicate_json":
        other = replace(other, content='{"results":[],' + other.content[1:])
    elif fault == "malformed":
        other = replace(other, content="{")
    elif fault == "wiki":
        other, more = _view("b", prefix="R2E", name="query_wiki", origin="WIKI_DERIVED")
    elif fault == "mixed_revision":
        other, more = _view("a", prefix="R2E")
        for source in more["R2E1"].values():
            source["document_revision_id"] = "other"
    elif fault == "delegate":
        other = replace(other, name="delegate_research_subtasks")
    elif fault == "unknown_wiki_origin":
        other = replace(other, name="query_wiki")
    else:
        other = replace(other, content='{"status":"SUCCESS","data":{"results":[]}}')
    assert visible_receipt([good, other], registry | more, **SCOPE) is None


@pytest.mark.parametrize(
    "fault", ["schema", "text", "uppercase", "item_extra", "top_extra", "list"]
)
def test_internal_step_whitelist_does_not_accept_other_payloads(fault):
    message, registry = _view("a")
    receipt = visible_receipt([message], registry, **SCOPE)
    if fault == "schema":
        receipt["schema"] = "other"
    elif fault == "text":
        receipt["items"][0]["chunk"] = "private"
    elif fault == "uppercase":
        receipt["items"][0]["revision"] = "A" * 64
    elif fault == "item_extra":
        receipt["items"][0]["text"] = "private"
    elif fault == "top_extra":
        receipt["user"] = "private"
    else:
        receipt = [receipt]
    assert _safe_step_metadata({KEY: receipt, "tool_count": 0}) == {"tool_count": 0}


def _graph():
    fixture = _fixture()
    graph, state = fixture.graph, fixture.state
    message, registry = _view("a", "b")
    call = ModelToolCall(
        name=message.name, arguments={}, provider_tool_call_id=message.tool_call_id
    )
    state["messages"][3:] = [ModelMessage(role="assistant", tool_calls=(call,)), message]
    state["rag_evidence_registry"] = registry
    graph.context.execution_origin = "EVALUATION"
    graph.context.user_id = str(uuid4())
    graph.context.permissions = frozenset({"agent_run", "tool_run", "knowledge_run"})
    graph.run.workspace_id = graph.context.workspace_id
    graph.run.is_evaluation = True
    graph.run.effective_knowledge_snapshots = [dict(knowledge_base_id=KB, snapshot_id=SNAP)]
    graph._recheck_model_context = AsyncMock()
    graph.step = _AgentRunGraph.step.__get__(graph)
    gateway = SimpleNamespace(
        generate_resolved=AsyncMock(
            return_value=ModelResponse(
                content="done", provider="test", model="test-model", finish_reason="stop"
            )
        )
    )
    steps = []
    db = SimpleNamespace(add=steps.append, commit=AsyncMock())

    @asynccontextmanager
    async def session():
        yield db

    service = object.__new__(AgentRunService)
    service.session_factory = session
    # This projection fixture has an in-memory step writer, not a tenant DB.
    # Provide an independent actor snapshot for the real dispatch guard.
    service._authoritative_run_context = AsyncMock(return_value=deepcopy(graph.context))
    service.trace_sink = None
    service.run_governance = SimpleNamespace(
        model_dispatch_scope=AsyncMock(return_value="scope"), record_model_attempt=AsyncMock()
    )
    service.model_gateway_factory = lambda _: gateway
    graph.service = service
    return graph, state, gateway, steps


@pytest.mark.asyncio
async def test_actual_graph_writes_scoped_receipt_and_public_query_excludes_it():
    graph, state, gateway, steps = _graph()
    result = await graph.model(state)
    assert result["final_output"] == "done"
    assert len(steps) == 1 and isinstance(steps[0], RunStep)
    step = steps[0]
    assert (step.kind, step.status, step.agent_run_id) == ("MODEL", "SUCCEEDED", graph.run.id)
    assert step.safe_metadata[KEY] == visible_receipt(
        gateway.generate_resolved.await_args.args[-1].messages,
        state["rag_evidence_registry"],
        workspace_id=step.workspace_id,
        run_id=step.agent_run_id,
    )
    assert len(step.safe_metadata[KEY]["items"]) == 2
    graph.service.run_governance.record_model_attempt.assert_awaited_once()
    graph.service._authoritative_run_context.assert_awaited_once_with(graph.context, graph.run)
    graph.service.get_run = AsyncMock(return_value=graph.run)
    async with graph.service.session_factory() as db:
        db.commit.assert_awaited_once()
        db.scalars = AsyncMock(return_value=[])
    await graph.service.list_steps(graph.context, graph.run.id)
    stmt = db.scalars.await_args.args[0]
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "run_steps.safe_metadata - 'evaluation_visible_evidence'" in sql
    assert sql.count("run_steps.safe_metadata") == 1
    assert "run_steps.workspace_id =" in sql and "run_steps.agent_run_id =" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("collected", [True, False])
async def test_empty_compact_request_is_distinct_from_no_collection(collected):
    graph, state, _, steps = _graph()
    if collected:
        state["messages"][-1], state["rag_evidence_registry"] = _view()
    else:
        state["messages"] = state["messages"][:3]
        state.pop("rag_evidence_registry")
    assert (await graph.model(state))["final_output"] == "done"
    if collected:
        assert steps[0].safe_metadata[KEY] == {"schema": "visible-v1", "items": []}
    else:
        assert KEY not in steps[0].safe_metadata


@pytest.mark.asyncio
async def test_stream_only_records_completed_request_and_never_emits_receipt():
    graph, state, gateway, steps = _graph()
    graph.mode = "stream"
    graph._emit = AsyncMock()

    async def stream(*args):
        yield ModelStreamEvent(event_type=ModelStreamEventType.MESSAGE_DELTA, message_delta="done")
        yield ModelStreamEvent(
            event_type=ModelStreamEventType.COMPLETED,
            response=gateway.generate_resolved.return_value,
        )

    gateway.stream_resolved = stream
    assert (await graph.model(state))["final_output"] == "done"
    assert len(steps[0].safe_metadata[KEY]["items"]) == 2
    assert KEY not in str(graph._emit.await_args_list)
    assert "visible-v1" not in str(graph._emit.await_args_list)


@pytest.mark.asyncio
async def test_rejected_attempt_is_not_the_context_of_the_successful_retry():
    graph, state, gateway, steps = _graph()
    gateway.generate_resolved.side_effect = [
        ModelGatewayError(
            ModelGatewayErrorCode.MODEL_BAD_RESPONSE,
            message="provider returned context_length_exceeded",
        ),
        gateway.generate_resolved.return_value,
    ]

    def smaller(_, admission):
        last = admission.messages[-1]
        payload = json.loads(last.content)
        payload["results"].pop(0)
        payload["truncated"] = True
        return replace(
            admission,
            messages=(*admission.messages[:-1], replace(last, content=json.dumps(payload))),
        )

    graph._emergency_admission = smaller
    assert (await graph.model(state))["final_output"] == "done"
    attempts = gateway.generate_resolved.await_args_list
    assert [len(json.loads(a.args[-1].messages[-1].content)["results"]) for a in attempts] == [2, 1]
    assert len(steps) == 1 and steps[0].safe_metadata["emergency_compaction_retry"]
    assert [item["chunk"] for item in steps[0].safe_metadata[KEY]["items"]] == [
        chunk_key(graph.context.workspace_id, graph.run.id, "b")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "api",
        "run_flag",
        "tenant",
        "binding",
        "failure",
        "tool",
        "exception",
        "refusal",
        "scheduled",
    ],
)
async def test_no_receipt_outside_final_evaluation_answer(case, monkeypatch):
    graph, state, gateway, steps = _graph()
    response = gateway.generate_resolved.return_value
    if case == "api":
        graph.context.execution_origin = "API"
        graph.service._authoritative_run_context.return_value.execution_origin = "API"
    elif case == "run_flag":
        graph.run.is_evaluation = False
    elif case == "tenant":
        graph.run.workspace_id = uuid4()
    elif case == "binding":
        graph.run.effective_knowledge_snapshots[0]["snapshot_id"] = "other"
    elif case == "failure":
        gateway.generate_resolved.return_value = replace(response, finish_reason="length")
    elif case == "tool":
        gateway.generate_resolved.return_value = replace(
            response,
            tool_calls=(
                ModelToolCall(name="search_knowledge", arguments={}, provider_tool_call_id="next"),
            ),
        )
    elif case == "exception":

        def broken(*args, **kwargs):
            raise RuntimeError("private")

        monkeypatch.setattr(runtime_graph_inference, "visible_receipt", broken)
    elif case == "refusal":
        gateway.generate_resolved.return_value = replace(response, finish_reason="refusal")
    else:
        monkeypatch.setattr(runtime_graph_inference, "sentence_target", lambda *_: "scheduled")
    result = await graph.model(state)
    assert len(steps) == 1 and KEY not in steps[0].safe_metadata
    if case == "failure":
        assert steps[0].status == "FAILED"
    elif case in ("tool", "scheduled"):
        assert result["final_output"] is None
    else:
        assert result["final_output"] == "done"
