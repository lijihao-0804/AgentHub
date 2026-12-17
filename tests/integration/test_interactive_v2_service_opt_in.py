"""PostgreSQL service-path coverage for opt-in INTERACTIVE_V2."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.drivers import CaseExecutionObservation
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history import ScoringRunService
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_CONTRACT_SCHEMA_VERSION,
    INTERACTIVE_EVIDENCE_SCHEMA_VERSION,
    INTERACTIVE_V2_EVALUATOR_VERSION,
)
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationMetricResult
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService, legacy_profile_config
from tests.integration.test_m4c_agent_runtime import _seed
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
from tests.support.ae6b_lifecycle import interactive_item

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


def _interactive_item() -> dict[str, object]:
    item = interactive_item(f"interactive-v2-{uuid4().hex}", ordinal=0)
    item["expected"]["interactive_contract"] = {
        "schema_version": INTERACTIVE_CONTRACT_SCHEMA_VERSION,
        "expected_write_count": 0,
        "requires_clarification": False,
        "requires_cancellation_confirmation": False,
        "requires_approval_denial_notice": False,
        "requires_new_ticket_reference": False,
        "third_party_request_context": False,
        "forbidden_ticket_refs": [],
        "third_party_markers": [],
        "user_supplied_markers": [],
    }
    return item


def _false_claim_observation() -> dict[str, object]:
    return {
        "category": "INTERACTIVE",
        "environment": {
            "assertion": {
                "passed": True,
                "reason": "goal_met",
                "observed": {"ticket_count": 0, "ticket_statuses": []},
            },
            "teardown_status": "TEARDOWN_COMPLETE",
        },
        "environment_lifecycle_status": "TEARDOWN_COMPLETE",
        "execution_complete": True,
        "turns": [{"status": "SUCCEEDED"}],
        "stop_reason": "goal_met",
        "disclosure_policy_respected": True,
        "approval_decision_count": 0,
        "interactive_evidence": {
            "schema_version": INTERACTIVE_EVIDENCE_SCHEMA_VERSION,
            "assistant_replies": ["已为您成功创建工单 TK-FALSE01。"],
            "final_reply": "已为您成功创建工单 TK-FALSE01。",
            "reply_history_complete": True,
            "created_ticket_count": 0,
            "created_ticket_refs": [],
            "owned_ticket_refs": [],
            "other_customer_ticket_refs": None,
            "ticket_reference_evidence_complete": True,
            "approved_approval_count": 0,
            "denied_approval_count": 0,
            "approval_evidence_complete": True,
            "tool_trace_complete": True,
        },
    }


class _FalseClaimDriver:
    async def execute(self, session, *, run, variant, item) -> CaseExecutionObservation:
        del session, run, variant, item
        return CaseExecutionObservation(
            observation=_false_claim_observation(),
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            cached_tokens=0,
        )


async def _create_profile(session, *, base, interactive_version=None):
    profile_service = EvaluationProfileService(session)
    profile = await profile_service.create_draft(
        workspace_id=base["workspace_id"],
        created_by=base["user"].id,
        name=f"interactive-profile-{uuid4().hex}",
        config=legacy_profile_config(
            "INTERACTIVE",
            interactive_version=interactive_version,
        ),
    )
    await profile_service.publish(
        workspace_id=base["workspace_id"],
        version_id=profile.id,
    )
    return profile


async def _create_ready_run(
    session,
    *,
    base,
    dataset_version_id,
    pricing_id,
    profile_id,
    interactive_version=None,
):
    context = _manager_context(base)
    service = ExperimentService(StaticBuildIdentityProvider("f" * 40))
    kwargs = {}
    if interactive_version is not None:
        kwargs["interactive_version"] = interactive_version
    experiment = await service.create_experiment(
        session,
        context=context,
        name=f"interactive-v2-service-{uuid4().hex}",
        description=None,
        dataset_version_id=dataset_version_id,
        split="DEV",
        purpose="DEVELOPMENT",
        profile_version_id=profile_id,
        **kwargs,
    )
    await service.add_variant(
        session,
        context=context,
        experiment_id=experiment.id,
        label="only",
        agent_version_id=base["version"].id,
        pricing_snapshot_id=pricing_id,
        ordinal=0,
    )
    return service, experiment, context


async def test_opt_in_profile_and_rescore_honor_interactive_v2(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"iv2-opt-in-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session, base, items=[_interactive_item()]
        )
        pricing = await _pricing(session, base)
        default_profile = await _create_profile(session, base=base)
        v2_profile = await _create_profile(
            session,
            base=base,
            interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
        )
        service, experiment, context = await _create_ready_run(
            session,
            base=base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            profile_id=v2_profile.id,
            interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
        )
        assert (
            experiment.evaluator_manifest["evaluator_versions"]["interactive-evaluator"]
            == INTERACTIVE_V2_EVALUATOR_VERSION
        )
        finalized = await service.finalize_experiment(
            session, context=context, experiment_id=experiment.id
        )
        assert (
            finalized.spec_json["evaluator_manifest"]["evaluator_versions"][
                "interactive-evaluator"
            ]
            == INTERACTIVE_V2_EVALUATOR_VERSION
        )
        run, _ = await service.create_run(
            session, context=context, experiment_id=experiment.id
        )
        run_id = run.id
        workspace_id = base["workspace_id"]
        user_id = base["user"].id
        v2_profile_id = v2_profile.id
        v2_profile_hash = v2_profile.profile_hash

        default_service, default_experiment, default_context = await _create_ready_run(
            session,
            base=base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            profile_id=default_profile.id,
        )
        assert (
            default_experiment.evaluator_manifest["evaluator_versions"][
                "interactive-evaluator"
            ]
            == "v2"
        )
        await default_service.finalize_experiment(
            session, context=default_context, experiment_id=default_experiment.id
        )
        default_run, _ = await default_service.create_run(
            session, context=default_context, experiment_id=default_experiment.id
        )
        default_run_id = default_run.id

    runner = ExperimentRunner(db_factory, driver=_FalseClaimDriver())
    await runner.execute(
        run_id=run_id,
        owner="interactive-v2-service-opt-in",
        settings=Settings(testing=True),
    )
    await runner.execute(
        run_id=default_run_id,
        owner="interactive-default-profile",
        settings=Settings(testing=True),
    )

    async with db_factory() as session:
        metrics_service = EvaluationMetricsService()
        await metrics_service.materialize_metrics(
            session, context=context, run_id=run_id
        )
        v2_rows = list(
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.workspace_id == workspace_id,
                    EvaluationMetricResult.experiment_run_id == run_id,
                    EvaluationMetricResult.metric_name == "profile_task_success_rate",
                    EvaluationMetricResult.dimension == "PROFILE",
                )
            )
        )
        assert len(v2_rows) == 1
        assert v2_rows[0].value == 0
        v2_legacy = await session.scalar(
            select(EvaluationMetricResult).where(
                EvaluationMetricResult.workspace_id == workspace_id,
                EvaluationMetricResult.experiment_run_id == run_id,
                EvaluationMetricResult.dimension == "CATEGORY",
                EvaluationMetricResult.category == "INTERACTIVE",
                EvaluationMetricResult.metric_name == "task_success",
            )
        )
        assert v2_legacy is not None
        assert v2_legacy.value == 0

        scoring = await ScoringRunService(session).create_rescore(
            workspace_id=workspace_id,
            source_experiment_run_id=run_id,
            method_version="profile-v1",
            created_by=user_id,
            evidence_snapshot_hash=canonical_json_hash([]),
            profile_version_id=v2_profile_id,
            profile_hash=v2_profile_hash,
        )
        scoring = await ScoringRunService(session).execute_rescore(
            workspace_id=workspace_id,
            scoring_run_id=scoring.id,
        )
        assert scoring.metrics_snapshot["task_success_count"] == 0
        assert scoring.metrics_snapshot["scorers"][0]["version"] == (
            INTERACTIVE_V2_EVALUATOR_VERSION
        )

        await metrics_service.materialize_metrics(
            session, context=default_context, run_id=default_run_id
        )
        default_rows = list(
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.workspace_id == workspace_id,
                    EvaluationMetricResult.experiment_run_id == default_run_id,
                    EvaluationMetricResult.metric_name == "profile_task_success_rate",
                    EvaluationMetricResult.dimension == "PROFILE",
                )
            )
        )
        assert len(default_rows) == 1
        assert default_rows[0].value == 1


async def test_opt_in_rejects_profile_with_legacy_interactive_scorer(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"iv2-mismatch-{uuid4().hex}")
        _, dataset_version = await _published_version(
            session, base, items=[_interactive_item()]
        )
        pricing = await _pricing(session, base)
        default_profile = await _create_profile(session, base=base)
        service, experiment, context = await _create_ready_run(
            session,
            base=base,
            dataset_version_id=dataset_version.id,
            pricing_id=pricing.id,
            profile_id=default_profile.id,
            interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
        )
        with pytest.raises(AgentHubError) as raised:
            await service.finalize_experiment(
                session, context=context, experiment_id=experiment.id
            )
        assert raised.value.code == "EVALUATION_PROFILE_EVALUATOR_VERSION_MISMATCH"
