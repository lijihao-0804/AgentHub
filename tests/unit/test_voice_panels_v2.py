"""Panel lifetime and generation checks. No media, provider or persistence."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api import voice_interview
from apps.api.coach_auth import CoachAccess
from apps.api.coach_revocation import revoke_subscribers
from apps.api.voice_access import VoiceGrant
from packages.voice.contracts import TurnStats

pytestmark = pytest.mark.asyncio


@pytest.fixture
def grant():
    context = SimpleNamespace(workspace_id=str(uuid4()), user_id=str(uuid4()))
    access = CoachAccess(context, uuid4(), uuid4())
    return VoiceGrant(access, uuid4(), uuid4(), uuid4().hex, uuid4())


@pytest.fixture
def history():
    slots = voice_interview.InterviewQuestions()
    try:
        yield slots
    finally:
        slots.close()


def _publish(history, grant):
    panel, _ = history.begin(grant)
    state = SimpleNamespace(finished=False, private="synthetic-material")
    history.finish_practice(grant.thread_id, panel, state)
    return panel, state


async def test_ordinary_control_still_delivers_exactly_one_cue(history, grant):
    panel, previous = history.begin(grant)
    assert previous is None and panel.practice is None
    history.finish(grant.thread_id, panel, TurnStats(intent="control"), "下一题，如何发现死锁？")
    next_panel, cue = history.begin(replace(grant, request_key=uuid4().hex))
    assert next_panel.practice is None
    assert cue.mode == "interview" and cue.question == "下一题，如何发现死锁？"
    assert history.begin(grant)[1] is None


async def test_practice_does_not_reissue_an_old_ordinary_question(history, grant):
    panel, _ = history.begin(grant)
    history.finish(grant.thread_id, panel, TurnStats(interview_mode="project"), "如何排查？")
    active, previous = history.begin(grant)
    assert active.practice is None and previous.mode == "project"
    state = SimpleNamespace(finished=False)
    history.finish_practice(grant.thread_id, active, state)
    resumed, previous = history.begin(grant)
    assert previous is None and resumed.practice is state


async def test_new_request_inherits_only_the_live_practice(history, grant):
    old, state = _publish(history, grant)
    assert "synthetic-material" not in repr(old)
    panel, cue = history.begin(replace(grant, request_key=uuid4().hex))
    assert panel is not old and old.timer.cancelled() and old.practice is None
    assert panel.practice is state and cue is None
    # The route removes the state before processing. A missing done cannot
    # accidentally publish a new state or reissue the consumed one.
    panel.practice = None
    assert history.begin(grant)[0].practice is None


@pytest.mark.parametrize(
    "field",
    [
        "workspace_id",
        "user_id",
        "subject_id",
        "agent_id",
        "agent_version_id",
        "conversation_id",
        "thread_id",
    ],
)
async def test_practice_requires_all_grant_dimensions(history, grant, field):
    old, _ = _publish(history, grant)
    if field in ("workspace_id", "user_id"):
        context = SimpleNamespace(**vars(grant.access.context))
        setattr(context, field, str(uuid4()))
        other = replace(grant, access=replace(grant.access, context=context))
    elif field in ("subject_id", "agent_id"):
        other = replace(grant, access=replace(grant.access, **{field: uuid4()}))
    else:
        other = replace(grant, **{field: uuid4()})
    panel, cue = history.begin(other)
    assert panel.practice is None and cue is None
    if field != "thread_id":
        assert old.practice is None and history.begin(grant)[0].practice is None


async def test_expired_before_timer_callback_cannot_renew(history, grant, monkeypatch):
    panel, _ = history.begin(grant)
    monkeypatch.setattr(voice_interview, "_IDLE_SECONDS", 0)
    history.finish_practice(grant.thread_id, panel, SimpleNamespace(finished=False))
    # Stay on this event-loop tick so the scheduled discard has not run.
    assert panel.practice is not None
    monkeypatch.setattr(voice_interview, "_IDLE_SECONDS", 180)
    history.finish_practice(grant.thread_id, panel, SimpleNamespace(finished=False))
    assert panel.practice is None and panel.timer.cancelled()
    assert history.begin(grant)[0].practice is None


async def test_begin_does_not_inherit_after_deadline(history, grant, monkeypatch):
    panel, _ = history.begin(grant)
    monkeypatch.setattr(voice_interview, "_IDLE_SECONDS", 0)
    history.finish_practice(grant.thread_id, panel, SimpleNamespace(finished=False))
    assert history.begin(grant)[0].practice is None


async def test_revocation_clears_prior_and_blocks_late_publication(history, grant):
    app = SimpleNamespace(state=SimpleNamespace(voice_questions=history))
    old, state = _publish(history, grant)
    revoke_subscribers(SimpleNamespace(app=app), grant.thread_id)
    assert old.practice is None and old.timer.cancelled()
    history.finish_practice(grant.thread_id, old, state)
    assert history.begin(grant)[0].practice is None


@pytest.mark.parametrize("finished", [False, True])
async def test_late_done_cannot_replace_or_discard_new_generation(history, grant, finished):
    old, _ = _publish(history, grant)
    current, expected = _publish(history, grant)
    timer = current.timer
    history.finish_practice(grant.thread_id, old, SimpleNamespace(finished=finished))
    history.finish(grant.thread_id, old, TurnStats(intent="control"), "旧结果")
    assert current.timer is timer and not timer.cancelled()
    assert history.begin(grant)[0].practice is expected


async def test_finished_summary_discards_without_resurrection(history, grant):
    old, state = _publish(history, grant)
    panel, _ = history.begin(grant)
    history.finish_practice(grant.thread_id, panel, SimpleNamespace(finished=True))
    assert panel.timer.cancelled() and panel.practice is None
    history.finish_practice(grant.thread_id, panel, state)
    history.finish_practice(grant.thread_id, old, state)
    assert history.begin(grant)[0].practice is None


async def test_close_and_eviction_release_opaque_state(history, grant, monkeypatch):
    monkeypatch.setattr(voice_interview, "_MAX_PANELS", 1)
    first, state = _publish(history, grant)
    second, _ = _publish(history, replace(grant, thread_id=uuid4()))
    assert first.practice is None and first.timer.cancelled()
    history.finish_practice(grant.thread_id, first, state)
    history.close()
    assert second.practice is None and second.timer.cancelled()
