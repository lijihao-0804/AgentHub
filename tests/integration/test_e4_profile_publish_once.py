"""A stale or blocked publisher cannot republish the same evaluation profile."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring import EvaluationProfileService, get_template
from packages.evaluation.scoring.models import EvaluationProfileVersion
from tests.integration import test_eval_profile_service_v23 as lifecycle
from tests.integration.test_m4c_agent_runtime import _seed

db_factory = lifecycle.db_factory
migrated_database = lifecycle.migrated_database
pytestmark = lifecycle.pytestmark


@pytest.mark.parametrize("overlap", [False, True], ids=["stale-session", "waiting-writer"])
async def test_publish_profile_once(db_factory, overlap):
    async with db_factory() as setup:
        base = await _seed(setup, label=f"publish-once-{uuid4().hex}")
        workspace = base["workspace_id"]
        draft = await EvaluationProfileService(setup).create_draft(
            workspace_id=workspace,
            created_by=base["user"].id,
            name="publish-once",
            config=get_template("FACT_QA"),
        )
        version_id = draft.id
        await setup.commit()

    async with db_factory() as first, db_factory() as second:
        # Keep a strong reference so an ordinary SELECT can return a stale ORM instance.
        stale = await second.get(EvaluationProfileVersion, version_id)
        assert stale.status == "DRAFT" and stale.published_at is None
        target = dict(workspace_id=workspace, version_id=version_id)
        published = await EvaluationProfileService(first).publish(**target)
        timestamp = published.published_at
        assert published.status == "PUBLISHED" and timestamp is not None
        if not overlap:
            await first.commit()
        assert stale.status == "DRAFT"
        pid = await second.scalar(text("SELECT pg_backend_pid()"))
        attempt = asyncio.create_task(EvaluationProfileService(second).publish(**target))
        try:
            async with asyncio.timeout(8):
                if overlap:
                    # Release the writer only after PostgreSQL observes the actual wait.
                    blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                    while not await first.scalar(blocked, {"pid": pid}):
                        if attempt.done():
                            await attempt
                            pytest.fail("Second publish did not wait for the first transaction")
                        await asyncio.sleep(0.01)
                    await first.commit()
                with pytest.raises(AgentHubError) as error:
                    await attempt
                assert error.value.status_code == 409
                assert error.value.code == "EVALUATION_PROFILE_VERSION_NOT_DRAFT"
        finally:
            if not attempt.done():
                attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
            await second.rollback()

    async with db_factory() as check:
        saved = await check.get(EvaluationProfileVersion, version_id)
        assert saved.status == "PUBLISHED" and saved.published_at == timestamp
