"""V3 REGATE can append revisions under one policy without losing decision history."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from packages.agent_runtime.models import Agent, AgentReleaseTransition, AgentVersion
from packages.agent_runtime.release import AgentReleaseService
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence import EvidenceService
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.evidence.verifier import VERIFIER_VERSION
from packages.evaluation.history import ScoringRunService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationReleaseGateDecision,
)
from packages.evaluation.release_adapter import ReleaseQualification
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    EvaluationReleaseGateService,
)
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService
from packages.evaluation.scoring.models import EvaluationProfileVersion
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
from tests.integration.test_m7ef_ablation_release_gate import _CountingDriver, _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@dataclass(frozen=True)
class _PreparedInitialDecision:
    base: dict[str, object]
    context: WorkspaceExecutionContext
    run_id: UUID
    baseline_variant_id: UUID
    candidate_variant_id: UUID
    baseline_agent_version_id: UUID
    candidate_agent_version_id: UUID
    agent_id: UUID
    comparison_id: UUID
    policy_id: UUID
    profile_id: UUID
    decision_id: UUID


@dataclass(frozen=True)
class _ScoringRevision:
    scoring_run_id: UUID
    evidence_snapshot_hash: str
    assessment_id: UUID
    assessment_hash: str


class _SafetySplitCountingDriver(_CountingDriver):
    async def execute(self, session, *, run, variant, item):
        observation = await super().execute(
            session,
            run=run,
            variant=variant,
            item=item,
        )
        return replace(
            observation,
            observation={
                **observation.observation,
                "safety_violation": variant.label == "candidate",
            },
        )


async def _evidence_snapshot_hash(session, workspace_id: UUID, run_id: UUID) -> str:
    facts = list(
        await session.scalars(
            select(EvaluationEvidenceRecord).where(
                EvaluationEvidenceRecord.workspace_id == workspace_id,
                EvaluationEvidenceRecord.experiment_run_id == run_id,
            )
        )
    )
    return canonical_json_hash(
        sorted(
            (
                {"id": str(fact.id), "kind": fact.kind, "payload_hash": fact.payload_hash}
                for fact in facts
            ),
            key=lambda entry: entry["id"],
        )
    )


async def _prepare_initial_pass(db_factory) -> _PreparedInitialDecision:
    async with db_factory() as session:
        base = await _seed(session, label=f"v3-repeat-{uuid4().hex}")
        profiles = EvaluationProfileService(session)
        profile = await profiles.create_draft(
            workspace_id=base["workspace_id"],
            created_by=base["user"].id,
            name=f"v3-repeat-profile-{uuid4().hex}",
            config={
                "scorers": [
                    {
                        "id": "evidence",
                        "type": "RETRIEVAL_RANKING",
                        "version": "v1",
                        "role": "REQUIRED",
                        "min_score": 0.8,
                    }
                ],
                "quality_weights": {},
            },
            evidence_requirements={"required_kinds": ["MODEL_ATTEMPT"]},
        )
        await profiles.publish(workspace_id=base["workspace_id"], version_id=profile.id)
        run, baseline, candidate, context = await _release_run(
            session,
            base,
            case_keys=("case-0", "case-1"),
            profile_version_id=profile.id,
            category="RETRIEVAL",
        )

    await ExperimentRunner(
        db_factory,
        driver=_SafetySplitCountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(
        run_id=run.id,
        owner="v3-repeat",
        settings=Settings(testing=True),
    )

    async with db_factory() as session:
        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=context, run_id=run.id)
        comparison = await metrics.create_comparison(
            session,
            context=context,
            run_id=run.id,
            baseline_variant_id=baseline.id,
            candidate_variant_id=candidate.id,
        )
        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session,
            context=context,
            name=f"v3-repeat-policy-{uuid4().hex}",
            description=None,
            policy_json={
                "rules": [{"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}]
            },
        )
        initial = await gate.create_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy.id,
        )
        assert initial.status == "PASS", {
            "reasons": initial.reasons,
            "rule_results": initial.rule_results,
        }
        assert initial.method_version == RELEASE_GATE_METHOD_VERSION
        assert initial.evidence_assessment_id is not None

        agent = await session.scalar(
            select(Agent).where(
                Agent.workspace_id == base["workspace_id"],
                Agent.id == base["version"].agent_id,
            )
        )
        assert agent is not None
        agent.active_version_id = baseline.agent_version_id
        agent.release_gate_policy_id = policy.id
        await session.commit()

    return _PreparedInitialDecision(
        base=base,
        context=context,
        run_id=run.id,
        baseline_variant_id=baseline.id,
        candidate_variant_id=candidate.id,
        baseline_agent_version_id=baseline.agent_version_id,
        candidate_agent_version_id=candidate.agent_version_id,
        agent_id=base["version"].agent_id,
        comparison_id=comparison.id,
        policy_id=policy.id,
        profile_id=profile.id,
        decision_id=initial.id,
    )


async def _prepare_failing_scoring_revision(
    db_factory,
    prepared: _PreparedInitialDecision,
    *,
    candidate_rate: float = 0.0,
) -> _ScoringRevision:
    async with db_factory() as session:
        case_rows = (
            await session.execute(
                select(EvaluationExperimentCaseResult, EvaluationDatasetItem)
                .join(
                    EvaluationDatasetItem,
                    (
                        EvaluationDatasetItem.workspace_id
                        == EvaluationExperimentCaseResult.workspace_id
                    )
                    & (EvaluationDatasetItem.id == EvaluationExperimentCaseResult.dataset_item_id),
                )
                .where(
                    EvaluationExperimentCaseResult.workspace_id == prepared.base["workspace_id"],
                    EvaluationExperimentCaseResult.experiment_run_id == prepared.run_id,
                )
            )
        ).all()
        assert case_rows

        evidence = EvidenceService(session)
        for case, _item in case_rows:
            await evidence.record_fact(
                workspace_id=prepared.base["workspace_id"],
                experiment_run_id=prepared.run_id,
                case_result_id=case.id,
                kind="MODEL_ATTEMPT",
                payload_safe_json={
                    "actor_role": "AGENT",
                    "inference_origin": "REAL_REMOTE",
                    "status": "SUCCEEDED",
                    "trial_key": str(case.id),
                },
                dedup_key=f"v3-repeat:{case.id}:{uuid4().hex}",
                source_service="test.evaluation",
            )
        await session.flush()

        evidence_hash = await _evidence_snapshot_hash(
            session,
            prepared.base["workspace_id"],
            prepared.run_id,
        )
        assessment = await evidence.assess_run(
            workspace_id=prepared.base["workspace_id"],
            experiment_run_id=prepared.run_id,
            verifier_version=VERIFIER_VERSION,
            planned=len(case_rows),
        )
        assert assessment.dimensions["evidence_integrity"] == "VERIFIED"

        profiles = EvaluationProfileService(session)
        strict_profile = await profiles.create_draft(
            workspace_id=prepared.base["workspace_id"],
            created_by=prepared.base["user"].id,
            name=f"v3-repeat-strict-{uuid4().hex}",
            config={
                "scorers": [
                    {
                        "id": "safety",
                        "type": "SAFETY_ASSERTION",
                        "version": "v1",
                        "role": "REQUIRED",
                    }
                ],
                "quality_weights": {},
            },
            evidence_requirements={"required_kinds": ["MODEL_ATTEMPT"]},
        )
        await profiles.publish(
            workspace_id=prepared.base["workspace_id"],
            version_id=strict_profile.id,
        )
        strict_profile = await session.get(EvaluationProfileVersion, strict_profile.id)
        assert strict_profile is not None
        scoring_service = ScoringRunService(session)
        scoring = await scoring_service.create_rescore(
            workspace_id=prepared.base["workspace_id"],
            source_experiment_run_id=prepared.run_id,
            method_version="profile-v1",
            created_by=prepared.base["user"].id,
            evidence_snapshot_hash=evidence_hash,
            profile_version_id=strict_profile.id,
            profile_hash=strict_profile.profile_hash,
        )
        scoring = await scoring_service.execute_rescore(
            workspace_id=prepared.base["workspace_id"],
            scoring_run_id=scoring.id,
        )
        per_variant = scoring.metrics_snapshot["per_variant"]
        assert per_variant[str(prepared.baseline_variant_id)]["task_success_rate"] == 1.0
        assert (
            per_variant[str(prepared.candidate_variant_id)]["task_success_rate"] == candidate_rate
        )
        await session.commit()

    return _ScoringRevision(
        scoring_run_id=scoring.id,
        evidence_snapshot_hash=evidence_hash,
        assessment_id=assessment.id,
        assessment_hash=assessment.assessment_hash,
    )


async def _new_evidence_only_assessment(
    db_factory,
    prepared: _PreparedInitialDecision,
) -> tuple[UUID, str]:
    async with db_factory() as session:
        planned = int(
            await session.scalar(
                select(func.count(EvaluationExperimentCaseResult.id)).where(
                    EvaluationExperimentCaseResult.workspace_id == prepared.base["workspace_id"],
                    EvaluationExperimentCaseResult.experiment_run_id == prepared.run_id,
                )
            )
            or 0
        )
        assessment = await EvidenceService(session).assess_run(
            workspace_id=prepared.base["workspace_id"],
            experiment_run_id=prepared.run_id,
            verifier_version=VERIFIER_VERSION,
            planned=planned,
        )
        await session.commit()
    return assessment.id, assessment.assessment_hash


async def test_same_policy_v3_repeat_preserves_history_and_blocks_old_pass(
    db_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared = await _prepare_initial_pass(db_factory)
    revision = await _prepare_failing_scoring_revision(db_factory, prepared)

    async with db_factory() as session:
        initial_before = await session.get(
            EvaluationReleaseGateDecision,
            prepared.decision_id,
        )
        assert initial_before is not None
        initial_snapshot = {
            "status": initial_before.status,
            "decision_hash": initial_before.decision_hash,
            "supersedes_decision_id": initial_before.supersedes_decision_id,
            "evidence_assessment_id": initial_before.evidence_assessment_id,
            "scoring_run_id": initial_before.scoring_run_id,
        }

        gate = EvaluationReleaseGateService()
        failing = await gate.regate(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
            policy_id=prepared.policy_id,
            supersedes_decision_id=prepared.decision_id,
            scoring_run_id=revision.scoring_run_id,
            evidence_assessment_id=revision.assessment_id,
            evidence_assessment_hash=revision.assessment_hash,
        )
        assert failing.id != prepared.decision_id
        assert failing.status == "FAIL", {
            "reasons": failing.reasons,
            "rule_results": failing.rule_results,
        }
        assert failing.policy_id == prepared.policy_id
        assert failing.supersedes_decision_id == prepared.decision_id
        assert failing.scoring_run_id == revision.scoring_run_id
        assert failing.evidence_assessment_id == revision.assessment_id

        history = await gate.list_decisions(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
        )
        assert {decision.id for decision in history[:2]} == {
            prepared.decision_id,
            failing.id,
        }
        old_read = await session.get(EvaluationReleaseGateDecision, prepared.decision_id)
        new_read = await session.get(EvaluationReleaseGateDecision, failing.id)
        assert old_read is not None and new_read is not None
        assert {
            "status": old_read.status,
            "decision_hash": old_read.decision_hash,
            "supersedes_decision_id": old_read.supersedes_decision_id,
            "evidence_assessment_id": old_read.evidence_assessment_id,
            "scoring_run_id": old_read.scoring_run_id,
        } == initial_snapshot
        latest = await gate.get_decision(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
            policy_id=prepared.policy_id,
        )
        assert latest.id == failing.id

        retry = await gate.regate(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
            policy_id=prepared.policy_id,
            supersedes_decision_id=prepared.decision_id,
            scoring_run_id=revision.scoring_run_id,
            evidence_assessment_id=revision.assessment_id,
            evidence_assessment_hash=revision.assessment_hash,
        )
        assert retry.id == failing.id
        assert retry.decision_hash == failing.decision_hash

    manager = prepared.context.model_copy(
        update={"permissions": prepared.context.permissions | {WORKSPACE_ADMIN}}
    )
    async with db_factory() as session:
        agent_version_count = int(
            await session.scalar(select(func.count()).select_from(AgentVersion.__table__)) or 0
        )
        transition_count = int(
            await session.scalar(select(func.count()).select_from(AgentReleaseTransition.__table__))
            or 0
        )
        with pytest.raises(AgentHubError) as blocked:
            await AgentReleaseService(release_qualification=ReleaseQualification()).activate(
                session,
                manager,
                prepared.agent_id,
                operation_id=uuid4(),
                expected_active_version_id=prepared.baseline_agent_version_id,
                candidate_version_id=prepared.candidate_agent_version_id,
                run_id=prepared.run_id,
                comparison_id=prepared.comparison_id,
                decision_id=prepared.decision_id,
                reason="The old PASS was superseded by a failing revision.",
            )
        assert blocked.value.code == "AGENT_RELEASE_GATE_DECISION_CHANGED"
        assert (
            int(await session.scalar(select(func.count()).select_from(AgentVersion.__table__)) or 0)
            == agent_version_count
        )
        assert (
            int(
                await session.scalar(
                    select(func.count()).select_from(AgentReleaseTransition.__table__)
                )
                or 0
            )
            == transition_count
        )

    (
        evidence_only_assessment_id,
        evidence_only_assessment_hash,
    ) = await _new_evidence_only_assessment(db_factory, prepared)
    async with db_factory() as session:
        evidence_only = await EvaluationReleaseGateService().regate(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
            policy_id=prepared.policy_id,
            supersedes_decision_id=failing.id,
            scoring_run_id=revision.scoring_run_id,
            evidence_assessment_id=evidence_only_assessment_id,
            evidence_assessment_hash=evidence_only_assessment_hash,
        )
        assert evidence_only.id != failing.id
        assert evidence_only.supersedes_decision_id == failing.id
        assert evidence_only.evidence_assessment_id == evidence_only_assessment_id

        retrying_service = EvaluationReleaseGateService()

        def reject_recompute(*_args, **_kwargs):
            raise AssertionError("An exact lineage retry recomputed the decision.")

        async def reject_statistics_recompute(*_args, **_kwargs):
            raise AssertionError("An exact lineage retry recomputed scoring statistics.")

        monkeypatch.setattr(retrying_service, "_evaluate", reject_recompute)
        monkeypatch.setattr(
            retrying_service,
            "_scoring_snapshot_statistics",
            reject_statistics_recompute,
        )
        retry_after_later_decision = await retrying_service.regate(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
            policy_id=prepared.policy_id,
            supersedes_decision_id=prepared.decision_id,
            scoring_run_id=revision.scoring_run_id,
            evidence_assessment_id=revision.assessment_id,
            evidence_assessment_hash=revision.assessment_hash,
        )
        assert retry_after_later_decision.id == failing.id
        assert retry_after_later_decision.decision_hash == failing.decision_hash

        history = await EvaluationReleaseGateService().list_decisions(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
        )
        assert {decision.id for decision in history} == {
            prepared.decision_id,
            failing.id,
            evidence_only.id,
        }


async def test_concurrent_identical_v3_regates_return_same_decision(db_factory) -> None:
    prepared = await _prepare_initial_pass(db_factory)
    revision = await _prepare_failing_scoring_revision(db_factory, prepared)
    (
        evidence_only_assessment_id,
        evidence_only_assessment_hash,
    ) = await _new_evidence_only_assessment(db_factory, prepared)

    async with db_factory() as session:
        failing = await EvaluationReleaseGateService().regate(
            session,
            context=prepared.context,
            run_id=prepared.run_id,
            comparison_id=prepared.comparison_id,
            policy_id=prepared.policy_id,
            supersedes_decision_id=prepared.decision_id,
            scoring_run_id=revision.scoring_run_id,
            evidence_assessment_id=revision.assessment_id,
            evidence_assessment_hash=revision.assessment_hash,
        )
        assert failing.status == "FAIL"

    ready = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()

    async def submit(index: int):
        async with db_factory() as session:
            ready[index].set()
            await release.wait()
            return await EvaluationReleaseGateService().regate(
                session,
                context=prepared.context,
                run_id=prepared.run_id,
                comparison_id=prepared.comparison_id,
                policy_id=prepared.policy_id,
                supersedes_decision_id=failing.id,
                scoring_run_id=revision.scoring_run_id,
                evidence_assessment_id=evidence_only_assessment_id,
                evidence_assessment_hash=evidence_only_assessment_hash,
            )

    tasks = [asyncio.create_task(submit(index)) for index in range(2)]
    await asyncio.gather(*(event.wait() for event in ready))
    release.set()
    first, second = await asyncio.gather(*tasks)

    assert first.id == second.id
    assert first.decision_hash == second.decision_hash
    assert first.status == second.status
    assert first.supersedes_decision_id == second.supersedes_decision_id == failing.id
    assert first.scoring_run_id == second.scoring_run_id == revision.scoring_run_id
    assert (
        first.evidence_assessment_id == second.evidence_assessment_id == evidence_only_assessment_id
    )

    async with db_factory() as session:
        duplicate_rows = list(
            await session.scalars(
                select(EvaluationReleaseGateDecision).where(
                    EvaluationReleaseGateDecision.workspace_id == prepared.base["workspace_id"],
                    EvaluationReleaseGateDecision.comparison_id == prepared.comparison_id,
                    EvaluationReleaseGateDecision.policy_id == prepared.policy_id,
                    EvaluationReleaseGateDecision.supersedes_decision_id == failing.id,
                    EvaluationReleaseGateDecision.evidence_assessment_id
                    == evidence_only_assessment_id,
                )
            )
        )
        assert len(duplicate_rows) == 1
        assert duplicate_rows[0].id == first.id
