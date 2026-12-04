"""V2-6c integration: versioned environment profile registry."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.evaluation.env_registry import EnvironmentRegistryService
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


async def test_environment_profile_register_publish(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v26c-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = EnvironmentRegistryService(session)
        profile = await service.register(
            workspace_id=ws, created_by=user, name=f"env-{uuid4().hex}",
            kind="SUPPORT_FIXTURE", version="v1",
            capability_manifest={"tools": ["ticket.create"], "memory": True},
            resource_scope={"network": "sandbox"},
        )
        assert profile.status == "DRAFT"
        published = await service.publish(workspace_id=ws, profile_id=profile.id)
        assert published.status == "PUBLISHED"
        await session.commit()
