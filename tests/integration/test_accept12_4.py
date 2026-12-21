"""Isolated PostgreSQL only. No gateway or tool execution."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime import AgentRunService
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy.binding import create_or_get_binding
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


async def test_late_binding_latches_origin_and_fences_model_receipt(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=f"late-{uuid4().hex}")
    runtime = AgentRunService(db_factory, **run_policies())
    ctx = base["context"]
    run = await runtime.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text="synthetic"
    )
    assert not run.is_evaluation
    marker = select(AgentRun.is_evaluation).where(AgentRun.id == run.id)
    async with db_factory() as session:
        version = await _policy_version(session, run.workspace_id, run.created_by)
        keys = dict(
            workspace_id=run.workspace_id,
            agent_run_id=run.id,
            experiment_run_id=uuid4(),
            policy_version_id=version.id,
            principal_id=run.created_by,
        )
        await session.commit()
        await create_or_get_binding(session, **keys, lease_fence=1)
        assert await session.scalar(marker) is True
        await session.rollback()
        assert await session.scalar(marker) is False
        await create_or_get_binding(session, **keys, lease_fence=1)
        await session.commit()
        restored = await runtime._restore_origin(session, ctx, run)
        assert restored.execution_origin == "EVALUATION"
        step = await _AgentRunGraph(runtime, restored, run)._model_receipt_step()
        binding = await create_or_get_binding(session, **keys, lease_fence=2)
        await session.commit()
        with pytest.raises(AgentHubError) as conflict:
            await step("MODEL", "SUCCEEDED", {"provider": "fake"})
        assert conflict.value.code == "EVALUATION_BINDING_CORRUPT"
        assert (
            await session.scalar(select(RunStep.id).where(RunStep.agent_run_id == run.id)) is None
        )
        await session.delete(binding)
        await session.commit()
    async with db_factory() as session:
        assert await session.scalar(marker) is True
        with pytest.raises(AgentHubError) as lost:
            await runtime._restore_origin(session, ctx, run)
        assert lost.value.code == "EVALUATION_BINDING_MISSING"
