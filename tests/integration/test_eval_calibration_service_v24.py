"""V2-4 integration: calibration run lifecycle + admission/report_hash."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.evaluation.calibration import CalibrationService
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


async def test_calibration_run_adjudication(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v24-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        service = CalibrationService(session)
        rubric = await service.create_rubric(
            workspace_id=ws, created_by=user, name="answer_quality", version="v1"
        )
        run = await service.create_run(
            workspace_id=ws,
            rubric_version_id=rubric.id,
            judge_config={"model": "judge-a"},
            dataset_hash="d" * 64,
            human_labels_version="labels-v1",
        )
        assert run.status == "LABELING"
        good = await service.adjudicate(
            workspace_id=ws,
            run_id=run.id,
            metrics={"cohen_kappa": 0.7, "macro_f1": 0.85, "error_pass_rate": 0.01},
        )
        assert good.status == "CALIBRATED"
        assert good.report_hash is not None and len(good.report_hash) == 64
        await session.commit()

        run2 = await service.create_run(
            workspace_id=ws,
            rubric_version_id=rubric.id,
            judge_config={"model": "judge-b"},
            dataset_hash="e" * 64,
            human_labels_version="labels-v1",
        )
        bad = await service.adjudicate(
            workspace_id=ws,
            run_id=run2.id,
            metrics={"cohen_kappa": 0.2, "macro_f1": 0.3, "error_pass_rate": 0.5},
        )
        assert bad.status == "REJECTED"
        await session.commit()
