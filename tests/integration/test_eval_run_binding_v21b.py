"""V2-1b integration: trusted run binding create/load/verify (real PostgreSQL)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    create_or_get_binding,
    policy_version_hash,
    resolve_trusted_context,
)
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

_POLICY = {
    "mode": "READ_ONLY",
    "tool_rules": {"calculator": "DENY"},
    "limits": {},
}


async def _policy_version(session, ws, user, mode="READ_ONLY"):
    policy = EvaluationExecutionPolicy(
        workspace_id=ws, name=f"pol-{uuid4().hex}", created_by=user
    )
    session.add(policy)
    await session.flush()
    payload = {**_POLICY, "mode": mode}
    version = EvaluationExecutionPolicyVersion(
        workspace_id=ws,
        policy_id=policy.id,
        revision=1,
        mode=mode,
        tool_rules=_POLICY["tool_rules"],
        limits=_POLICY["limits"],
        policy_hash=policy_version_hash(payload),
        status="PUBLISHED",
        created_by=user,
    )
    session.add(version)
    await session.flush()
    return version


async def test_binding_create_idempotent_and_resolve(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v21b-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        version = await _policy_version(session, ws, user)
        run_id = uuid4()
        b1 = await create_or_get_binding(
            session,
            workspace_id=ws,
            experiment_run_id=uuid4(),
            agent_run_id=run_id,
            policy_version_id=version.id,
            principal_id=user,
        )
        b2 = await create_or_get_binding(
            session,
            workspace_id=ws,
            experiment_run_id=b1.experiment_run_id,
            agent_run_id=run_id,
            policy_version_id=version.id,
        )
        assert b1.id == b2.id
        assert b2.principal_id == user
        for changes in (
            {"principal_id": uuid4()},
            {"lease_fence": 2},
            {"case_result_id": uuid4()},
        ):
            with pytest.raises(AgentHubError) as conflict:
                await create_or_get_binding(
                    session,
                    workspace_id=ws,
                    experiment_run_id=b1.experiment_run_id,
                    agent_run_id=run_id,
                    policy_version_id=version.id,
                    **changes,
                )
            assert conflict.value.code == "EVALUATION_BINDING_CONFLICT"
        assert b2.lease_fence is None and b2.case_result_id is None
        await session.commit()
        ctx = await resolve_trusted_context(
            session, workspace_id=ws, agent_run_id=run_id,
            client_claims={"origin": "API", "policy_version_id": str(uuid4())},
        )
        assert ctx["origin"] == "EVALUATION"
        assert ctx["policy_version_id"] == str(version.id)
        assert ctx["mode"] == "READ_ONLY"


async def test_missing_binding_fails_even_with_forged_origin(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v21b-{uuid4().hex}")
        with pytest.raises(AgentHubError) as exc:
            await resolve_trusted_context(
                session,
                workspace_id=base["workspace_id"],
                agent_run_id=uuid4(),
                client_claims={"origin": "EVALUATION"},
            )
        assert exc.value.code == "EVALUATION_BINDING_MISSING"


async def test_corrupt_binding_fails(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v21b-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        version = await _policy_version(session, ws, user)
        run_id = uuid4()
        binding = await create_or_get_binding(
            session,
            workspace_id=ws,
            experiment_run_id=uuid4(),
            agent_run_id=run_id,
            policy_version_id=version.id,
        )
        binding.policy_hash = "x" * 64
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await resolve_trusted_context(session, workspace_id=ws, agent_run_id=run_id)
        assert exc.value.code == "EVALUATION_BINDING_CORRUPT"


async def test_tampered_policy_version_is_corrupt(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v21b-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        version = await _policy_version(session, ws, user)
        version.policy_hash = "y" * 64
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await create_or_get_binding(
                session,
                workspace_id=ws,
                experiment_run_id=uuid4(),
                agent_run_id=uuid4(),
                policy_version_id=version.id,
            )
        assert exc.value.code == "EVALUATION_POLICY_VERSION_CORRUPT"
