"""V2-5c integration: holdout exposure budget atomic consumption."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.holdout import MAX_HOLDOUT_EXPOSURES
from packages.evaluation.history.holdout_service import HoldoutBudgetService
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


async def test_holdout_budget_exhaustion(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v25c-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        dataset_version = uuid4()
        service = HoldoutBudgetService(session)
        await service.create_budget(
            workspace_id=ws,
            dataset_version_id=dataset_version,
            release_cycle="R1",
            max_exposures=2,
            created_by=user,
        )
        await session.commit()
        first = await service.consume(
            workspace_id=ws, dataset_version_id=dataset_version, release_cycle="R1"
        )
        assert first.used_exposures == 1
        second = await service.consume(
            workspace_id=ws, dataset_version_id=dataset_version, release_cycle="R1"
        )
        assert second.used_exposures == 2
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await service.consume(
                workspace_id=ws, dataset_version_id=dataset_version, release_cycle="R1"
            )
        assert exc.value.code == "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
        with pytest.raises(AgentHubError) as exc2:
            await service.consume(
                workspace_id=ws, dataset_version_id=uuid4(), release_cycle="R1"
            )
        assert exc2.value.code == "EVALUATION_HOLDOUT_BUDGET_NOT_CONFIGURED"


async def test_holdout_budget_rejects_values_above_postgres_integer(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v25c-limit-{uuid4().hex}")
        service = HoldoutBudgetService(session)
        with pytest.raises(AgentHubError) as raised:
            await service.create_budget(
                workspace_id=base["workspace_id"],
                dataset_version_id=uuid4(),
                release_cycle="R1",
                max_exposures=MAX_HOLDOUT_EXPOSURES + 1,
                created_by=base["user"].id,
            )
        assert raised.value.code == "EVALUATION_HOLDOUT_BUDGET_POLICY_REQUIRED"
        assert raised.value.status_code == 422


async def test_holdout_budget_consumption_does_not_overflow_postgres_integer(
    db_factory,
) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v25c-overflow-{uuid4().hex}")
        dataset_version_id = uuid4()
        service = HoldoutBudgetService(session)
        await service.create_budget(
            workspace_id=base["workspace_id"],
            dataset_version_id=dataset_version_id,
            release_cycle="R1",
            max_exposures=MAX_HOLDOUT_EXPOSURES,
            used_exposures=MAX_HOLDOUT_EXPOSURES - 1,
            created_by=base["user"].id,
        )
        await session.commit()

        consumed = await service.consume(
            workspace_id=base["workspace_id"],
            dataset_version_id=dataset_version_id,
            release_cycle="R1",
        )
        assert consumed.used_exposures == MAX_HOLDOUT_EXPOSURES
        await session.commit()

        with pytest.raises(AgentHubError) as exhausted:
            await service.consume(
                workspace_id=base["workspace_id"],
                dataset_version_id=dataset_version_id,
                release_cycle="R1",
            )
        assert exhausted.value.code == "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
        with pytest.raises(AgentHubError) as invalid:
            await service.consume(
                workspace_id=base["workspace_id"],
                dataset_version_id=dataset_version_id,
                release_cycle="R1",
                amount=MAX_HOLDOUT_EXPOSURES + 1,
            )
        assert invalid.value.code == "EVALUATION_HOLDOUT_AMOUNT_INVALID"
        assert invalid.value.status_code == 422
