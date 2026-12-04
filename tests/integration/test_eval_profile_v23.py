"""V2-3 integration: profile version persistence + revision uniqueness."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from packages.evaluation.scoring import (
    EvaluationProfile,
    EvaluationProfileVersion,
    profile_config_hash,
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

_CONFIG = {
    "scorers": [
        {"id": "correct", "type": "EXACT_MATCH", "role": "REQUIRED"},
        {"id": "clarity", "type": "SEMANTIC_JUDGE", "role": "QUALITY"},
    ],
    "quality_weights": {"clarity": 1.0},
}


async def test_profile_version_persist_and_unique_revision(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v23-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        profile = EvaluationProfile(workspace_id=ws, name=f"p-{uuid4().hex}", created_by=user)
        session.add(profile)
        await session.flush()
        config_hash = profile_config_hash(_CONFIG)
        version = EvaluationProfileVersion(
            workspace_id=ws,
            profile_id=profile.id,
            revision=1,
            status="PUBLISHED",
            scorers=_CONFIG["scorers"],
            quality_weights=_CONFIG["quality_weights"],
            profile_hash=config_hash,
            created_by=user,
        )
        session.add(version)
        await session.commit()
        assert version.profile_hash == config_hash
        session.add(
            EvaluationProfileVersion(
                workspace_id=ws,
                profile_id=profile.id,
                revision=1,
                status="DRAFT",
                scorers=_CONFIG["scorers"],
                quality_weights=_CONFIG["quality_weights"],
                profile_hash=config_hash,
                created_by=user,
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()
