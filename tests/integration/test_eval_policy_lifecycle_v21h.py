"""V2-1h integration: policy lifecycle DRAFT -> PUBLISHED -> REVOKED."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy import (
    EvaluationPolicyService,
    create_or_get_binding,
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


async def test_policy_lifecycle(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v21h-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = EvaluationPolicyService(session)

        v1 = await service.create_draft(workspace_id=ws, created_by=user, name="p")
        assert v1.status == "DRAFT" and v1.revision == 1
        published = await service.publish(workspace_id=ws, version_id=v1.id)
        assert published.status == "PUBLISHED" and published.published_at is not None
        await session.commit()
        # A published version can bind a run.
        binding = await create_or_get_binding(
            session,
            workspace_id=ws,
            experiment_run_id=uuid4(),
            agent_run_id=uuid4(),
            policy_version_id=v1.id,
        )
        assert binding.policy_hash == v1.policy_hash
        await session.commit()

        # A new revision is created (never mutating the published one).
        v2 = await service.create_draft(
            workspace_id=ws, created_by=user, policy_id=v1.policy_id, mode="SANDBOX"
        )
        assert v2.revision == 2 and v2.status == "DRAFT"
        await session.commit()

        # Publishing a non-draft is rejected.
        with pytest.raises(AgentHubError) as exc:
            await service.publish(workspace_id=ws, version_id=v1.id)
        assert exc.value.code == "EVALUATION_POLICY_VERSION_NOT_DRAFT"

        # Revoke is append-only and idempotency-guarded.
        await service.revoke(workspace_id=ws, version_id=v1.id, revoked_by=user, reason="test")
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await service.revoke(workspace_id=ws, version_id=v1.id, revoked_by=user)
        assert exc.value.code == "EVALUATION_POLICY_ALREADY_REVOKED"
