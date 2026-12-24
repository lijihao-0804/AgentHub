"""Local, deterministic continuity checks. No media, ledger or provider."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from apps.api import voice_interview
from packages.voice.contracts import TurnStats, VoiceError
from packages.voice.practice import Brief, PracticeState, advance, plan
from packages.voice.practice_turn import PracticeTurn
from tests.unit.test_voice_interview import grant

pytestmark = pytest.mark.asyncio


@pytest.fixture
def history():
    slots = voice_interview.InterviewQuestions()
    try:
        yield slots
    finally:
        slots.close()


def _publish(history, session, question):
    panel, _ = history.begin(session)
    state = PracticeState(Brief("运营", "合成项目", "project"))
    text = "请开始项目面试。"
    state = advance(state, text, question, plan(state, text))
    history.finish_practice(session.thread_id, panel, state)
    return panel, state


@pytest.mark.parametrize("action", ["no-consent", "different-brief", "cancelled"])
async def test_unpublished_attempts_cannot_extend_private_history(history, monkeypatch, action):
    session = grant()
    first, state = _publish(history, session, "如何检查样本？")
    deadline = first.timer.when()
    loop = asyncio.get_running_loop()
    with monkeypatch.context() as clock:
        for offset in (2, 1):
            clock.setattr(loop, "time", lambda offset=offset: deadline - offset)
            active, _ = history.begin(replace(session, request_key=uuid4().hex))
            turn = PracticeTurn(prior=active.practice)
            assert turn.prior is state
            if action == "no-consent":
                with pytest.raises(VoiceError):
                    turn.check_input()
            elif action == "different-brief":
                with pytest.raises(VoiceError):
                    turn.consent(replace(state.brief, material="另一份合成材料"))
            else:
                turn.consent(replace(state.brief))
                assert turn.state is state
            # No delivered done. No timer callback runs during this event-loop tick.
        clock.setattr(loop, "time", lambda: deadline)
        if action == "cancelled":
            history.finish_practice(session.thread_id, active, state)
        fresh, _ = history.begin(replace(session, request_key=uuid4().hex))
        assert fresh.practice is None


async def test_equal_briefs_resume_only_their_own_delivered_question(history, monkeypatch):
    a = grant()
    b = replace(a, conversation_id=uuid4(), thread_id=uuid4())
    first, left = _publish(history, a, "如何核对样本？")
    second, right = _publish(history, b, "谁决定了范围？")
    assert left.brief == right.brief
    deadline = first.timer.when()
    loop = asyncio.get_running_loop()
    with monkeypatch.context() as clock:
        clock.setattr(loop, "time", lambda: deadline - 1)
        for session, expected in ((b, right), (a, left)):
            panel, _ = history.begin(replace(session, request_key=uuid4().hex))
            turn = PracticeTurn(prior=panel.practice)
            turn.consent(replace(left.brief))
            assert turn.previous == expected.history[-1].question
            if session is a:
                history.finish_practice(a.thread_id, panel, turn.state)
                assert panel.timer.when() > deadline
        boundary = second.timer.when()
        clock.setattr(loop, "time", lambda: boundary)
        assert history.begin(replace(a, request_key=uuid4().hex))[0].practice is left
        assert history.begin(replace(b, request_key=uuid4().hex))[0].practice is None


async def test_discard_releases_question_even_if_old_handler_still_holds_panel(history):
    session = grant()
    panel, _ = history.begin(session)
    stats = TurnStats(interview_mode="project")
    history.finish(session.thread_id, panel, stats, "如何核对样本？")
    assert panel.cue is not None
    history.discard(session.thread_id)
    assert panel.cue is None
