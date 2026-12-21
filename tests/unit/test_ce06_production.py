import json
import logging
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import RuntimeConfigRequest
from packages.agent_runtime.context_allocation import resolve_allocation
from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import (
    AgentPublishService,
    _draft_runtime_from_version,
    _resolved_spec,
    _validate_runtime_config,
)
from packages.agent_runtime.working_state import initial_notes, note_message
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage
from packages.observability.safe import ProductionTraceSink
from scripts.calibrate_context_allocation import calibration_report
from tests.unit.test_agent_publish import _agent
from tests.unit.test_context_policy_m2_runtime import _profile
from tests.unit.test_runtime_rag_evidence_projection import _model_graph


def publish(agent, profile, cfg):
    agent.runtime_config = _validate_runtime_config(
        RuntimeConfigRequest.model_validate(cfg).model_dump(exclude_none=True)
    )
    return _resolved_spec(
        agent=agent, model=((profile,), {profile.id: "offline"}), bindings=(), tools=()
    )


@pytest.mark.parametrize("adaptive", [False, True])
def test_publish_hash_round_trip_custom_limits_and_tampering(adaptive):
    profile = _profile(total=128000)
    agent = _agent(workspace_id=profile.workspace_id, model_profile_id=profile.id)
    cfg = {"context_policy": {"policy_version": "adaptive_context_v1"}} if adaptive else {}
    legacy = publish(agent, profile, cfg)
    assert "allocation_profile" not in legacy["runtime"]
    assert canonical_json_hash(legacy) == canonical_json_hash(
        publish(agent, profile, {**cfg, "allocation_profile": "legacy"})
    )
    cfg["memory"] = {"long_term_memory": True}
    default_memory = publish(agent, profile, cfg)
    frozen = parse_frozen_agent_spec(default_memory, workspace_id=agent.workspace_id)
    assert ContextBudgetPolicy(frozen).config.max_memory_tokens > 0
    numeric = ContextBudgetConfig(**frozen.runtime["context_budget"])
    assert (
        ContextBudgetPolicy(frozen, numeric).config.max_memory_tokens
        == (frozen.runtime["memory"]["max_memory_tokens"])
    )
    if not adaptive:
        old = deepcopy(default_memory)
        del old["runtime"]["memory"]["max_memory_tokens"]
        old_spec = parse_frozen_agent_spec(old, workspace_id=agent.workspace_id)
        assert ContextBudgetConfig.from_runtime(old_spec.runtime).max_memory_tokens is None
    cfg.update(allocation_profile="rag_v1", context_budget={"max_tool_result_tokens": 444})
    raw = publish(agent, profile, cfg)
    digest = canonical_json_hash(raw)
    assert digest != canonical_json_hash(default_memory)
    spec = parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    policy = ContextBudgetPolicy(spec)
    usage = policy.admit().usage
    assert usage.available_input == (65536 if adaptive else 125952)
    caps = resolve_allocation(usage.available_input, "rag_v1")
    assert policy.config.max_memory_tokens == caps.memory
    assert policy.config.max_retrieval_tokens == caps.retrieval
    assert policy.config.max_tool_result_tokens == 444
    assert canonical_json_hash(raw) == digest
    assert (
        canonical_json_hash(publish(agent, profile, _draft_runtime_from_version(raw["runtime"])))
        == digest
    )
    for key in ("max_retrieval_tokens", "max_memory_tokens"):
        forged = deepcopy(raw)
        forged["runtime"]["memory" if key == "max_memory_tokens" else "context_budget"][key] += 1
        with pytest.raises(AgentHubError):
            parse_frozen_agent_spec(forged, workspace_id=agent.workspace_id)


@pytest.mark.parametrize("value", [None, False, "chat", "rag_v2", {}])
def test_strict_profile(value):
    with pytest.raises(ValidationError):
        RuntimeConfigRequest(allocation_profile=value)
    with pytest.raises(AgentHubError):
        _validate_runtime_config({"allocation_profile": value})


@pytest.mark.asyncio
@pytest.mark.parametrize("adaptive", [False, True])
async def test_separate_worker_frozen_budget_and_admission(adaptive):
    parent = _profile(total=32000)
    worker = _profile(total=128000, workspace=parent.workspace_id)
    cfg = {
        "research_subagents": {"enabled": True, "worker_model_profile_id": str(worker.id)},
        "allocation_profile": "tool_v1",
    }
    if adaptive:
        cfg["context_policy"] = {"policy_version": "adaptive_context_v1"}
    agent = _agent(workspace_id=parent.workspace_id, model_profile_id=parent.id, runtime_config=cfg)
    service = AgentPublishService()
    service._resolve_model = AsyncMock(
        side_effect=[((p,), {p.id: "offline"}) for p in (parent, worker)]
    )
    service._resolve_knowledge = AsyncMock(return_value=())
    service._resolve_wiki_binding = AsyncMock(return_value=None)
    service._resolve_tools = AsyncMock(return_value=())
    raw, digest = await service._resolve_draft_spec(
        None, SimpleNamespace(workspace_id=str(parent.workspace_id)), agent
    )
    spec = parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    runtime = dict(spec.runtime)
    if adaptive:
        runtime["context_policy"] = spec.worker_context_policy
    child = replace(spec, model_plan=spec.worker_model_plan, runtime=runtime)
    config = ContextBudgetConfig(**spec.runtime["context_budget"])
    policy = ContextBudgetPolicy(child, config)
    usage = policy.admit().usage
    assert policy.config.max_tool_result_tokens > config.max_tool_result_tokens
    assert (
        policy.config.max_tool_result_tokens
        == resolve_allocation(usage.available_input, "tool_v1").tool
    )
    assert policy.config.max_memory_tokens == 0
    actual = policy.admit(
        [ModelMessage("user", json.dumps({"text": "x" * 60000}))],
        categories=[ContextCategory.TOOL_RESULT],
    ).usage
    assert (
        config.max_tool_result_tokens
        < actual.retained_by_category[ContextCategory.TOOL_RESULT]
        <= policy.config.max_tool_result_tokens
    )
    assert canonical_json_hash(raw) == digest
    raw["worker_context_budget"] = raw["runtime"]["context_budget"]
    with pytest.raises(AgentHubError):
        parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)


@pytest.mark.asyncio
async def test_final_request_is_admitted_and_private_trace_uses_real_losses():
    profile = _profile(total=32000)
    agent = _agent(workspace_id=profile.workspace_id, model_profile_id=profile.id)
    raw = publish(agent, profile, {"allocation_profile": "chat_v1", "working_state_enabled": True})
    spec = parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    requests = []
    graph = _model_graph(request_sink=requests)
    graph.context.workspace_id = str(profile.workspace_id)
    graph.step = AsyncMock()
    graph.service.trace_sink = AsyncMock()
    state = {
        "spec": spec,
        "runtime": {**spec.runtime, "status_bar_enabled": True},
        "tool_definitions": {},
        "messages": [
            ModelMessage("system", "policy"),
            ModelMessage("system", "rules"),
            ModelMessage("user", "task"),
        ],
        "working_state": initial_notes("task"),
    }
    admission = graph._admit_context(state)
    assert admission.message_categories[-1] is ContextCategory.WORKING_STATE
    assert admission.messages[-1] == note_message(state["working_state"])
    await graph.model(state)
    assert requests[0].messages == admission.messages
    (trace,) = [
        call.args[1]
        for call in graph.service.trace_sink.start_span.await_args_list
        if call.args[0] == "agent.context_budget"
    ]
    assert trace["truncated_by_category"] == admission.usage.truncated_by_category
    assert trace["window_utilization"] == admission.usage.window_utilization
    assert trace["allocation_profile"] == "chat_v1"


@pytest.mark.asyncio
async def test_production_trace_report_excludes_missing_and_redacted_data(caplog):
    profile = _profile(total=32000)
    agent = _agent(workspace_id=profile.workspace_id, model_profile_id=profile.id)
    spec = parse_frozen_agent_spec(
        publish(agent, profile, {"allocation_profile": "tool_v1"}),
        workspace_id=agent.workspace_id,
    )
    graph = _model_graph(request_sink=[])
    graph.context.workspace_id = str(profile.workspace_id)
    graph.step = AsyncMock()
    graph.service.trace_sink = ProductionTraceSink()
    state = {
        "spec": spec,
        "runtime": spec.runtime,
        "tool_definitions": {},
        "messages": [
            ModelMessage("system", "policy"),
            ModelMessage("system", "rules"),
            ModelMessage("user", "task"),
            ModelMessage("assistant", "sensitive" * 2500),
            ModelMessage("assistant", "latest"),
        ],
    }
    expected = graph._admit_context(state).usage
    with caplog.at_level(logging.INFO, logger="agenthub.observability"):
        await graph.model(state)
    rows = [
        json.dumps({"trace_span": r.trace_span})
        for r in caplog.records
        if getattr(r, "trace_span", {}).get("span") == "agent.context_budget"
    ]
    assert len(rows) == 1 and "sensitive" not in rows[0]
    report = calibration_report([*rows, '{"span":"agent.context_budget"}'], minimum=1)
    assert report["rejected_rows"] == 1
    (group,) = report["groups"]
    assert group["mean_window_utilization"] == expected.window_utilization
    assert (
        group["truncated_tokens_by_category"]["CONVERSATION"]
        == (expected.truncated_by_category[ContextCategory.CONVERSATION])
        > 0
    )
