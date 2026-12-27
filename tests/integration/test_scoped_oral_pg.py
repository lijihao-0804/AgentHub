"""The opt-in selector must not allow unconfirmed figures into a real Run."""

import pytest

from tests.integration.test_coach_code import _absent, _open
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_project_materials import _body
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


async def test_verified_scoped_project_question(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    monkeypatch.setattr(
        client._transport.app.state.settings, "coach_project_strategy", "scoped_oral"
    )
    _script(monkeypatch, model, ("2,", "1"), ("A",))
    raw = (
        "【S1】团队：我们做仓储。约好当班封装至少40包，破损最多1包。"
        "【S3】团队：刚才说封装二包不对，实际封装四十包，破损两包。"
    )
    async with client:
        path, _ = await _open(client, owner)
        second, _ = await _open(client, owner)
        body = _body(owner, path, raw)
        cross = await client.post(second + "/turns/stream", headers=owner, json=body)
        assert cross.status_code == 403 and not model.requests
        withdrawn = _body(owner, path, raw + "我撤回授权。")
        stop = await client.post(path + "/turns/stream", headers=owner, json=withdrawn)
        assert stop.status_code == 422 and not model.requests
        run, turn, events = await _post(client, path, owner, body)
        question = events[-1]["payload"]["output"]
        assert question.startswith("【S1】【S3】") and "第二项" in question
        assert _check_text(events, question, live=True) == [question]
        _absent(("二包", "破损两包", "2,1"), question)
        assert "四十包" in model.requests[0].messages[-1].content
        replay, second_turn, _ = await _post(client, path, owner, body)
        assert (replay, second_turn) == (run, turn)
        uncertain = raw.replace("我们做仓储。", "这次只覆盖部分记录。")
        _, _, events = await _post(client, path, owner, _body(owner, path, uncertain))
        assert len(model.requests) == 2
        assert "同一对象" in events[-1]["payload"]["output"]
        _absent(("四十包", "破损", "两包", "40包"), model.requests[-1].messages)
