"""F12/F13: qualify a real holdout and activate against persisted v1 pins."""

from uuid import uuid4

import pytest

from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.release import AgentReleaseService
from packages.control_plane.rbac import MANAGE_RELEASE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentRun
from packages.evaluation.release_adapter import ReleaseQualification
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner
from packages.knowledge.models import KnowledgeBase
from packages.knowledge.snapshots import KnowledgeSnapshotService
from tests.integration.test_agent_release_activation import _VerifiedCountingDriver
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7b_experiments import _manager_context, _revision
from tests.integration.test_m7ef_ablation_release_gate import (
    _release_run,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    db_factory as db_factory,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    migrated_database as migrated_database,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    pytestmark as pytestmark,
)


async def _pinned_baseline(session, base, context):
    original = base["version"]
    kb = KnowledgeBase(workspace_id=original.workspace_id, name="Synthetic release KB")
    session.add(kb)
    await session.flush()
    await _revision(session, base, kb)
    pin = await KnowledgeSnapshotService().create_current_snapshot(session, context, kb.id)
    assert pin.item_count == 1
    raw = {
        **original.resolved_spec,
        "retrieval": {
            "knowledge_binding_mode": "PINNED",
            "knowledge_snapshot_ids": [str(pin.snapshot_id)],
            "knowledge_snapshots": [
                {"snapshot_id": str(pin.snapshot_id), "snapshot_hash": pin.content_hash}
            ],
        },
    }
    version = AgentVersion(
        workspace_id=original.workspace_id,
        agent_id=original.agent_id,
        version_number=original.version_number + 1,
        spec_schema_version=1,
        resolved_spec=raw,
        resolved_spec_hash=canonical_json_hash(raw),
        created_by=original.created_by,
    )
    session.add(version)
    await session.commit()
    return version, pin


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [True, False], ids=["F12-build-drift", "F13-v1-pinned"])
async def test_activate_frozen_holdout(db_factory, drift):
    releases = AgentReleaseService(release_qualification=ReleaseQualification())
    gate = EvaluationReleaseGateService()
    async with db_factory() as session:
        base = await _seed(session, label=f"accept12-8-{uuid4().hex}")
        manager = _manager_context(base)
        owner = manager.model_copy(update={"permissions": manager.permissions | {MANAGE_RELEASE}})
        before, pin = await _pinned_baseline(session, base, owner)
        policy = await gate.create_policy(
            session,
            context=owner,
            name=f"accept12-8-{uuid4()}",
            description=None,
            policy_json={"rules": [{"metric": "task_success", "rule": "NO_REGRESSION"}]},
        )
        enabled = await releases.enable(session, owner, before.agent_id, policy_id=policy.id)
        assert enabled.active_version_id == before.id
        run, baseline, candidate, context = await _release_run(session, {**base, "version": before})
        for variant in (baseline, candidate):
            assert variant.effective_knowledge_snapshots == [
                {
                    "binding_mode": "PINNED",
                    "knowledge_base_id": str(pin.knowledge_base_id),
                    "snapshot_id": str(pin.snapshot_id),
                    "snapshot_content_hash": pin.content_hash,
                }
            ]

    await ExperimentRunner(
        db_factory,
        driver=_VerifiedCountingDriver(db_factory),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(run_id=run.id, owner="accept12-8", settings=Settings(testing=True))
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
        decision = await gate.create_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy.id,
        )
        assert decision.status == "PASS"

    if drift:
        async with db_factory.begin() as session:
            experiment = await session.get(EvaluationExperiment, run.experiment_id)
            stored = await session.get(EvaluationExperimentRun, run.id)
            assert experiment.build_sha == stored.git_commit == "e" * 40
            experiment.build_sha = stored.git_commit = "b" * 40

    async with db_factory() as session:
        experiment = await session.get(EvaluationExperiment, run.experiment_id)
        stored = await session.get(EvaluationExperimentRun, run.id)
        assert experiment.spec_json["build_sha"] == "e" * 40
        assert experiment.build_sha == stored.git_commit == ("b" if drift else "e") * 40
        activation = releases.activate(
            session,
            owner,
            before.agent_id,
            operation_id=uuid4(),
            expected_active_version_id=before.id,
            candidate_version_id=candidate.agent_version_id,
            run_id=run.id,
            comparison_id=comparison.id,
            decision_id=decision.id,
            reason="Verify frozen holdout identity.",
        )
        if drift:
            with pytest.raises(AgentHubError) as error:
                await activation
            assert error.value.code == "EVALUATION_EXPERIMENT_INTEGRITY_ERROR"
        else:
            await activation

    async with db_factory() as session:
        state = await releases.get_state(session, owner, before.agent_id)
        if drift:
            assert state.active_version_id == before.id
            assert state.last_transition is None
        else:
            assert state.active_version_id == candidate.agent_version_id
            assert state.last_transition.from_version_id == before.id
            assert state.last_transition.to_version_id == candidate.agent_version_id
            assert state.last_transition.gate_decision_id == decision.id
        for variant in (baseline, candidate):
            version = await session.get(AgentVersion, variant.agent_version_id)
            assert version.spec_schema_version == version.resolved_spec["spec_schema_version"] == 1
            assert version.resolved_spec_hash == variant.resolved_spec_hash
            assert canonical_json_hash(version.resolved_spec) == variant.resolved_spec_hash
            assert (
                "knowledge_base_id"
                not in version.resolved_spec["retrieval"]["knowledge_snapshots"][0]
            )
