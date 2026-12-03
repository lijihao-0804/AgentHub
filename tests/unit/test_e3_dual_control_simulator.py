"""Unit tests for E3: Model-backed Grounded Dual-Control User Simulator."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.dual_control_simulator import (
    STOP_TOKEN,
    DualControlUserTools,
    ModelUserSimulator,
    UserToolSpec,
    evaluate_communication_requirements,
)
from packages.evaluation.user_simulator import Turn
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelResponse,
    ModelUsage,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)


def _plan() -> ResolvedModelExecutionPlan:
    profile = ResolvedModelExecutionProfile(
        id=uuid4(),
        workspace_id=uuid4(),
        provider_credential_id=uuid4(),
        provider="openai-compatible",
        model="deepseek-v4.1-flash-1017",
        temperature=Decimal("0"),
        max_tokens=512,
        timeout_seconds=Decimal("30"),
        capabilities=ModelCapabilities(tool_calling=True, streaming=True),
    )
    return ResolvedModelExecutionPlan(primary=profile)


def _ctx() -> WorkspaceExecutionContext:
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="r1", trace_id="t1", user_id=str(uuid4())),
            organization_id=str(uuid4()),
            org_role="ADMIN",
        ),
        workspace_id=str(uuid4()),
        workspace_role="ADMIN",
        permissions=frozenset({"evaluation_run"}),
    )


class _ScriptedGateway:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self._idx = 0

    async def generate_resolved(self, context, plan, request):
        del context, plan, request
        content = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return ModelResponse(
            content=content,
            provider="openai-compatible",
            model="deepseek-v4.1-flash-1017",
            usage=ModelUsage(input_tokens=80, output_tokens=20, total_tokens=100),
        )


@pytest.mark.asyncio
async def test_dual_control_simulator_executes_user_tools_and_stops_on_grounding() -> None:
    device_state = {"airplane_mode": True, "roaming": False, "speed_mbps": 0}

    async def check_status(_args):
        return dict(device_state)

    async def toggle_airplane(_args):
        device_state["airplane_mode"] = False
        device_state["speed_mbps"] = 275
        return {"airplane_mode": False, "speed_mbps": 275, "rating": "excellent"}

    tools = DualControlUserTools(
        [
            UserToolSpec("check_status", "Inspect device network status", check_status),
            UserToolSpec(
                "toggle_airplane", "Disable airplane mode and test speed", toggle_airplane
            ),
        ]
    )
    gateway = _ScriptedGateway(
        [
            # Turn 1: simulator checks device status via user tool, then reports to agent
            '{"action": "user_tool", "tool_name": "check_status", "arguments": {}}',
            '{"action": "reply", "content": "手机目前开启了飞行模式，漫游是关闭的。"}',
            # Turn 2: simulator toggles airplane mode, verifies excellent speed, then stops
            '{"action": "user_tool", "tool_name": "toggle_airplane", "arguments": {}}',
            (
                '{"action": "reply", "content": "已关闭飞行模式，测速 275 Mbps Excellent，'
                f'已解决 {STOP_TOKEN}"}}'
            ),
        ]
    )

    sim = ModelUserSimulator(
        gateway=gateway,
        context=_ctx(),
        model_plan=_plan(),
        opening_text="我在法国，手机显示 No Service。",
        known_info={"name": "John Smith", "phone": "555-123-2002"},
        task_instructions="Only confirm resolution when speed rating is excellent.",
        user_tools=tools,
        max_turns=5,
    )

    assert await sim.opening() == "我在法国，手机显示 No Service。"
    r1 = await sim.respond(transcript=[], agent_message="请先检查手机状态栏和网络设置。")
    assert "飞行模式" in r1
    assert sim.exhausted() is False
    assert len(sim.invocations) == 1
    assert sim.invocations[0]["tool_name"] == "check_status"

    r2 = await sim.respond(
        transcript=[Turn("user", r1)],
        agent_message="请关闭飞行模式并重新测速。",
    )
    assert STOP_TOKEN in r2
    assert sim.stopped_by_user is True
    assert sim.exhausted() is True
    assert device_state["airplane_mode"] is False
    assert len(sim.invocations) == 2
    assert sim.token_usage["input_tokens"] == 320


@pytest.mark.asyncio
async def test_dual_control_simulator_enforces_max_turns_budget() -> None:
    gateway = _ScriptedGateway(['{"action": "reply", "content": "still waiting"}'])
    sim = ModelUserSimulator(
        gateway=gateway,
        context=_ctx(),
        model_plan=_plan(),
        opening_text="Help",
        known_info={},
        task_instructions="Never stop.",
        max_turns=1,
    )
    await sim.respond(transcript=[], agent_message="Checking...")
    stop = await sim.respond(transcript=[], agent_message="Still checking...")
    assert stop == STOP_TOKEN
    assert sim.exhausted() is True


def test_decoupled_communication_requirements_evaluation() -> None:
    ok = evaluate_communication_requirements(
        ["原路退回", "3-5个工作日"],
        ["您的退款 128 元将原路退回，预计 3-5个工作日到账。"],
    )
    assert ok["passed"] is True
    assert ok["coverage"] == 1.0

    partial = evaluate_communication_requirements(
        ["原路退回", "3-5个工作日"],
        ["您的退款 128 元预计 3-5个工作日到账。"],
    )
    assert partial["passed"] is False
    assert partial["missing"] == ["原路退回"]
    assert partial["coverage"] == 0.5
