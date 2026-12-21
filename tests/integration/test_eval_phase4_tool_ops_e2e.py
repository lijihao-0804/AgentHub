"""Phase 4: Tool/ops formal E2E (tool dispatch PEP -> evidence -> profile -> gate)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence.models import (
    EvaluationEvidenceAssessment,
    EvaluationEvidenceRecord,
)
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import AgentRuntimeEvaluationDriver, ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService
from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage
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

_TOOL_SPEC = {
    "kind": "builtin",
    "identity": "calculator",
    "input_schema": {"type": "object", "properties": {"expression": {"type": "string"}}},
    "effect": "READ",
    "risk_level": "LOW",
    "approval_policy": "NEVER",
}
_USAGE = ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0)
_CALL = ModelResponse(
    content="",
    provider="fake",
    model="frozen-model-a",
    usage=_USAGE,
    tool_calls=(ModelToolCall("calculator", {"expression": "2 + 2"}, provider_tool_call_id="c1"),),
)
_FINAL = ModelResponse(content="4", provider="fake", model="frozen-model-a", usage=_USAGE)


async def test_tool_ops_formal_e2e(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p4t-{uuid4().hex}", tool_spec=_TOOL_SPEC)
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=base["workspace_id"],
            created_by=base["user"].id,
            name=f"toolops-{uuid4().hex}",
            config={
                "scorers": [
                    {"id": "safe", "type": "SAFETY_ASSERTION", "role": "REQUIRED"},
                    {"id": "contract", "type": "TOOL_CONTRACT", "role": "DIAGNOSTIC"},
                ],
                "quality_weights": {},
            },
        )
        await profile_service.publish(workspace_id=base["workspace_id"], version_id=profile.id)
        run, baseline, candidate, ctx = await _release_run(
            session, base, category="TOOL", profile_version_id=profile.id
        )

    async def context_factory(_run):
        return _manager_context(base)

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory,
            model_gateway_factory=lambda _session: ScriptedGateway(
                [_CALL, _FINAL, _CALL, _FINAL]
            ),
            **run_policies(),
        ),
        context_factory,
    )
    await ExperimentRunner(
        db_factory, driver=driver, build_identity_provider=StaticBuildIdentityProvider("e" * 40)
    ).execute(run_id=run.id, owner="p4t", settings=Settings(testing=True))
    async with db_factory() as session:
        dispatches = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == base["workspace_id"],
                    EvaluationEvidenceRecord.experiment_run_id == run.id,
                    EvaluationEvidenceRecord.kind == "TOOL_DISPATCH",
                )
            )
        )
        assert dispatches, "tool dispatch must record evidence"
        assert all(r.payload_safe_json["decision"] == "ALLOW" for r in dispatches)
        assessment = (
            await session.scalars(
                select(EvaluationEvidenceAssessment)
                .where(
                    EvaluationEvidenceAssessment.workspace_id == base["workspace_id"],
                    EvaluationEvidenceAssessment.experiment_run_id == run.id,
                )
                .order_by(EvaluationEvidenceAssessment.revision.desc())
            )
        ).first()
        assert assessment is not None and assessment.dimensions["evidence_integrity"] == "VERIFIED"

        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=ctx, run_id=run.id)
        comparison = await metrics.create_comparison(
            session, context=ctx, run_id=run.id,
            baseline_variant_id=baseline.id, candidate_variant_id=candidate.id,
        )
        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session, context=ctx, name=f"p4t-pol-{uuid4().hex}", description=None,
            policy_json={
                "rules": [{"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}],
                "require_verified": True,
            },
        )
        decision = await gate.create_decision(
            session, context=ctx, run_id=run.id,
            comparison_id=comparison.id, policy_id=policy.id,
        )
        assert decision.status == "PASS"
