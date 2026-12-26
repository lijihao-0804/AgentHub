"""Signed grant to the actual persisted question. No remote provider."""

import pytest

from packages.core.project_material import cited_probe, interview_evidence, parse_material
from tests.integration.test_coach_code import _absent, _open
from tests.integration.test_coach_lesson import _status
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


async def test_public_worker_mechanism_and_correction_at_actual_delivery(db_factory, monkeypatch):
    # AgentHub 0545942b: apps/worker/health.py and apps/api/worker_health.py.
    client, owner, model = await classroom(db_factory, monkeypatch)
    settings = client._transport.app.state.settings
    monkeypatch.setattr(settings, "coach_project_strategy", "progressive")
    opening = "【S5】团队：消费心跳以队列为单位写入，设置十五秒过期时间。"
    update = opening + "【S7】团队：消费心跳只有在队列仍有实际订阅时才续签。"
    final = update + "【S2】本人：更正，我只核验消费心跳过期，并未编写续签逻辑。"
    _script(monkeypatch, model, ("A",), ("B",), ("UNTRUSTED OUTPUT",))
    async with client:
        path, thread = await _open(client, owner)
        questions = []
        for i, brief in enumerate((opening, update, final)):
            payload = _body(owner, path, brief)
            run, turn, events = await _post(client, path, owner, payload)
            assert len(model.requests) == i + 1
            expected = interview_evidence(parse_material(brief), strategy="progressive")
            prompt = model.requests[i].messages[-1].content
            assert "核验方法" in prompt
            assert "消费心跳" in prompt
            question = cited_probe(expected, ("A", "B", "UNTRUSTED OUTPUT")[i])
            assert _check_text(events, question, live=True) == [question]
            status = await _status(client, owner, path, thread, run, question)
            again, rt, replay = await _post(client, path, owner, payload)
            assert (again, rt, len(model.requests)) == (run, turn, i + 1)
            _check_text(replay, question, live=False)
            _absent(
                ("UNTRUSTED OUTPUT", brief, payload["learning_context"]["signature"]),
                (status, events, replay),
            )
            questions.append(question)
        assert len(set(questions)) == 3
        assert "【S2】" in questions[-1] and "核验" in questions[-1]
