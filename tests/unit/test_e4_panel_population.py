"""Synthetic service calls using the calibration suite's real SQLite ORM adapter."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.models import JudgeCalibrationRun, RubricVersion
from packages.evaluation.calibration.reviews import CalibrationSet, ReviewService
from packages.evaluation.scoring.models import EvaluationProfile
from tests.unit.test_eval05_calibration import session as memory_session

session = memory_session
pytestmark = pytest.mark.asyncio
V2 = "answer-quality-v2:" + "a" * 64


def _seat():
    return dict(actor_id=uuid4(), person_hash=uuid4().hex * 2, qualification_hash=uuid4().hex * 2)


async def _target(session, workspace, actor):
    fields = dict(workspace_id=workspace, name=f"synthetic-{uuid4().hex}", created_by=actor)
    profile = EvaluationProfile(**fields)
    rubric = RubricVersion(**fields, version="1")
    session.add(profile)
    session.add(rubric)
    await session.commit()
    return dict(profile_id=profile.id, rubric_version_id=rubric.id)


def _batch(target, name, *, legacy=False, families=True):
    return dict(
        **target,
        scorer_id=name,
        model="synthetic",
        language="en",
        prompt_version="old" if legacy else V2,
        opaque_keys=not legacy,
        assigned_panel=None
        if legacy
        else dict(
            reviewers=[_seat(), _seat()],
            adjudicator=_seat(),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        ),
        samples=[
            dict(
                key=f'{name}."[{i}]"',
                split=split,
                prompt=f"{name} question {i}",
                answer=f"{name} answer {i}",
                reference="synthetic",
                prediction="PASS",
                family_id=f"{name}:group {i}" if families else None,
            )
            for i, split in enumerate(("DEV", "HOLDOUT", "HOLDOUT"))
        ],
    )


@pytest.mark.parametrize("previous,candidate", [(0, 1), (1, 0), (1, 2)])
@pytest.mark.parametrize("match", ["prompt", "normalized", "family", "ordinal"])
async def test_overlap_is_anonymous_and_read_only(session, previous, candidate, match):
    workspace, actor = uuid4(), uuid4()
    service = ReviewService(session, workspace)
    target = await _target(session, workspace, actor)
    old = _batch(target, "old", legacy=True, families=match in ("family", "ordinal"))
    new = _batch(target, "new")
    a, b = old["samples"][previous], new["samples"][candidate]
    if match == "ordinal":
        a["family_id"], b["family_id"] = "17", "１７"
    elif match == "family":
        b["family_id"] = f"ＯＬＤ:GROUP   {previous}"
    elif match == "normalized":
        b["prompt"] = f"ＯＬＤ\t Question   {previous}"
    else:
        b["prompt"] = a["prompt"]
    history = await service.create(actor, CalibrationSet(**old))
    await session.commit()
    frozen = deepcopy(history.review_set)
    payload = CalibrationSet(**new)
    for action in (service.preview, service.create):
        with pytest.raises(AgentHubError) as error:
            await action(actor, payload)
        assert error.value.status_code == 422
        assert error.value.code == "EVALUATION_CALIBRATION_INVALID"
        assert error.value.message == "Use an independent calibration population."
    saved = (await session.scalars(select(JudgeCalibrationRun))).one()
    assert saved.id == history.id and saved.review_set == frozen


async def test_dev_reuse_and_disjoint_namespaces_do_not_block(session):
    workspace, actor = uuid4(), uuid4()
    service = ReviewService(session, workspace)
    target = await _target(session, workspace, actor)
    old, new = _batch(target, "old"), _batch(target, "new")
    await service.create(actor, CalibrationSet(**old))
    await session.commit()
    new["samples"][0] = old["samples"][0]
    new["samples"][1]["prompt"] = old["samples"][2]["family_id"]
    new["samples"][2]["family_id"] = old["samples"][1]["prompt"]
    payload = CalibrationSet(**new)
    assert (await service.preview(actor, payload))["sample_count"] == 3
    await service.create(actor, payload)
    await session.commit()
    with pytest.raises(AgentHubError, match="independent"):
        await service.preview(actor, payload)


async def test_scope_is_workspace_not_profile_or_status(session):
    actor, workspace, other = uuid4(), uuid4(), uuid4()
    target = await _target(session, workspace, actor)
    previous = _batch(target, "old")
    history = await ReviewService(session, workspace).create(actor, CalibrationSet(**previous))
    history.status = "REJECTED"
    await session.commit()
    for ws in (other, workspace):
        fresh = await _target(session, ws, actor)
        new = _batch(fresh, "new")
        new["samples"][0]["family_id"] = previous["samples"][2]["family_id"]
        service = ReviewService(session, ws)
        if ws == other:
            await service.create(actor, CalibrationSet(**new))
            await session.commit()
        else:
            with pytest.raises(AgentHubError, match="independent"):
                await service.create(actor, CalibrationSet(**new))
