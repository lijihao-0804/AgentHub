"""V2-1g integration: single-use dispatch permits, max_dispatch budget, lease fence."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy import (
    EvaluationDispatchGuard,
    EvaluationDispatchPermit,
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    consume_dispatch_permit,
    create_or_get_binding,
    policy_version_hash,
)
from packages.evaluation.tool_adapter import ToolPolicy
from packages.tools.runtime import ToolRuntime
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

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _setup(session, *, limits=None, tool_spec=None):
    base = await _seed(session, label=f"v21g-{uuid4().hex}", tool_spec=tool_spec)
    ws, user = base["workspace_id"], base["user"].id
    policy = EvaluationExecutionPolicy(workspace_id=ws, name=f"pol-{uuid4().hex}", created_by=user)
    session.add(policy)
    await session.flush()
    payload = {"mode": "READ_ONLY", "tool_rules": {}, "limits": limits or {}}
    version = EvaluationExecutionPolicyVersion(
        workspace_id=ws,
        policy_id=policy.id,
        revision=1,
        mode="READ_ONLY",
        limits=limits or {},
        policy_hash=policy_version_hash(payload),
        status="PUBLISHED",
        created_by=user,
    )
    session.add(version)
    await session.flush()
    run_id = uuid4()
    await create_or_get_binding(
        session,
        workspace_id=ws,
        experiment_run_id=uuid4(),
        agent_run_id=run_id,
        policy_version_id=version.id,
    )
    await session.commit()
    return base, version, run_id


async def test_permit_single_use_replay_rejected(db_factory) -> None:
    import uuid

    async with db_factory() as session:
        base, _version, run_id = await _setup(session)
        ws = base["workspace_id"]
        guard = EvaluationDispatchGuard(session)
        decision = await guard.decide(
            workspace_id=ws, agent_run_id=run_id, effect="READ", tool_identity="search"
        )
        assert decision.decision == "ALLOW" and decision.permit_id
        await session.commit()
        await consume_dispatch_permit(session, permit_id=uuid.UUID(decision.permit_id))
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await consume_dispatch_permit(session, permit_id=uuid.UUID(decision.permit_id))
        assert exc.value.code == "EVALUATION_DISPATCH_PERMIT_REPLAY"


async def test_max_dispatch_budget_exhausted(db_factory) -> None:
    async with db_factory() as session:
        base, _version, run_id = await _setup(session, limits={"max_dispatch": 1})
        ws = base["workspace_id"]
        guard = EvaluationDispatchGuard(session)
        first = await guard.decide(
            workspace_id=ws, agent_run_id=run_id, effect="READ", tool_identity="search"
        )
        assert first.decision == "ALLOW"
        await session.commit()
        second = await guard.decide(
            workspace_id=ws, agent_run_id=run_id, effect="READ", tool_identity="search"
        )
        assert second.decision == "DENY" and second.reason_code == "budget_exhausted"
        await session.commit()


async def test_lease_fence_mismatch_rejected(db_factory) -> None:
    async with db_factory() as session:
        base, _version, run_id = await _setup(session)
        import uuid

        guard = EvaluationDispatchGuard(session)
        decision = await guard.decide(
            workspace_id=base["workspace_id"], agent_run_id=run_id, effect="READ"
        )
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await consume_dispatch_permit(
                session, permit_id=uuid.UUID(decision.permit_id), lease_fence=999
            )
        assert exc.value.code == "EVALUATION_DISPATCH_PERMIT_INVALID"


async def test_consumption_rejects_changed_binding_lease_fence(db_factory) -> None:
    import uuid

    from packages.evaluation.policy.models import EvaluationRunBinding

    async with db_factory() as session:
        base, _version, run_id = await _setup(session)
        guard = EvaluationDispatchGuard(session)
        decision = await guard.decide(
            workspace_id=base["workspace_id"], agent_run_id=run_id, effect="READ"
        )
        await session.commit()
        binding = await session.scalar(
            select(EvaluationRunBinding).where(
                EvaluationRunBinding.workspace_id == base["workspace_id"],
                EvaluationRunBinding.agent_run_id == run_id,
            )
        )
        assert binding is not None
        binding.lease_fence = 5
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await consume_dispatch_permit(session, permit_id=uuid.UUID(decision.permit_id))
        assert exc.value.code == "EVALUATION_DISPATCH_PERMIT_STALE_FENCE"


async def test_new_worker_generation_invalidates_old_permit(db_factory) -> None:
    import uuid

    from packages.evaluation.policy.models import EvaluationRunBinding

    async with db_factory() as session:
        base, version, run_id = await _setup(session)
        ws = base["workspace_id"]
        binding = await session.scalar(
            select(EvaluationRunBinding).where(
                EvaluationRunBinding.workspace_id == ws,
                EvaluationRunBinding.agent_run_id == run_id,
            )
        )
        binding.lease_fence = 1
        await session.commit()
        guard = EvaluationDispatchGuard(session)
        decision = await guard.decide(
            workspace_id=ws, agent_run_id=run_id, effect="READ", tool_identity="search"
        )
        await session.commit()
        # Worker B takes over the same evaluation run at generation 2.
        await create_or_get_binding(
            session,
            workspace_id=ws,
            experiment_run_id=binding.experiment_run_id,
            agent_run_id=run_id,
            policy_version_id=version.id,
            lease_fence=2,
        )
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await consume_dispatch_permit(session, permit_id=uuid.UUID(decision.permit_id))
        assert exc.value.code == "EVALUATION_DISPATCH_PERMIT_STALE_FENCE"


async def test_tool_runtime_consumes_permit(db_factory) -> None:
    spec = {
        "kind": "builtin",
        "identity": "calculator",
        "input_schema": {"type": "object", "properties": {"expression": {"type": "string"}}},
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
    }
    async with db_factory() as session:
        base, _version, run_id = await _setup(session, tool_spec=spec)
    runtime = ToolRuntime(tool_policy=ToolPolicy(), session_factory=db_factory)

    async def handler(*_args):
        return {"value": 4}

    runtime._resolve_handler = lambda _definition: handler
    ctx = base["context"].model_copy(update={"execution_origin": "EVALUATION"})
    result = await runtime.execute(
        context=ctx,
        agent_version_id=base["version"].id,
        tool_identity="calculator",
        arguments={"expression": "2 + 2"},
        tool_call_id="c1",
        evaluation_agent_run_id=run_id,
    )
    assert result.error_code is None
    async with db_factory() as session:
        consumed = await session.scalar(
            select(EvaluationDispatchPermit.id).where(
                EvaluationDispatchPermit.workspace_id == base["workspace_id"],
                EvaluationDispatchPermit.consumed_at.is_not(None),
            )
        )
        assert consumed is not None
