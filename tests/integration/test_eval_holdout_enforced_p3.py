"""Phase 3: HOLDOUT exposure budget enforced at ExperimentService.create_run."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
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
from tests.integration.test_m7ef_ablation_release_gate import _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_holdout_budget_enforced_on_create_run(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p3h-{uuid4().hex}")
        run, _b, _c, context = await _release_run(
            session, base, budget_policy={"holdout_max_exposures": 1}
        )
        assert run.split == "HOLDOUT"
        service = ExperimentService(StaticBuildIdentityProvider("e" * 40))
        with pytest.raises(AgentHubError) as exc:
            await service.create_run(
                session, context=context, experiment_id=run.experiment_id
            )
        assert exc.value.code == "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
