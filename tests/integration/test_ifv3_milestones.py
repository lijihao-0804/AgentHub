"""Measurements observed by the client, never imputed from the provider's first token."""

from uuid import UUID

import pytest
from sqlalchemy import select

from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from tests.integration import test_eval_v3_external as fx

db_factory = fx.db_factory
migrated_database = fx.migrated_database
pytestmark = fx.pytestmark


@pytest.mark.parametrize(
    "channel,timing,wrong",
    [
        ("COACH", {"first_text_ms": 0}, "render_ms"),
        ("INTERACTIVE_UI", {"first_text_ms": 27, "render_ms": 98}, "first_sound_ms"),
        ("VOICE", {"first_sound_ms": 118}, "first_text_ms"),
    ],
)
async def test_frozen_channel_and_observed_coverage(db_factory, channel, timing, wrong):
    client, root, start = await fx.setup(db_factory, 2)
    async with client:
        m = (await client.post(start, json={**fx.plan(), "channel": channel})).json()
        path = f"{root}/experiment-runs/{m['run_id']}/external-results"
        batch = fx.batch(m)
        row = batch["receipts"][0]
        row["milestones"] = {wrong: 1}
        assert (await client.post(path, json=batch)).status_code == 409
        for value in (True, -1, "1", 201):
            row["milestones"] = {next(iter(timing)): value}
            assert (await client.post(path, json=batch)).status_code == 422
        row["milestones"] = timing
        assert (await client.post(path, json=batch)).json()["accepted"] == 2
        assert (await client.post(path, json=batch)).json()["duplicates"] == 2
        data = (await client.get(path)).json()
        assert data["summary"]["milestones"] == {
            name: {"count": 1, "p50_ms": ms, "p95_ms": ms} for name, ms in timing.items()
        }
        assert data["rows"][1]["milestones"] == {}
        row.pop("milestones")
        assert (await client.post(path, json=batch)).status_code == 409
        async with db_factory() as session:
            case = await session.scalar(
                select(Case).where(
                    Case.experiment_run_id == UUID(m["run_id"]),
                    Case.case_execution_key == row["case_execution_key"],
                )
            )
            case.latency_ms += 1
            await session.commit()
        assert (await client.get(path)).status_code == 409
