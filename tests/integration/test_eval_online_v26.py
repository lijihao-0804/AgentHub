"""V2-6 integration: online sample recording idempotent + deterministic."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.evaluation.online import OnlineEvaluationService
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


async def test_online_sample_idempotent(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v26-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = OnlineEvaluationService(session)
        policy = await service.create_policy(
            workspace_id=ws, created_by=user, name=f"online-{uuid4().hex}",
            sample_rate_bps=10000, salt="salt",
        )
        await session.commit()
        run_id = uuid4()
        first = await service.record_sample(
            workspace_id=ws, policy_id=policy.id, source_run_id=run_id, thread_id="t1"
        )
        assert first.included is True
        await session.commit()
        again = await service.record_sample(
            workspace_id=ws, policy_id=policy.id, source_run_id=run_id, thread_id="t1"
        )
        assert again.id == first.id  # idempotent per source_run
