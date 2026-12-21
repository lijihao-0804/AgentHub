"""research_profile is persisted on the run and survives worker context rebuilds."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_database_fixture,
)

# Re-export shared fixtures under their canonical names for pytest discovery.
db_factory = _db_factory_fixture
migrated_database = _migrated_database_fixture

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.mark.asyncio
async def test_research_profile_persists_and_survives_worker_rebuild(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label="rp-" + uuid4().hex)
    service = AgentRunService(db_factory, **run_policies())

    ctx = base["context"].model_copy(update={"research_profile": "biomed"})
    run = await service.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text="find papers"
    )
    assert run.research_profile == "biomed"

    # A new session (as a worker would have) still reads the profile off the run.
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        assert stored is not None and stored.research_profile == "biomed"

    # Worker rebuilds context from the run, with a request context that has NO
    # profile (e.g. a queued dispatch) — the run's profile must survive.
    rebuilt = await service._authoritative_run_context(base["context"], stored)
    assert rebuilt.research_profile == "biomed"
