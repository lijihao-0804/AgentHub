"""Selection identity and admission races using synthetic, in-memory Coach records."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.api import coach_turns
from apps.api.routes import coach
from packages.agent_runtime.models import AgentRun, RunStep
from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import ThreadTurn
from tests.unit.test_coach_interactive_d7_event import _post, _receipts, _source
from tests.unit.test_coach_presentation_read import site, store

__all__ = ["site", "store"]
pytestmark = pytest.mark.asyncio

_SAMPLE = dict(type="example", kind="binary_search", input=[1, 7, 17, 29], target=29)


async def test_identical_material_does_not_authorize_another_source_or_subject(site, monkeypatch):
    _source(site, _SAMPLE)
    s = site.store
    other_run, other_turn, other_token = uuid4(), uuid4(), uuid4().hex
    with s.engine.begin() as db:
        for model, changes in (
            (AgentRun, dict(id=other_run, thread_turn_id=other_turn)),
            (ThreadTurn, dict(id=other_turn, agent_run_id=other_run, client_token=other_token)),
            (CoachRequest, dict(client_token=other_token)),
            (RunStep, dict(id=uuid4(), agent_run_id=other_run)),
        ):
            table = s.tables[model]
            row = db.execute(table.select()).mappings().one()
            db.execute(table.insert(), dict(row) | changes)

    submit = AsyncMock()
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    token = uuid4().hex
    await _post(site, token, frame=1)
    receipt = _receipts(site, token)
    assert len(receipt) == 1
    assert json.loads(submit.await_args.kwargs["material_text"])["selected_state"]["value"] == 17
    for changes, status in (
        (dict(access=replace(site.access, subject_id=uuid4())), 404),
        (dict(run_id=str(other_run)), 409),
        (dict(sample=_SAMPLE), 409),
    ):
        with pytest.raises(AgentHubError) as error:
            await _post(site, token, frame=1, **changes)
        assert error.value.status_code == status
        assert _receipts(site, token) == receipt
    submit.assert_awaited_once()


async def test_competing_cues_after_both_sources_read(site, monkeypatch):
    _source(site, dict(type="animation", problem_id=146))
    token = uuid4().hex
    submit = AsyncMock(return_value="accepted")
    monkeypatch.setattr(coach, "submit_coach_turn", submit)
    barrier = asyncio.Barrier(2)
    reserve = coach.reserve_request

    async def both_ready(*args, **kwargs):
        await asyncio.wait_for(barrier.wait(), timeout=2)
        await reserve(*args, **kwargs)

    monkeypatch.setattr(coach, "reserve_request", both_ready)
    cues = ["访问甲", "访问乙"]
    results = await asyncio.gather(
        *(_post(site, token, frame=2, cue=cue) for cue in cues), return_exceptions=True
    )
    assert results.count("accepted") == 1
    winner = results.index("accepted")
    assert isinstance(results[1 - winner], AgentHubError)
    assert results[1 - winner].status_code == 409
    assert len(_receipts(site, token)) == 1
    submit.assert_awaited_once()
    state = json.loads(submit.await_args.kwargs["material_text"])["selected_state"]
    assert (state["frame"], state["cue"]) == (2, cues[winner])


async def test_revoke_after_reservation_before_open_and_replay(site, monkeypatch):
    _source(site, _SAMPLE)
    token = uuid4().hex
    reserve = coach.reserve_request

    async def revoke_after_reserve(*args, **kwargs):
        await reserve(*args, **kwargs)
        with site.store.engine.begin() as db:
            db.execute(
                site.store.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC))
            )

    monkeypatch.setattr(coach, "reserve_request", revoke_after_reserve)
    monkeypatch.setattr(coach_turns, "get_coach_runtime", lambda _: site.app.state)
    site.app.state.session_factory = site.app.state.db_session_factory
    threads = Mock()
    monkeypatch.setattr(coach_turns, "coach_threads", threads)
    for frame in (1, 1, 0):
        with pytest.raises(AgentHubError) as error:
            await _post(site, token, frame=frame)
        assert error.value.status_code == 404
    assert len(_receipts(site, token)) == 1
    threads.assert_not_called()
