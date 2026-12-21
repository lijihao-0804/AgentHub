"""CE-02 retry integrity and CE-01 publication boundaries, entirely offline."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.context_budget import ContextCategory
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import (
    MIN_OFFLOAD_TOOL_TOKENS,
    AgentPublishService,
    _resolved_spec,
)
from packages.agent_runtime.runtime_graph import _retain_admission
from packages.agent_runtime.tool_offload import READ_ARTIFACT, read_offloaded_slice
from packages.agent_runtime.working_state import initial_notes, note_message, propose
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage, ModelResponse, ModelToolCall
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.tools.contracts import ToolResult
from tests.unit.test_agent_publish import _agent
from tests.unit.test_ce01_artifact_runtime import _execute, _runtime
from tests.unit.test_ce02_context_overflow import _fixture
from tests.unit.test_context_policy_m2_runtime import _profile


def _retry_case(profile, large):
    fixture = _fixture()
    graph, state = fixture.graph, fixture.state
    state["runtime"]["working_state_enabled"] = True
    if profile:
        state["runtime"]["allocation_profile"] = profile
    plan = state["spec"].model_plan
    state["spec"].model_plan = replace(
        plan,
        primary=replace(
            plan.primary, capabilities=replace(plan.primary.capabilities, max_context_tokens=8192)
        ),
    )
    state["spec"].runtime = deepcopy(state["runtime"])
    notes = initial_notes("goal")
    if large:
        _, notes = propose(notes, {"revision": 0, "completed": ["x" * 230] * 8})
    assert notes
    state["working_state"] = notes
    for i in (-1, -2):
        state["messages"][i] = replace(state["messages"][i], content="payload" * 100)
    return graph, state


@pytest.mark.parametrize(
    "profile,large,tail",
    [
        ("rag_v1", True, ContextCategory.TOOL_RESULT),
        ("rag_v1", False, ContextCategory.WORKING_STATE),
        (None, False, ContextCategory.CURRENT_USER_TASK),
    ],
)
def test_retry_categories_checkpoint_and_atomic_exchange(profile, large, tail):
    graph, state = _retry_case(profile, large)
    note = note_message(state["working_state"])
    initial = graph._admit_context(state)
    assert initial.message_categories[-1] is tail
    _retain_admission(state, initial)
    assert note not in state["messages"]
    retained = tuple(state["messages"])
    retry = graph._emergency_admission(state, initial)
    assert retry and retry.usage.estimated_input_after < initial.usage.estimated_input_after
    assert tuple(state["messages"]) == retained
    assert retry.message_categories == initial.message_categories
    assert retry.messages[:4] == initial.messages[:4]
    assert retry.messages.count(note) == (0 if large else 1)
    _retain_admission(state, retry)
    assert [item.tool_call_id for item in state["messages"] if item.role == "tool"] == ["c1", "c2"]
    assert note not in state["messages"]


def test_dropped_note_must_not_remove_identical_user_task_or_allow_false_retry():
    graph, state = _retry_case("rag_v1", True)
    task = note_message(state["working_state"])
    state["messages"] = [*state["messages"][:2], task]
    initial = graph._admit_context(state)
    assert initial.message_categories[-1] is ContextCategory.CURRENT_USER_TASK
    assert initial.usage.truncated_by_category[ContextCategory.WORKING_STATE] > 0
    _retain_admission(state, initial)
    assert state["messages"][-1] == task
    assert graph._emergency_admission(state, initial) is None


@pytest.mark.asyncio
async def test_real_overflow_retry_preserves_all_observations_when_notes_dropped():
    graph, state = _retry_case("rag_v1", True)
    requests = []

    class Gateway:
        async def generate_resolved(self, context, plan, request):
            requests.append(request)
            if len(requests) == 1:
                raise ModelGatewayError(
                    ModelGatewayErrorCode.MODEL_BAD_RESPONSE, message="context_length_exceeded"
                )
            return ModelResponse(content="ok", provider="test", model="test-model")

    graph.service = SimpleNamespace(
        session_factory=AsyncMock, model_gateway_factory=lambda _: Gateway(), trace_sink=None
    )
    result = await graph.model(state)
    assert result["final_output"] == "ok" and len(requests) == 2
    assert requests[0].messages[:4] == requests[1].messages[:4]
    for request in requests:
        assert [m.tool_call_id for m in request.messages if m.role == "tool"] == ["c1", "c2"]
        assert note_message(state["working_state"]) not in request.messages
    assert requests[0].messages[-1] != requests[1].messages[-1]
    assert [m.tool_call_id for m in result["messages"] if m.role == "tool"] == ["c1", "c2"]


def _config(tokens, profile=None, limit=None):
    cfg = {"tool_output_offload": {"enabled": True}}
    if tokens is not None:
        cfg["context_budget"] = {"max_tool_result_tokens": tokens}
    if profile:
        cfg["allocation_profile"] = profile
    if limit:
        cfg["context_policy"] = {
            "policy_version": "adaptive_context_v1",
            "workspace_input_limit": limit,
        }
    return cfg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cfg,window",
    [
        (_config(128), 32000),
        (_config(256), 32000),
        (_config(MIN_OFFLOAD_TOOL_TOKENS - 1), 32000),
        (_config(256, "tool_v1"), 32000),
        (_config(None, "chat_v1"), 8192),
        (_config(4096, "chat_v1"), 8192),
        (_config(4096, "rag_v1", 4096), 128000),
        (_config(4096, None, 256), 128000),
        (_config(4096, None, 700), 128000),
        (_config(4096, "tool_v1", 1600), 128000),
        (_config(512), 2400),
        (_config(512), None),
    ],
)
async def test_publish_refuses_unusable_effective_pool_before_freezing(cfg, window):
    profile = _profile(total=window)
    agent = _agent(
        workspace_id=profile.workspace_id, model_profile_id=profile.id, runtime_config=cfg
    )
    service = AgentPublishService()
    service._resolve_model = AsyncMock(return_value=((profile,), {profile.id: "offline"}))
    service._resolve_tools = AsyncMock(return_value=())
    service._resolve_knowledge = AsyncMock(return_value=())
    service._resolve_wiki_binding = AsyncMock(return_value=None)
    with pytest.raises(AgentHubError) as error:
        await service._resolve_draft_spec(
            None, SimpleNamespace(workspace_id=str(agent.workspace_id)), agent
        )
    assert error.value.status_code == 422 and error.value.code == "INVALID_AGENT_CONFIG"
    assert "offload" in str(error.value).lower()


@pytest.mark.parametrize("adaptive", [False, True])
def test_fallback_restricts_profile_even_with_large_custom_tool_pool(adaptive):
    primary = _profile(total=128000)
    fallback = _profile(total=8192, workspace=primary.workspace_id)
    cfg = _config(4096, "chat_v1", 32000 if adaptive else None)
    agent = _agent(
        workspace_id=primary.workspace_id, model_profile_id=primary.id, runtime_config=cfg
    )
    with pytest.raises(AgentHubError, match="512"):
        _resolved_spec(
            agent=agent,
            model=((primary, fallback), {primary.id: "offline", fallback.id: "offline"}),
            bindings=(),
            tools=(),
        )


@pytest.mark.parametrize("profile,limit", [(None, None), ("chat_v1", 10240), ("rag_v1", 5120)])
def test_minimum_publish_boundary_and_historical_snapshot(profile, limit):
    model = _profile(total=32000)
    cfg = _config(MIN_OFFLOAD_TOOL_TOKENS, profile, limit)
    agent = _agent(workspace_id=model.workspace_id, model_profile_id=model.id, runtime_config=cfg)

    def resolve():
        return _resolved_spec(
            agent=agent, model=((model,), {model.id: "offline"}), bindings=(), tools=()
        )

    raw = resolve()
    old = deepcopy(raw)
    old["runtime"]["context_budget"]["max_tool_result_tokens"] = 128
    digest = canonical_json_hash(old)
    frozen = parse_frozen_agent_spec(old, workspace_id=agent.workspace_id)
    assert frozen.runtime["context_budget"]["max_tool_result_tokens"] == 128
    assert frozen.runtime["tool_output_offload"]["enabled"] and canonical_json_hash(old) == digest
    cfg["context_budget"]["max_tool_result_tokens"] = 128
    cfg["tool_output_offload"]["enabled"] = False
    assert "tool_output_offload" not in resolve()["runtime"]


@pytest.mark.asyncio
async def test_minimum_persists_pointer_and_advances_one_character(tmp_path):
    graph, state = _runtime(tmp_path)
    state["runtime"]["context_budget"]["max_tool_result_tokens"] = MIN_OFFLOAD_TOOL_TOKENS
    name = "t" * 64

    async def execute(*args):
        return ToolResult.success("😀" + "x" * 10000)

    graph._execute_published_read = execute
    _, stub = await _execute(graph, state, name)
    ref = stub["artifact_ref"]
    _, result = await _execute(graph, state, READ_ARTIFACT, artifact_ref=ref, limit=1)
    assert result["data"]["content"] == "😀" and result["data"]["next_offset"] == 1
    call = ModelToolCall(READ_ARTIFACT, {"artifact_ref": ref, "limit": 1}, "cycle")
    state["messages"] = [
        *state["messages"][:3],
        ModelMessage("assistant", tool_calls=(call,)),
        state["messages"][-1],
    ]
    delivered = graph._admit_context(state)
    assert json.loads(delivered.messages[-1].content)["data"] == result["data"]
    ref = "history-1234567890-" + ref
    store = {ref: {"tool": name, "content": "😀x"}}
    for budget in (128, 256, MIN_OFFLOAD_TOOL_TOKENS):
        page = read_offloaded_slice(
            store, {"artifact_ref": ref, "limit": 1}, max_result_tokens=budget
        )
        if budget < MIN_OFFLOAD_TOOL_TOKENS:
            assert page["error_code"] == "ARTIFACT_PAGE_TOO_LARGE"
        else:
            assert page["content"] == "😀" and page["next_offset"] == 1
