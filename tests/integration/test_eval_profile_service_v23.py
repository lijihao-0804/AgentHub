"""V2-3 integration: EvaluationProfile lifecycle (draft/publish/revisions)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring import EvaluationProfileService, get_template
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


async def test_profile_lifecycle(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v23p-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = EvaluationProfileService(session)
        v1 = await service.create_draft(
            workspace_id=ws, created_by=user, name="fact", config=get_template("FACT_QA")
        )
        assert v1.status == "DRAFT" and v1.revision == 1
        published = await service.publish(workspace_id=ws, version_id=v1.id)
        assert published.status == "PUBLISHED"
        await session.commit()
        v2 = await service.create_draft(
            workspace_id=ws,
            created_by=user,
            profile_id=v1.profile_id,
            config=get_template("RESEARCH_QA"),
        )
        assert v2.revision == 2 and v2.status == "DRAFT"
        await session.commit()
        with pytest.raises(AgentHubError):
            await service.create_draft(
                workspace_id=ws, created_by=user, profile_id=v1.profile_id,
                config={"scorers": []},
            )
