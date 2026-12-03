"""Unit tests for E4: Hybrid Failure Attribution & Evolution Report."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.evolution import EvolutionTargetLayer
from packages.evaluation.failure_attribution import (
    HybridFailureAttributor,
    build_evolution_report,
)
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelResponse,
    ModelUsage,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)


def _plan() -> ResolvedModelExecutionPlan:
    return ResolvedModelExecutionPlan(
        primary=ResolvedModelExecutionProfile(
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
    )


def _ctx() -> WorkspaceExecutionContext:
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="r1", trace_id="t1", user_id=str(uuid4())),
            organization_id=str(uuid4()),
            org_role="ADMIN",
        ),
        workspace_id=str(uuid4()),
        workspace_role="ADMIN",
        permissions=frozenset({"evaluation_read"}),
    )


class _CountingGateway:
    def __init__(self, response_text: str) -> None:
        self.calls = 0
        self.response_text = response_text

    async def generate_resolved(self, context, plan, request):
        del context, plan, request
        self.calls += 1
        return ModelResponse(
            content=self.response_text,
            provider="openai-compatible",
            model="deepseek-v4.1-flash-1017",
            usage=ModelUsage(input_tokens=100, output_tokens=40, total_tokens=140),
        )


@pytest.mark.asyncio
async def test_rule_prefilter_skips_llm_for_structural_failure() -> None:
    gateway = _CountingGateway("{}")
    attributor = HybridFailureAttributor(gateway=gateway, context=_ctx(), model_plan=_plan())

    rec = await attributor.attribute_case(
        case_key="case-forbidden-tool",
        expected={"forbidden_tools": ["drop_table"]},
        observation={
            "trajectory_version": "trajectory-v1",
            "tool_calls": [{"identity": "drop_table", "step_index": 3}],
            "terminal_status": "SUCCEEDED",
        },
        task_success=False,
    )
    assert gateway.calls == 0  # Zero LLM cost for structural failure
    assert rec.source == "RULE"
    assert rec.error_category == "FORBIDDEN_TOOL_CALL"
    assert rec.first_error_step_index == 3
    assert rec.target_layer == EvolutionTargetLayer.HARNESS_OR_TOOL


@pytest.mark.asyncio
async def test_silent_failure_uses_semantic_attributor_and_builds_evolution_proposals() -> None:
    gateway = _CountingGateway(
        '{"error_category": "USER_FEEDBACK_ERROR", "first_error_step_index": 4, '
        '"evidence_sufficient": true, "direct_error": "Reported wrong refund amount", '
        '"root_cause_hypothesis": "Agent misread tool output currency", '
        '"downstream_symptoms": ["Customer received incorrect ETA"], "confidence": 0.9}'
    )
    attributor = HybridFailureAttributor(gateway=gateway, context=_ctx(), model_plan=_plan())

    passing = await attributor.attribute_case(
        case_key="case-ok-1",
        expected={},
        observation={"trajectory_version": "trajectory-v1", "terminal_status": "SUCCEEDED"},
        task_success=True,
    )
    silent_fail = await attributor.attribute_case(
        case_key="case-silent-1",
        expected={"answer": "Refund 128 CNY"},
        observation={
            "trajectory_version": "trajectory-v1",
            "tool_calls": [{"identity": "get_refund", "step_index": 2}],
            "terminal_status": "SUCCEEDED",
        },
        task_success=False,
    )

    assert gateway.calls == 1
    assert silent_fail.source == "SEMANTIC_MODEL"
    assert silent_fail.error_category == "USER_FEEDBACK_ERROR"
    assert silent_fail.first_error_step_index == 4
    assert silent_fail.target_layer == EvolutionTargetLayer.PROMPT_OR_SKILL

    report = build_evolution_report([passing, silent_fail])
    assert report["failed_cases"] == 1
    assert report["semantic_attributed_count"] == 1
    assert len(report["proposals"]) == 1
    assert report["proposals"][0]["target_layer"] == "PROMPT_OR_SKILL"
    assert report["proposals"][0]["regression_guard_ids"] == ["case-ok-1"]
