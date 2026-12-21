"""FINAL-20: gate rules consume the Profile metric values (negative cases)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import AgentRuntimeEvaluationDriver, ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService, get_template
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7b_experiments import _manager_context
from tests.integration.test_m7ef_ablation_release_gate import _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_RESPONSE = ModelResponse(
    content="wrong-answer",
    provider="fake",
    model="frozen-model-a",
    usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0),
)
_CORRECT = ModelResponse(
    content="answer-holdout",
    provider="fake",
    model="frozen-model-a",
    usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0),
)


async def test_gate_uses_profile_metric_and_fails_required_case(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"gate-neg-{uuid4().hex}")
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=base["workspace_id"], created_by=base["user"].id,
            name=f"fact-{uuid4().hex}", config=get_template("FACT_QA"),
        )
        await profile_service.publish(workspace_id=base["workspace_id"], version_id=profile.id)
        run, baseline, candidate, context = await _release_run(
            session, base, category="KNOWLEDGE_QA", profile_version_id=profile.id
        )

    async def context_factory(_run):
        return _manager_context(base)

    await ExperimentRunner(
        db_factory,
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
        driver=AgentRuntimeEvaluationDriver(
            AgentRunService(
                db_factory,
                model_gateway_factory=lambda _s: ScriptedGateway(
                    [_RESPONSE, _RESPONSE, _CORRECT, _CORRECT]
                ),
                **run_policies(),
            ),
            context_factory,
        ),
    ).execute(run_id=run.id, owner="gate-neg", settings=Settings(testing=True))
    async with db_factory() as session:
        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=context, run_id=run.id)
        comparison = await metrics.create_comparison(
            session, context=context, run_id=run.id,
            baseline_variant_id=baseline.id, candidate_variant_id=candidate.id,
        )
        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session, context=context, name=f"neg-gate-{uuid4().hex}", description=None,
            policy_json={
                "rules": [
                    {
                        "metric": "profile_task_success_rate",
                        "rule": "MIN_VALUE",
                        "threshold": 0.5,
                        "required": True,
                    }
                ]
            },
        )
        decision = await gate.create_decision(
            session, context=context, run_id=run.id,
            comparison_id=comparison.id, policy_id=policy.id,
        )
    assert decision.status == "FAIL", (decision.reasons, decision.rule_results)
    assert any("profile_task_success_rate:FAIL" in reason for reason in decision.reasons)
