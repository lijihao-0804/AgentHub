"""V2-1a integration: policy version / run binding / dispatch decision persistence."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from packages.evaluation.policy import (
    EvaluationDispatchDecision,
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
    EvaluationRunBinding,
    policy_version_hash,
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
    "limits": {"max_dispatch": 10},
}


async def test_policy_binding_decision_and_unique_constraint(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v21a-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        policy = EvaluationExecutionPolicy(
            workspace_id=ws, name=f"pol-{uuid4().hex}", created_by=user
        )
        session.add(policy)
        await session.flush()
        version_hash = policy_version_hash(_POLICY)
        version = EvaluationExecutionPolicyVersion(
            workspace_id=ws,
            policy_id=policy.id,
            revision=1,
            mode="READ_ONLY",
            policy_hash=version_hash,
            status="PUBLISHED",
            created_by=user,
        )
        session.add(version)
        await session.flush()
        agent_run_id = uuid4()
        binding = EvaluationRunBinding(
            workspace_id=ws,
            experiment_run_id=uuid4(),
            agent_run_id=agent_run_id,
            policy_version_id=version.id,
            policy_hash=version_hash,
            origin="EVALUATION",
        )
        session.add(binding)
        await session.flush()
        session.add(
            EvaluationDispatchDecision(
                workspace_id=ws,
                run_binding_id=binding.id,
                policy_version_id=version.id,
                policy_hash=version_hash,
                mode="READ_ONLY",
                effect="READ",
                decision="ALLOW",
                reason_code="read_allowed",
                decision_hash="0" * 64,
            )
        )
        await session.commit()

        # A second binding for the same agent_run must violate the unique constraint.
        session.add(
            EvaluationRunBinding(
                workspace_id=ws,
                experiment_run_id=uuid4(),
                agent_run_id=agent_run_id,
                policy_version_id=version.id,
                policy_hash=version_hash,
                origin="EVALUATION",
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()
