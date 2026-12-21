"""Short, isolated PG regressions for lost bindings and stale identity maps."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime import AgentRunExecutionOverrides, AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.online.terminal import _eligible_runs
from packages.evaluation.policy.binding import create_or_get_binding, restore_run_origin
from packages.evaluation.policy.models import EvaluationRunBinding
from packages.threads.models import AgentThread
from tests.integration.test_eval_run_binding_v21b import _policy_version
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as migrated_fixture,
)

db_factory = factory_fixture
migrated_database = migrated_fixture
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_online_sweep_excludes_run_even_before_binding_and_prepare(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=f"online-{uuid4().hex}")
        workspace, version, actor = base["workspace_id"], base["version"], base["user"].id
        thread = AgentThread(
            workspace_id=workspace, agent_id=version.agent_id, title="synthetic", created_by=actor
        )
        session.add(thread)
        await session.flush()
        online, isolated = uuid4(), uuid4()
        for run_id in (online, isolated):
            session.add(
                AgentRun(
                    id=run_id,
                    workspace_id=workspace,
                    agent_version_id=version.id,
                    resolved_spec_hash=version.resolved_spec_hash,
                    created_by=actor,
                    thread_id=thread.id,
                    input_text="synthetic",
                    status="CANCELLED",
                    completed_at=func.clock_timestamp(),
                    is_evaluation=run_id == isolated,
                )
            )
        await session.flush()
        assert list(
            await session.scalars(select(AgentRun.id).where(*_eligible_runs(workspace)))
        ) == [online]


async def test_unlinked_durable_evaluation_never_replays_as_online(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=f"origin-{uuid4().hex}")
    runtime = AgentRunService(db_factory, **run_policies())
    ctx = base["context"]
    run = await runtime.prepare_run(
        ctx,
        agent_version_id=base["version"].id,
        input_text="synthetic",
        execution_overrides=AgentRunExecutionOverrides.for_evaluation(
            [], require_evaluation_origin=True
        ),
    )
    assert run.is_evaluation
    async with db_factory() as session:
        assert (
            await session.scalar(select(RunStep.id).where(RunStep.agent_run_id == run.id)) is None
        )
        with pytest.raises(AgentHubError, match="binding") as missing:
            await runtime._authoritative_run_context(ctx, run)
        assert missing.value.code == "EVALUATION_BINDING_MISSING"
        with pytest.raises(AgentHubError) as approval:
            await ApprovalEvidence().resolve(
                session, workspace_id=run.workspace_id, run_id=run.id, actor_id=run.created_by
            )
        assert approval.value.code == "EVALUATION_BINDING_MISSING"
        version = await _policy_version(session, run.workspace_id, run.created_by)
        binding = await create_or_get_binding(
            session,
            workspace_id=run.workspace_id,
            experiment_run_id=uuid4(),
            agent_run_id=run.id,
            policy_version_id=version.id,
            principal_id=run.created_by,
        )
        await session.commit()
        assert (await runtime._authoritative_run_context(ctx, run)).execution_origin == "EVALUATION"
        await session.delete(binding)
        await session.commit()
        with pytest.raises(AgentHubError) as lost:
            await restore_run_origin(
                session, workspace_id=run.workspace_id, agent_run_id=run.id, actor_id=run.created_by
            )
        assert lost.value.code == "EVALUATION_BINDING_MISSING"


async def test_old_session_cannot_regress_worker_generation_or_write_corrupt_model_evidence(
    db_factory,
):
    async with db_factory() as stale:
        base = await _seed(stale, label=f"fence-{uuid4().hex}")
        workspace, actor = base["workspace_id"], base["user"].id
        version = await _policy_version(stale, workspace, actor)
        await stale.commit()
        runtime = AgentRunService(db_factory, **run_policies())
        ctx = base["context"].model_copy(update={"execution_origin": "EVALUATION"})
        run = await runtime.prepare_run(
            ctx, agent_version_id=base["version"].id, input_text="synthetic"
        )
        key = dict(
            workspace_id=workspace,
            agent_run_id=run.id,
            experiment_run_id=uuid4(),
            policy_version_id=version.id,
            principal_id=actor,
        )
        original = await create_or_get_binding(stale, **key, lease_fence=1)
        await stale.commit()
        async with db_factory() as takeover:
            await create_or_get_binding(takeover, **key, lease_fence=3)
            await takeover.commit()
        assert original.lease_fence == 1
        with pytest.raises(AgentHubError) as takeover_error:
            await create_or_get_binding(stale, **key, lease_fence=2)
        assert takeover_error.value.code == "EVALUATION_BINDING_STALE_FENCE"
        await stale.rollback()
        async with db_factory() as writer:
            await writer.execute(
                update(EvaluationRunBinding)
                .where(EvaluationRunBinding.agent_run_id == run.id)
                .values(policy_hash="0" * 64)
            )
            await writer.commit()
        with pytest.raises(AgentHubError) as corrupt:
            await create_or_get_binding(stale, **key, lease_fence=4)
        assert corrupt.value.code == "EVALUATION_BINDING_CORRUPT"
        await stale.rollback()
        with pytest.raises(AgentHubError) as receipt:
            await runtime._append_step(ctx, run.id, 2, kind="MODEL", status="SUCCEEDED")
        assert receipt.value.code == "EVALUATION_BINDING_CORRUPT"
        assert await stale.scalar(select(RunStep.id).where(RunStep.agent_run_id == run.id)) is None
        assert (
            await stale.scalar(
                select(EvaluationEvidenceRecord.id).where(
                    EvaluationEvidenceRecord.agent_run_id == run.id
                )
            )
            is None
        )
