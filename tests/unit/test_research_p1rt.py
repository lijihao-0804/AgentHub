"""Offline regression coverage for MA-04, MA-06 and MA-07."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.frozen import FrozenAgentSpec
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.research_sessions import SESSION_LIMIT, ResearchSessions
from packages.agent_runtime.tool_artifacts import RunToolArtifacts
from packages.knowledge.blob_store import LocalBlobStore
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolResult
from tests.unit.test_research_runtime import ARGS, RESPONSE, TASK, harness

pytestmark = pytest.mark.asyncio


def child(result):
    return result.data["subagent_results"][0]


def follow(sid, objective):
    return {"subtasks": [{**TASK, "objective": objective, "subagent_id": sid}]}


READ = replace(
    RESPONSE,
    tool_calls=(
        ModelToolCall(name="search_knowledge", arguments={}, provider_tool_call_id="read"),
    ),
)


async def test_checkpoint_serializes_followups_and_rejects_expired_or_foreign():
    graph, state, send, _ = harness()
    run = execute_research_subagents
    sid = child(await run(graph, state, ARGS))["subagent_id"]
    state["research_sessions"] = json.loads(json.dumps(state["research_sessions"]))
    active = 0

    async def answer(profile, credential, request):
        nonlocal active
        active += 1
        assert active == 1
        await asyncio.sleep(0)
        active -= 1
        return RESPONSE

    send.side_effect = answer
    results = await asyncio.gather(
        *(run(graph, state, follow(sid, q)) for q in ("First question", "Second question"))
    )
    assert all(
        child(r)["subagent_id"] == sid and child(r)["status"] == "SUCCEEDED" for r in results
    )
    assert "First question" in send.await_args.args[2].messages[1].content
    args = follow(sid, "Next question")
    other = {**state, "research_sessions": json.loads(json.dumps(state["research_sessions"]))}
    graph2, *_ = harness()
    assert (await run(graph2, other, args)).error_code == "RESEARCH_SESSION_UNAVAILABLE"
    state["research_sessions"][sid]["expires"] = 0
    assert (await run(graph, state, args)).error_code == "RESEARCH_SESSION_UNAVAILABLE"
    assert send.await_count == 3


async def test_session_cap():
    entries = {}
    sessions = ResearchSessions(entries)
    for i in range(SESSION_LIMIT + 2):
        sessions.save(str(i), "role", [{}] * 7, {str(n): "x" for n in range(20)})
    assert len(entries) == SESSION_LIMIT and "0" not in entries
    assert all(len(e["turns"]) == 3 and len(e["sources"]) == 12 for e in entries.values())


async def test_worker_plan_gateway_policy_and_receipt(monkeypatch):
    graph, state, send, _ = harness()
    gateway = graph.service.model_gateway_factory(None)
    parent = state["spec"].model_plan
    profile = NS(**{**vars(parent.primary), "model": "small", "id": uuid4()})
    worker = NS(primary=profile, chain=(profile,), retry_policy=parent.retry_policy)
    gateway._prepare_frozen_execution.return_value = ((profile,), {profile.id: NS(provider="fake")})
    state["spec"] = FrozenAgentSpec(
        parent,
        "prompt",
        1,
        state["runtime"],
        worker_model_plan=worker,
        worker_context_policy={"worker": True},
    )
    from packages.agent_runtime.context_budget import ContextBudgetPolicy

    def policy(spec, *args, **kwargs):
        assert spec.model_plan is worker and spec.runtime["context_policy"] == {"worker": True}
        return ContextBudgetPolicy(worker, *args, **kwargs)

    monkeypatch.setattr("packages.agent_runtime.research_runtime.ContextBudgetPolicy", policy)
    result = await execute_research_subagents(graph, state, ARGS)
    assert child(result)["status"] == "SUCCEEDED"
    assert gateway._prepare_frozen_execution.await_args.args[1] is worker
    assert send.await_args.args[0] is profile
    assert graph.usage_records[0]["model_profile_id"] == str(profile.id)
    assert "context_policy" not in state["spec"].runtime


@pytest.mark.parametrize(
    "ref,value,valid", [("c1", "91.2%", True), ("c2", "91.2%", False), ("c1", "1.2%", False)]
)
async def test_report_binding(ref, value, valid):
    graph, state, send, _ = harness()
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.success(
            {
                "results": [
                    {"chunk_id": "c1", "text": "accuracy 91.2%"},
                    {"chunk_id": "c2", "text": "accuracy 50%"},
                ]
            }
        )
    )
    report = {
        "conclusion": "accuracy",
        "metrics": [{"name": "accuracy", "value": value, "evidence_refs": [ref]}],
        "evidence_refs": [ref],
        "unconfirmed": [],
    }
    send.side_effect = [READ, replace(RESPONSE, content=json.dumps(report))]
    row = child(await execute_research_subagents(graph, state, ARGS))
    assert row["report_status"] == ("VALIDATED" if valid else "INVALID")
    assert row["report"] == (report if valid else None)
    assert bool(state["research_sessions"]) is valid


async def test_unknown_stops_queued_followup():
    graph, state, send, _ = harness()
    sid = child(await execute_research_subagents(graph, state, ARGS))["subagent_id"]
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.failure("UNKNOWN_OUTCOME", "unknown")
    )
    send.return_value = READ
    args = {"subtasks": [follow(sid, q)["subtasks"][0] for q in ("first one", "second one")]}
    result = await execute_research_subagents(graph, state, args)
    assert result.error_code == "UNKNOWN_OUTCOME"
    rows = result.data["subagent_results"]
    assert rows[0]["status"] == "UNKNOWN_OUTCOME"
    assert rows[1]["status"] == "FAILED"
    assert sid not in state["research_sessions"]
    assert graph._execute_published_read.await_count == 1


async def test_raw_worker_slice(tmp_path):
    graph, state, send, _ = harness()
    store = RunToolArtifacts(LocalBlobStore(tmp_path), graph.run.workspace_id, graph.run.id)
    graph._tool_artifacts = lambda: store
    state["runtime"]["tool_output_offload"] = {"enabled": True}
    raw = " " + "a" * 9300 + "end"
    send.return_value = replace(RESPONSE, content=raw)
    row = child(await execute_research_subagents(graph, state, ARGS))
    assert row["report_status"] == "UNCONFIRMED"
    ref = row["offloaded_artifact_ref"]
    assert ref.startswith("art-") and "offload-sub-" not in json.dumps(row)
    manifests = json.loads(json.dumps(state["offloaded_tool_outputs"]))
    data = await store.read(
        manifests, {"artifact_ref": ref, "offset": 9301, "limit": 3}, budget=2048
    )
    assert data["content"] == "end"


async def test_followup_reuses_checkpointed_source_without_tool_retry():
    graph, state, send, _ = harness()
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.success({"chunk_id": "c1", "text": "Table 3 accuracy 91.2%"})
    )
    report = {
        "conclusion": "Table 3",
        "metrics": [{"name": "accuracy", "value": "91.2%", "evidence_refs": ["c1"]}],
        "evidence_refs": ["c1"],
        "unconfirmed": [],
    }
    send.side_effect = [READ, RESPONSE, replace(RESPONSE, content=json.dumps(report))]
    sid = child(await execute_research_subagents(graph, state, ARGS))["subagent_id"]
    state["research_sessions"] = json.loads(json.dumps(state["research_sessions"]))
    row = child(await execute_research_subagents(graph, state, follow(sid, "Check Table 3")))
    assert row["report"] == report
    assert "91.2%" in send.await_args.args[2].messages[1].content
    assert graph._execute_published_read.await_count == 1


async def test_invalid_report_storage_failure_does_not_fabricate_ref():
    graph, state, send, _ = harness()
    graph._tool_artifacts = lambda: NS(stage=AsyncMock(side_effect=OSError()))
    state["runtime"]["tool_output_offload"] = {"enabled": True}
    send.return_value = replace(RESPONSE, content="{" + "x" * 9000)
    row = child(await execute_research_subagents(graph, state, ARGS))
    assert row["report_status"] == "INVALID"
    assert row["artifact_error"] == "ARTIFACT_UNAVAILABLE"
    assert row["artifact_ref"] is None
    assert not state["research_sessions"]


@pytest.mark.parametrize("separate", [True, False])
async def test_worker_only_inherits_calibration_on_the_parent_plan(monkeypatch, separate):
    from packages.agent_runtime.context_budget import ApproxTokenEstimator, ContextBudgetPolicy

    graph, state, _, _ = harness()
    state["runtime"]["token_calibration_enabled"] = True
    state["token_calibration_scale"] = 2.0
    parent = state["spec"].model_plan
    if separate:
        profile = NS(**{**vars(parent.primary), "model": "different", "id": uuid4()})
        worker = NS(primary=profile, chain=(profile,), retry_policy=parent.retry_policy)
        state["spec"].worker_model_plan = worker
        gateway = graph.service.model_gateway_factory(None)
        gateway._prepare_frozen_execution.return_value = (
            (profile,),
            {profile.id: NS(provider="fake")},
        )

    counts = []
    sample = "sample" * 100

    def policy(*args, **kwargs):
        admitted = ContextBudgetPolicy(*args, **kwargs)
        counts.append(admitted.estimator.estimate(sample))
        return admitted

    monkeypatch.setattr("packages.agent_runtime.research_runtime.ContextBudgetPolicy", policy)
    assert child(await execute_research_subagents(graph, state, ARGS))["status"] == "SUCCEEDED"
    raw = ApproxTokenEstimator().estimate(sample)
    assert counts == [raw if separate else 2 * raw]
    assert state["token_calibration_scale"] == 2.0
