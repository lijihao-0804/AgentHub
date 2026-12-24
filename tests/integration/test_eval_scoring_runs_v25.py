"""V2-5 integration: append-only re-score revisions + missing-evidence rejection."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history import ScoringRunService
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


async def _completed_dev_source(db_factory, session, base):
    """Exercise the same provenance checks as API rescores, using only synthetic data."""
    from packages.core.config.settings import Settings
    from packages.evaluation.build_identity import StaticBuildIdentityProvider
    from packages.evaluation.runner import ExperimentRunner
    from tests.integration.test_eval_rescore_execution_p3 import _evidence_hash
    from tests.integration.test_m7c_experiment_runner import _CountingDriver, _ready_run

    source = await _ready_run(session, base, case_count=1)
    await ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("1" * 40),
    ).execute(run_id=source.id, owner="dev-rescore", settings=Settings(testing=True))
    await session.refresh(source)
    assert source.status == "SUCCEEDED" and source.split == "DEV"
    return source.id, await _evidence_hash(session, base["workspace_id"], source.id)


async def test_append_only_rescore_revisions(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v25-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = ScoringRunService(session)
        with pytest.raises(AgentHubError) as missing:
            await service.create_rescore(
                workspace_id=ws,
                source_experiment_run_id=uuid4(),
                method_version="scoring-v1",
                created_by=user,
                evidence_snapshot_hash="a" * 64,
            )
        assert missing.value.code == "EVALUATION_SOURCE_RUN_NOT_FOUND"
        source_run, digest = await _completed_dev_source(db_factory, session, base)
        first = await service.create_rescore(
            workspace_id=ws,
            source_experiment_run_id=source_run,
            method_version="scoring-v1",
            created_by=user,
            evidence_snapshot_hash=digest,
        )
        assert first.revision == 1 and first.supersedes_scoring_run_id is None
        await session.commit()
        second = await service.create_rescore(
            workspace_id=ws,
            source_experiment_run_id=source_run,
            method_version="scoring-v2",
            created_by=user,
            evidence_snapshot_hash=digest,
            profile_hash="p" * 64,
        )
        assert second.revision == 2 and second.supersedes_scoring_run_id == first.id
        await session.commit()
        # Historical row is unchanged (append-only).
        assert first.state == "PENDING" and first.method_version == "scoring-v1"
        with pytest.raises(AgentHubError) as exc:
            await service.create_rescore(
                workspace_id=ws,
                source_experiment_run_id=source_run,
                method_version="scoring-v3",
                created_by=user,
                evidence_snapshot_hash=None,
            )
        assert exc.value.code == "EVALUATION_RESCORE_EVIDENCE_MISSING"
