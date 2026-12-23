"""Check the server-owned preference at the real model boundary, with an isolated DB."""

from uuid import uuid4

import pytest

from tests.integration.test_coach_code import _open, _submit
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


async def test_immediate_response_is_scoped_to_a_simple_request(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    async with client:
        path, _ = await _open(client, headers)
        for question, presentation, fast in (
            ("你好", "interactive-v1", True),
            (
                "为什么把线程池的任务队列加大后，用户等到结果的时间反而可能更长？",
                "interactive-v1",
                True,
            ),
            ("数据库为什么会发生幻读，请用动画展示", "interactive-v1", False),
            ("请推导平均响应时间与最大响应时间之间的关系。", "interactive-v1", False),
            ("什么是数据库事务？", None, True),
            ("请演示第146题的缓存淘汰过程", "interactive-v1", False),
            (
                "用两句话说明为什么 LRU 里读取一个已存在的键也要更新顺序。不要图。",
                "interactive-v1",
                True,
            ),
        ):
            body = {"input_text": question, "client_token": uuid4().hex}
            if presentation:
                body["presentation"] = presentation
            sent = len(model.requests)
            delivery = await _submit(client, headers, path, body)
            assert len(model.requests) == sent + 1
            assert model.requests[-1].prefer_immediate_text is fast, question
            assert await _submit(client, headers, path, body) == delivery
            assert len(model.requests) == sent + 1
        forged = await client.post(
            path + "/turns/stream",
            headers=headers,
            json={
                "client_token": uuid4().hex,
                "input_text": "分析代码",
                "prefer_immediate_text": True,
            },
        )
        assert forged.status_code == 422
        assert len(model.requests) == 7
