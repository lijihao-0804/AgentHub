"""Run-wide guardrails survive publication and checkpoint resume."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import RuntimeConfigRequest
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import _validate_runtime_config
from packages.agent_runtime.run_limits import remaining_wall_seconds, repeating_rounds, wall_budget
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.approvals import ApprovalExecutionStatus
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelToolCall
from tests.unit.test_agent_publish import _agent, _spec


def test_frozen_limits_and_memory_scope():
    agent = _agent()
    assert "max_wall_seconds" not in _spec(agent)["runtime"]
    request = RuntimeConfigRequest(
        max_wall_seconds=90,
        tool_loop_repetitions=3,
        memory={"long_term_memory": True, "active_scope_tags": [" OPS ", "ops", "us"]},
    )
    agent.runtime_config = _validate_runtime_config(request.model_dump(exclude_none=True))
    spec = _spec(agent)
    parsed = parse_frozen_agent_spec(spec, workspace_id=agent.workspace_id)
    assert parsed.runtime["max_wall_seconds"] == 90
    assert parsed.runtime["tool_loop_repetitions"] == 3
    assert parsed.runtime["memory"]["active_scope_tags"] == ["ops", "us"]
    spec["runtime"]["memory"]["active_scope_tags"] = [False]
    with pytest.raises(AgentHubError):
        parse_frozen_agent_spec(spec, workspace_id=agent.workspace_id)


@pytest.mark.parametrize(
    "config",
    [{"max_wall_seconds": value} for value in (None, -1, True, 0, 86401, "1")]
    + [
        {"tool_loop_repetitions": 1},
        {"tool_loop_repetitions": 9},
        {"memory": {"active_scope_tags": ["x"]}},
        *[
            {"memory": {"long_term_memory": True, "active_scope_tags": value}}
            for value in (None, [""], ["x" * 65], ["x"] * 17, ["x\ny"], "not-a-list")
        ],
    ],
)
def test_reject_unsafe_config(config):
    with pytest.raises(ValidationError):
        RuntimeConfigRequest(**config)
    with pytest.raises(AgentHubError):
        _validate_runtime_config(config)


def graph_for_run():
    service = SimpleNamespace(approval_service=AsyncMock())
    run = SimpleNamespace(
        started_at=datetime.now(UTC) - timedelta(seconds=10),
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        tool_call_count=2,
        model_step_count=4,
    )
    return _AgentRunGraph(service, SimpleNamespace(), run)


@pytest.mark.asyncio
async def test_resume_cannot_reset_deadline():
    graph = graph_for_run()
    now = datetime.now(UTC)
    assert remaining_wall_seconds(now - timedelta(seconds=3), 5, now) == 2
    assert remaining_wall_seconds(now.replace(tzinfo=None), 5, now) == 5
    session = SimpleNamespace(scalar=AsyncMock(return_value=5))
    remaining = await wall_budget(session, graph.run)
    assert remaining == 0
    graph._invoke_nodes = AsyncMock()
    state = await graph._invoke_with_limit(object(), object(), {}, remaining)
    assert state["failure_code"] == "AGENT_WALL_TIMEOUT"
    assert state["model_round_count"] == 4
    graph._invoke_nodes.assert_not_called()


@pytest.mark.asyncio
async def test_inflight_timeout_fences_approval_and_keeps_usage():
    graph = graph_for_run()
    claim = uuid4()
    cancelled = asyncio.Event()

    async def dispatch(*args):
        graph.usage_records.append({"input_tokens": 9})
        graph._active_approval_id = claim
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    graph._invoke_nodes = dispatch
    state = await graph._invoke_with_limit({}, None, None, 0.01)
    assert cancelled.is_set()
    assert state["run_status"] == "NEEDS_ATTENTION"
    assert state["usage_records"] == [{"input_tokens": 9}]
    complete = graph.service.approval_service.complete_execution
    complete.assert_awaited_once()
    assert complete.await_args.args[1] == claim
    assert complete.await_args.kwargs["status"] is ApprovalExecutionStatus.UNKNOWN_OUTCOME


@pytest.mark.asyncio
async def test_tool_timeout_is_distinct_and_caller_cancel_propagates():
    graph = graph_for_run()
    for kind in (TimeoutError, asyncio.CancelledError):
        graph._invoke_nodes = AsyncMock(side_effect=kind)
        with pytest.raises(kind):
            await graph._invoke_with_limit({}, None, None, 30)


@pytest.mark.asyncio
async def test_loop_signature_ignores_provider_ids_and_handles_interleaving():
    graph = graph_for_run()
    graph._stop_if_requested = AsyncMock(return_value=None)
    graph.step = AsyncMock()
    state = {
        "runtime": {"tool_loop_repetitions": 3, "max_tool_calls": 12, "max_identical_calls": 9}
    }
    for index, name in enumerate("ABABAB"):
        state["model_round_count"] = index + 1
        state["model_response"] = SimpleNamespace(
            tool_calls=[ModelToolCall(name, {"value": "private"}, str(index))]
        )
        result = await graph.tool_proposal(state)
        if index < 5:
            assert "failure_code" not in result
            assert "private" not in str(result["recent_tool_rounds"])
            state.update(result)
    assert result["failure_code"] == "AGENT_TOOL_LOOP_DETECTED"
    assert not repeating_rounds(list("ABBABA"), 3)
