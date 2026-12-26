"""Plain IF lab drafts through ASGI, scoped history and a synthetic model."""

from uuid import uuid4

import pytest

from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_lesson import _conflict, _status
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_ASK = (
    "Java 线程池初始为空，核心线程数 2，最多 4 个线程。连续提交 5 个任务，"
    "期间没有任务完成，线程都能成功创建。使用 ThreadPoolExecutor，队列容量 1。"
    "第 3 步，当前状态：线程接手任务 1、2，排队等待的任务为 3。"
    "仅看这一步，应该核对哪条接纳条件？请只给线索，不揭示后续结果。"
)
_HINT = "第 3 步结束时，等待中的任务数和队列容量有什么关系？"
_MARKER = "本轮教学偏好只限定这次工程练习"
_PRIVATE = (_MARKER, "UnsentLabAnswer", "[[ui:", "以下为核对资料")


def _body(text):
    return {"input_text": text, "client_token": uuid4().hex, "presentation": "interactive-v1"}


async def test_practice_history_is_scoped_and_temporary_and_replay_is_free(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    turns = (
        (_ASK, "只给单点线索", _HINT),
        ("我认为队列还有空位。", "实际作答", "对照容量和等待数，哪个数字支持这个判断？"),
        ("我想重答上一题。", "原题重答", _HINT),
        ("我更正，队列没有空位。", "原题重答", "你已按容量和等待数修正了判断。"),
        (
            "换个场景再练一道同类题。",
            "同类重练",
            "打印服务的队列容量为 2，正在等待 1 项，还能容纳几项？",
        ),
        ("什么是线程池？", None, "线程池复用工作线程来执行提交的任务。"),
        ("我答扩容。", None, "你指的是哪一次提交？"),
    )
    _script(monkeypatch, model, *((answer,) for _, _, answer in turns), ("请补充题目。",))
    history, expected = [], {}
    async with client:
        path, thread = await _open(client, owner)
        for text, rule, answer in turns:
            body = _body(text)
            if text == _ASK:
                body["page_context"] = {"public_notes": "UnsentLabAnswer"}
            run, turn, events = await _post(client, path, owner, body)
            if text == _ASK:
                # The runtime may replace the model's wording with a local hint.
                # The delivered wording must be the one in history and replay.
                answer = events[-1]["payload"]["output"]
                assert answer.endswith("？") and answer.count("？") == 1
                assert "任务 5" not in answer and "新线程接手" not in answer
            _check_text(events, answer, live=True)
            _absent(_PRIVATE, events)
            receipt = await _status(client, owner, path, thread, run, answer)
            assert "interactive_view" not in receipt
            sent = model.requests[-1]
            messages = [m for m in sent.messages if m.role in ("user", "assistant")]
            assert [(m.role, m.content) for m in messages[:-1]] == history
            _absent(_PRIVATE, messages[:-1])
            task = messages[-1].content
            assert task.count(text) == 1
            if rule:
                assert rule in task and _MARKER in task and not sent.prefer_immediate_text
                assert receipt["presentation_status"] == "not_requested"
                _absent(_PRIVATE[1:], task)
            else:
                assert _MARKER not in task
            if text == "什么是线程池？":
                assert sent.prefer_immediate_text
            if text == _ASK:
                first = body, run, turn, answer
            history.extend([("user", text), ("assistant", answer)])
            expected[run] = turn, text

        body, run, turn, first_answer = first
        replay_run, replay_turn, replay = await _post(client, path, owner, body)
        assert (replay_run, replay_turn) == (run, turn)
        _check_text(replay, first_answer, live=False)
        await _conflict(client, owner, path, {**body, "page_context": {"public_notes": "changed"}})
        assert len(model.requests) == len(turns)
        await _check_storage(db_factory, thread, expected, (_MARKER, "UnsentLabAnswer"))

        other, _ = await _open(client, owner)
        await _post(client, other, owner, _body("我认为队列还有空位。"))
        _absent((_MARKER, _ASK, _HINT), model.requests[-1].messages)
        assert len(model.requests) == len(turns) + 1
