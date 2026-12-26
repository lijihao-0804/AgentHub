"""Inspect the emitted text, confirmed output and replay of a split spoiler."""

from uuid import uuid4

import pytest

from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_lesson import _status
from tests.integration.test_coach_presentation import _check_step, _check_text, _post, _script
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


async def test_buffer_only_confirmed_practice_and_persist_checked_reply(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    spoiler = ("答案是", "投递两次，业务写入两次。", "你怎么判断？")
    _script(monkeypatch, model, spoiler, ("已经记下你的成绩。",), spoiler)
    async with client:
        path, thread = await _open(client, owner)
        expected = {}
        for question, safe in (
            (
                "消费者在本地事务提交后、消息确认前退出。第 2 步，已写入，未确认。"
                "只看这一步，哪些状态在消费者退出后还能保留？请只给线索，不揭示后续结果。",
                "只看当前状态，哪条记录能证明本地事务是否已经提交？",
            ),
            ("我认为消息还没确认。", "目前证据不足，哪条已知条件可以核实这个判断？"),
        ):
            body = dict(
                client_token=uuid4().hex, input_text=question, presentation="interactive-v1"
            )
            run, turn, events = await _post(client, path, owner, body)
            assert _check_text(events, safe, live=True) == [safe]
            expected[run] = turn, question
            await _check_step(db_factory, run, None)
            await _status(client, owner, path, thread, run, safe)
            replay_run, replay_turn, replay = await _post(client, path, owner, body)
            assert (replay_run, replay_turn) == (run, turn)
            _check_text(replay, safe, live=False)
            _absent((*spoiler, "记下你的成绩"), (events, replay))
        assert len(model.requests) == 2
        await _check_storage(db_factory, thread, expected, (*spoiler, "记下你的成绩"))
        body = dict(client_token=uuid4().hex, input_text="退出练习，直接讲结果。")
        _, _, events = await _post(client, path, owner, body)
        assert _check_text(events, "".join(spoiler), live=True) == list(spoiler)
        assert len(model.requests) == 3
