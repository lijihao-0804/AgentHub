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


@pytest.mark.parametrize("spoken", [False, True])
async def test_measured_uses_only_reapproved_facts_with_immutable_replay(
    db_factory, monkeypatch, spoken
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    monkeypatch.setattr(client._transport.app.state.settings, "coach_project_strategy", "measured")
    opening = "【S6】团队：进度核查，预期导出数为26份，归档数为20份。"
    statement = (
        "核查时，最终导出成功的有二十六份。"
        if spoken
        else "核查时，进度核查这边的导出数确实是26份。"
    )
    second = opening + "【S2】团队：" + statement
    third = second + "【S3】团队：进度核查的归档数为18份。"
    _script(monkeypatch, model, ("A",), ("YUA",), ("YNB",), ("UUB 试图回显26份",))
    async with client:
        path, thread = await _open(client, owner)
        for i, (raw, vote, expected) in enumerate(
            [
                (opening, "A", "第一项"),
                (second, "YUA", "第二项"),
                (third, "YNB", "重放"),
                (opening, "UUB 试图回显26份", "第一项"),
            ]
        ):
            body = _body(owner, path, raw)
            run, turn, events = await _post(client, path, owner, body)
            ev = interview_evidence(parse_material(raw), strategy="measured")
            question = cited_probe(ev, vote)
            assert expected in question
            assert _check_text(events, question, live=True) == [question]
            status = await _status(client, owner, path, thread, run, question)
            again, rt, replay = await _post(client, path, owner, body)
            assert (again, rt, len(model.requests)) == (run, turn, i + 1)
            _check_text(replay, question, live=False)
            _absent(
                ("UUB 试图", "26份", "18份", "进度核查", body["learning_context"]["signature"]),
                (status, events, replay),
            )
            prompt = model.requests[-1].messages[-1].content
            assert "进度核查" in prompt
            assert ("18份" in prompt) == (i == 2)
            if i == 3:
                _absent(("18份", "核查时"), [m.content for m in model.requests[-1].messages])
