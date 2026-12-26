"""Phase 4: Customer-service formal E2E (scenario runtime -> evidence -> profile -> gate)."""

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
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationExperimentVariant
from packages.evaluation.policy.service import EvaluationPolicyService
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.scenario_driver import ScriptedScenarioDriver
from packages.evaluation.scenario_runner import ScenarioEvaluationDriver
from packages.evaluation.scoring import EvaluationProfileService, get_template
from packages.model_gateway.contracts import ModelResponse
from packages.tools.models import Customer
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
from tests.integration.test_m7b_experiments import (
    _manager_context,
    _pricing,
    _published_version,
)

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_TURNS = ["Hello, I need help.", "Thanks, that is all."]
_ITEM = {
    "case_key": "support-1",
    "split": "HOLDOUT",
    "category": "MULTI_STEP",
    "input": {
        "task": _TURNS[0],
        "scenario": {
            "schema_version": 1,
            "fixture_kind": "support_customer",
            "user_turns": _TURNS,
        },
    },
    "expected": {
        "steps": [],
        "terminal_status": "SUCCEEDED",
        "scenario": {
            "schema_version": 1,
            "ticket_count": 0,
            "approval_decisions": [],
            "required_tools": [],
            "forbidden_tools": [],
            "reference_answer": "thanks",
            "answer_available": True,
        },
    },
    "tags": ["synthetic"],
    "source_provenance": {"source_kind": "fixture", "source_id": "support-1"},
    "ordinal": 0,
}


@pytest.mark.parametrize("ticket_profile", [False, True])
async def test_customer_service_formal_e2e(db_factory, ticket_profile) -> None:
    from packages.evaluation.scoring.catalog import RECIPES

    config = get_template("CUSTOMER_SERVICE")
    if ticket_profile:
        config = next(r.config() for r in RECIPES if r.key == "SUPPORT_TICKETS")
    async with db_factory() as session:
        base = await _seed(session, label=f"p4c-{uuid4().hex}")
        context = _manager_context(base).model_copy(
            update={
                "execution_origin": "EVALUATION",
                "permissions": _manager_context(base).permissions | {"manage_release"},
            }
        )
        ws, user = base["workspace_id"], base["user"].id
        _, dataset_version = await _published_version(
            session, base, items=[_ITEM], schema_version=2
        )
        pricing = await _pricing(session, base)
        policy_service = EvaluationPolicyService(session)
        policy_version = await policy_service.create_draft(
            workspace_id=ws, created_by=user, name=f"p4c-pol-{uuid4().hex}", mode="READ_ONLY"
        )
        await policy_service.publish(workspace_id=ws, version_id=policy_version.id)
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=ws, created_by=user, name=f"p4c-prof-{uuid4().hex}",
            config=config,
        )
        await profile_service.publish(workspace_id=ws, version_id=profile.id)
        service = ExperimentService(StaticBuildIdentityProvider("e" * 40))
        experiment = await service.create_experiment(
            session,
            context=context,
            name=f"p4c-{uuid4().hex}",
            description=None,
            dataset_version_id=dataset_version.id,
            split="HOLDOUT",
            purpose="RELEASE_GATE",
            budget_policy={"holdout_max_exposures": 10},
            execution_policy_version_id=policy_version.id,
            profile_version_id=profile.id,
        )
        for ordinal in range(2):
            await service.add_variant(
                session,
                context=context,
                experiment_id=experiment.id,
                label=f"variant-{ordinal}",
                agent_version_id=base["version"].id,
                pricing_snapshot_id=pricing.id,
                ordinal=ordinal,
            )
        await service.finalize_experiment(session, context=context, experiment_id=experiment.id)
        run, _ = await service.create_run(session, context=context, experiment_id=experiment.id)

    async def context_factory(_run):
        return context

    async def fixture_factory(ctx):
        async with db_factory() as session:
            customer = Customer(
                workspace_id=ctx.workspace_id,
                customer_ref=f"cust-{uuid4().hex}",
                name="Customer",
            )
            session.add(customer)
            await session.commit()
            return customer.id

    response = ModelResponse(content="You are welcome.", provider="fake", model="frozen-model-a")
    runtime = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _session: ScriptedGateway([response] * 10),
        **run_policies(),
    )
    driver = ScenarioEvaluationDriver(
        ScriptedScenarioDriver(runtime, driver_kind="controlled"),
        context_factory,
        fixture_factory,
    )
    await ExperimentRunner(
        db_factory, driver=driver, build_identity_provider=StaticBuildIdentityProvider("e" * 40)
    ).execute(run_id=run.id, owner="p4c", settings=Settings(testing=True))

    async with db_factory() as session:
        business = list(
            await session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == ws,
                    EvaluationEvidenceRecord.experiment_run_id == run.id,
                    EvaluationEvidenceRecord.kind == "BUSINESS_ASSERTION",
                )
            )
        )
        assert business and business[0].payload_safe_json["success"] is True
        if ticket_profile:
            from types import SimpleNamespace

            from packages.evaluation.models import EvaluationExperimentCaseResult
            from packages.evaluation.scoring.case_profile import evaluate_profile_case

            rows = list(await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.workspace_id == ws,
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                )
            ))
            assert len(rows) == 2
            for row in rows:
                verdict = evaluate_profile_case(
                    SimpleNamespace(**_ITEM), row.observation, config
                )
                assert verdict.task_success == "PASS", verdict
        assessment = (
            await session.scalars(
                select(EvaluationEvidenceAssessment)
                .where(
                    EvaluationEvidenceAssessment.workspace_id == ws,
                    EvaluationEvidenceAssessment.experiment_run_id == run.id,
                )
                .order_by(EvaluationEvidenceAssessment.revision.desc())
            )
        ).first()
        assert assessment is not None
        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=context, run_id=run.id)
        variants = list(
            await session.scalars(
                select(EvaluationExperimentVariant).where(
                    EvaluationExperimentVariant.workspace_id == ws,
                    EvaluationExperimentVariant.experiment_id == run.experiment_id,
                )
            )
        )
        baseline = next(v for v in variants if v.label == "variant-0")
        candidate = next(v for v in variants if v.label == "variant-1")
        comparison = await metrics.create_comparison(
            session, context=context, run_id=run.id,
            baseline_variant_id=baseline.id, candidate_variant_id=candidate.id,
        )
        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session, context=context, name=f"p4c-gate-{uuid4().hex}", description=None,
            policy_json={
                "rules": [{"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}],
                "require_verified": True,
            },
        )
        decision = await gate.create_decision(
            session, context=context, run_id=run.id,
            comparison_id=comparison.id, policy_id=policy.id,
        )
        assert decision.status == "PASS", (decision.reasons, decision.rule_results)
