"""Exercise cross-panel boundaries and interview behavior without a network."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api import voice_interview
from apps.api.coach_auth import CoachAccess
from apps.api.coach_revocation import revoke_subscribers
from apps.api.voice_access import VoiceGrant
from packages.voice.contracts import TurnStats
from packages.voice.policy import continue_project, interview_mode
from packages.voice.runtime import _first_question


def grant():
    context = SimpleNamespace(workspace_id=str(uuid4()), user_id=str(uuid4()))
    access = CoachAccess(context, uuid4(), uuid4())
    return VoiceGrant(access, uuid4(), uuid4(), uuid4().hex, uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "subject_id",
        "agent_id",
        "workspace_id",
        "user_id",
        "agent_version_id",
        "conversation_id",
        "thread_id",
        None,
    ],
)
async def test_only_next_turn_on_the_same_panel_can_consume(change):
    session = grant()
    state = voice_interview.InterviewQuestions()
    first, previous = state.begin(session)
    assert previous is None
    state.finish(session.thread_id, first, TurnStats(interview_mode="project"), "怎样复核样本？")
    updated = replace(session, request_key=uuid4().hex)
    if change in ("subject_id", "agent_id"):
        updated = replace(updated, access=replace(updated.access, **{change: uuid4()}))
    elif change in ("workspace_id", "user_id"):
        setattr(updated.access.context, change, str(uuid4()))
    elif change:
        updated = replace(updated, **{change: uuid4()})
    _, cue = state.begin(updated)
    if change:
        assert cue is None
    else:
        assert cue.question == "怎样复核样本？" and "样本" not in repr(cue)
    state.finish(session.thread_id, first, TurnStats(interview_mode="project"), "晚到的追问？")
    assert state.begin(updated)[1] is None
    state.close()


@pytest.mark.asyncio
async def test_commit_revocation_and_idle_expiry_discard_the_slot(monkeypatch):
    session = grant()
    app = SimpleNamespace(state=SimpleNamespace())
    state = voice_interview.questions(app)
    slot, _ = state.begin(session)
    stats = TurnStats(interview_mode="project")
    state.finish(session.thread_id, slot, stats, "怎样定位根因？")
    revoke_subscribers(SimpleNamespace(app=app), session.thread_id)
    state.finish(session.thread_id, slot, stats, "晚到的追问？")
    monkeypatch.setattr(voice_interview, "_IDLE_SECONDS", 0.005)
    slot, cue = state.begin(session)
    assert cue is None
    state.finish(session.thread_id, slot, stats, "怎样定位根因？")
    await asyncio.sleep(0.02)
    assert state.begin(session)[1] is None
    state.close()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("你具体做了什么？请提供细节。", "你具体做了什么？"),
        ("怎么检测断网，以及怎么补发？", "怎么检测断网？"),
        ("你负责过哪项建设，具体做了哪些工作？", "你负责过哪项建设？"),
        ("如何比较成本以及吞吐？", "如何比较成本以及吞吐？"),
        ("你判断是否可用时，依据是什么？", "你判断是否可用时，依据是什么？"),
        ("请先讲一下你的职责。", ""),
    ],
)
def test_one_interviewer_question(raw, expected):
    assert _first_question(raw) == expected


def test_switch_modes_without_matching_a_catalog_title():
    assert interview_mode("围绕可观测性向我发难") == "interview"
    assert interview_mode("别问项目了，考我网络基础") == "interview"
    assert interview_mode("从我负责的旧书流转功能开始深挖吧") == "project"
    assert interview_mode("请盘问我，我在团队里负责排障") == "project"
    assert continue_project("请继续追问")
    assert not continue_project("考我一道数据库八股")
