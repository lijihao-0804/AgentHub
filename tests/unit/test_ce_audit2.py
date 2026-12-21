import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from packages.agent_runtime.context.micro_compact import micro_compact_tool_observations
from packages.agent_runtime.publish import _offload_mandatory_tokens
from packages.agent_runtime.runtime_graph_preparation import PublishedToolCatalog
from packages.agent_runtime.runtime_projection import _aggregate_usage
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.blob_store import LocalBlobStore
from packages.model_gateway.contracts import ModelMessage, ModelResponse, ModelToolCall, ModelUsage
from packages.tools.contracts import ToolResult
from tests.unit.test_agent_publish import _agent
from tests.unit.test_ce01_artifact_runtime import _runtime
from tests.unit.test_ce02_context_overflow import _fixture
from tests.unit.test_ce06_production import publish
from tests.unit.test_context_policy_m2_runtime import _profile
from tests.unit.test_deferred_tools import catalog


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("budget", [160, 512])
async def test_scoped_pointer_survives_parallel_admission(tmp_path, compact, budget):
    graph, state = _runtime(tmp_path)
    manifests = {}
    messages = state["messages"][:4]
    for call in messages[-1].tool_calls:
        payload = await graph._tool_artifacts().stage(
            name=call.name,
            result=ToolResult.success(call.provider_tool_call_id + "汉" * 10000),
            config={},
            budget=4000,
            manifests=manifests,
        )
        messages.append(
            ModelMessage(
                "tool", json.dumps(payload), name=call.name, tool_call_id=call.provider_tool_call_id
            )
        )
    if compact:
        messages, report = micro_compact_tool_observations(
            messages, keep_recent_tool_messages=0, min_chars_to_compact=256
        )
        assert report.compacted_count == 2
    state["runtime"]["context_budget"]["max_tool_result_tokens"] = budget
    admitted = graph._admit_context({**state, "messages": messages})
    for msg in admitted.messages[-2:]:
        ref = json.loads(msg.content)["artifact_ref"]
        page = await graph._tool_artifacts().read(manifests, {"artifact_ref": ref}, budget=512)
        assert page["content"].startswith(msg.tool_call_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", [True, False])
async def test_published_graph_visible_request(monkeypatch, checkpoint, tmp_path):
    graph = _fixture().graph
    profile = _profile(total=32000)
    agent = _agent(workspace_id=profile.workspace_id, model_profile_id=profile.id)
    raw = publish(
        agent,
        profile,
        {
            "working_state_enabled": True,
            "tool_output_offload": {"enabled": True},
            "deferred_tool_threshold": 20,
            "allocation_profile": "tool_v1",
        },
    )
    version = SimpleNamespace(
        id=graph.run.agent_version_id,
        agent_id=agent.id,
        resolved_spec=raw,
        resolved_spec_hash=canonical_json_hash(raw),
        spec_schema_version=raw["spec_schema_version"],
    )
    graph.context.workspace_id = str(profile.workspace_id)
    graph.run.resolved_spec_hash = version.resolved_spec_hash
    graph.run.thread_id = None
    gateway = AsyncMock(
        side_effect=[
            ModelResponse(
                content=None,
                provider="test",
                model="test",
                usage=ModelUsage(100, 1, 101, 0),
                tool_calls=(ModelToolCall("search_tools", {"query": "remote_17"}, "search"),),
            ),
            ModelResponse(
                content="done", provider="test", model="test", usage=ModelUsage(300, 1, 301, 200)
            ),
        ]
    )
    graph.service = SimpleNamespace(
        session_factory=lambda: nullcontext(
            SimpleNamespace(scalar=AsyncMock(return_value=version))
        ),
        model_gateway_factory=lambda _: SimpleNamespace(generate_resolved=gateway),
        trace_sink=None,
        artifact_recorder=None,
        tool_artifact_store=LocalBlobStore(tmp_path),
    )
    monkeypatch.setattr(
        PublishedToolCatalog, "list", AsyncMock(return_value=list(catalog().values()))
    )
    graph._memories = AsyncMock(return_value=([], None))
    graph._thread_history = AsyncMock(return_value=([], None))
    result = await graph._invoke_nodes(
        {"model_round_count": 0, "tool_call_count": 0},
        InMemorySaver() if checkpoint else None,
        {"configurable": {"thread_id": str(graph.run.id)}},
    )
    if not checkpoint:
        assert result["failure_code"] == "WORKING_STATE_CHECKPOINT_REQUIRED"
        gateway.assert_not_awaited()
        return
    assert result.get("final_output") == "done", result.get("failure_code")
    request, second = [call.args[-1] for call in gateway.await_args_list]
    assert {t.name for t in second.tools} == {t.name for t in request.tools} | {"remote_17"}
    assert _aggregate_usage(result["usage_records"])["cache_hit_rate"] == 0.5
    assert {t.name for t in request.tools} == {"plan_task", "read_artifact", "search_tools"}
    assert "Run-local working notes" in request.messages[-1].content
    assert len(result["deferred_tools"]) == 25


def test_publish_reserves_planner_alongside_reader():
    profile = _profile(total=32000)
    agent = _agent(workspace_id=profile.workspace_id, model_profile_id=profile.id)
    cfg = {"allocation_profile": "tool_v1", "tool_output_offload": {"enabled": True}}
    prefix = _offload_mandatory_tokens(agent.system_prompt, None)
    narrow = _profile(total=2048 + 5 * (prefix + 20), workspace=agent.workspace_id)
    agent.model_profile_id = narrow.id
    publish(agent, narrow, cfg)
    with pytest.raises(AgentHubError, match="mandatory"):
        publish(agent, narrow, {**cfg, "working_state_enabled": True})
