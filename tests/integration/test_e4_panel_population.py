"""Synthetic PostgreSQL calibration populations. No model, dataset or experiment."""

import asyncio
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration import assigned
from packages.evaluation.calibration.models import JudgeCalibrationRun, RubricVersion
from packages.evaluation.calibration.reviews import CalibrationSet, ReviewService
from packages.evaluation.scoring.models import EvaluationProfile
from tests.integration import test_e7_assigned_review as panel

db_factory = panel.db_factory
migrated_database = panel.migrated_database
review = panel.review
proposal = panel.proposal
pytestmark = panel.pytestmark
V2 = "answer-quality-v2:" + "b" * 64


async def _empty_workspace_target(db_factory, review, proposal):
    # The fixture creates a fresh pair of workspaces. Its sibling has no runs.
    fields = dict(workspace_id=review.sibling, created_by=review.owner, name="population")
    async with db_factory() as db:
        rubric = RubricVersion(**fields, version="1", dimensions={"correct": "exact"})
        profile = EvaluationProfile(**fields)
        db.add_all([rubric, profile])
        await db.flush()
        payload = CalibrationSet.model_validate(
            dict(proposal, profile_id=profile.id, rubric_version_id=rubric.id, prompt_version=V2)
        )
        await db.commit()
    return payload


async def _refused(service, owner, payload):
    for call in (service.preview, service.create):
        with pytest.raises(AgentHubError) as caught:
            await call(owner, payload)
        assert caught.value.status_code == 422
        assert caught.value.code == "EVALUATION_CALIBRATION_INVALID"
        assert caught.value.message == "Use an independent calibration population."


async def test_legacy_prompt_opaque_family_and_workspace_boundary(db_factory, review, proposal):
    sibling = await _empty_workspace_target(db_factory, review, proposal)
    async with db_factory() as db:
        service = ReviewService(db, review.workspace)
        old = await db.get(JudgeCalibrationRun, review.run)
        original = deepcopy(old.review_set)
        assert "families" not in original
        proposal["prompt_version"] = V2
        legacy_copy = deepcopy(proposal)
        dev = next(row for row in review.samples if row["split"] == "DEV")
        legacy_copy["samples"][0]["prompt"] = dev["prompt"].upper().replace(" ", "　 ")
        await _refused(service, review.owner, CalibrationSet(**legacy_copy))

        # A plain numeric family is still an identity. Its stored key is opaque.
        proposal["samples"][0]["family_id"] = "17"
        current = await service.create(review.owner, CalibrationSet(**proposal))
        await db.commit()
        assert old.review_set == original
        assert "17" in current.review_set["families"].values()

        other = ReviewService(db, review.sibling)
        await other.create(review.owner, sibling)
        await db.commit()
        fresh = dict(proposal, samples=panel._samples())
        fresh["samples"][-1]["family_id"] = "１７"
        await _refused(service, review.owner, CalibrationSet(**fresh))

    async with db_factory() as db:
        assert (await db.get(JudgeCalibrationRun, review.run)).review_set == original


async def _wait_for_blocker(holder, waiting_pid, task):
    # Observe the two test transactions directly instead of relying on sleeps.
    query = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
    async with asyncio.timeout(8):
        while not await holder.scalar(query, {"pid": waiting_pid}):
            if task.done():
                await task
                pytest.fail("A second creation passed the first uncommitted writer")
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("commit_first", [True, False])
async def test_first_insert_and_preview_visibility(db_factory, review, proposal, commit_first):
    first = await _empty_workspace_target(db_factory, review, proposal)
    second = first.model_copy(deep=True)
    second.samples[0].answer = "another candidate"
    second.scorer_id = "another-scorer"
    owner, ws = review.owner, review.sibling
    async with db_factory() as writer, db_factory() as waiter:
        service = ReviewService(waiter, ws)
        pid = await waiter.scalar(select(func.pg_backend_pid()))
        original = await ReviewService(writer, ws).create(owner, first)
        # Preview cannot reserve the population or see an uncommitted insert.
        async with asyncio.timeout(5):
            assert (await service.preview(owner, second))["sample_count"] == len(second.samples)
        attempt = asyncio.create_task(service.create(owner, second))
        try:
            await _wait_for_blocker(writer, pid, attempt)
            async with asyncio.timeout(8):
                if commit_first:
                    expected_id = original.id
                    await writer.commit()
                    with pytest.raises(AgentHubError, match="independent"):
                        await attempt
                    # Same transaction, fresh READ COMMITTED snapshot after the wait.
                    with pytest.raises(AgentHubError, match="independent"):
                        await service.preview(owner, second)
                else:
                    await writer.rollback()
                    expected_id = (await attempt).id
                await waiter.commit()
        finally:
            if not attempt.done():
                attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)

    async with db_factory() as db:
        ids = await db.scalars(
            select(JudgeCalibrationRun.id).where(JudgeCalibrationRun.workspace_id == ws)
        )
        assert ids.all() == [expected_id]


async def test_appointment_expires_while_waiting_for_population_lock(
    db_factory, review, proposal, monkeypatch
):
    payload = await _empty_workspace_target(db_factory, review, proposal)
    owner, ws = review.owner, review.sibling
    deadline = payload.assigned_panel.expires_at
    now = deadline - timedelta(seconds=1)
    monkeypatch.setattr(assigned, "_now", lambda: now)
    async with db_factory() as writer, db_factory() as waiter:
        await ReviewService(writer, ws).create(owner, payload)
        pid = await waiter.scalar(select(func.pg_backend_pid()))
        attempt = asyncio.create_task(ReviewService(waiter, ws).create(owner, payload))
        try:
            await _wait_for_blocker(writer, pid, attempt)
            now = deadline
            # Remove the competing population so only expiry can refuse the waiter.
            await writer.rollback()
            async with asyncio.timeout(8):
                with pytest.raises(AgentHubError, match="expired") as caught:
                    await attempt
            assert caught.value.code == "EVALUATION_CALIBRATION_INVALID"
            assert caught.value.status_code == 422
            await waiter.commit()
        finally:
            if not attempt.done():
                attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)

    async with db_factory() as db:
        assert not await db.scalar(
            select(JudgeCalibrationRun.id).where(JudgeCalibrationRun.workspace_id == ws)
        )
        payload.assigned_panel.expires_at = now + timedelta(hours=1)
        renewed = await ReviewService(db, ws).create(owner, payload)
        assert renewed.review_set["assigned_at"] == now.isoformat()
