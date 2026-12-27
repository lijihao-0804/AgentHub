"""Signed project turns through Coach ASGI and isolated PostgreSQL, with a scripted model."""

from uuid import uuid4

import pytest

from packages.core.project_material import PROJECT_REQUEST
from tests.integration.test_coach_code import _absent, _check_storage, _open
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

_OPENING = "【S6】团队：进度核查，预期导出数为26份，归档数为20份。"
_ARCHIVE = "【S3】团队：进度核查的归档数为18份。"
_PRIVATE = (
    "进度核查",
    "送审",
    "31份",
    "26份",
    "二十六份",
    "20份",
    "18份",
    "⟦",
    "⟧",
    "【S99】",
    "DraftCanary",
    "2,0",
    "2,3",
)


async def _hidden(client, path, headers, run, body, question):
    target = f"{path}/runs/{run}"
    for response in (
        await client.get(target, headers=headers),
        await client.get(target + "/stream?after_sequence=0", headers=headers),
        await client.post(path + "/turns/stream", headers=headers, json=body),
    ):
        assert response.status_code == 404, response.text
        _absent((*_PRIVATE, question, body["learning_context"]["signature"]), response.text)


@pytest.mark.parametrize("spoken", [False, True])
async def test_bound_tracks_only_current_positions_and_replays_the_public_question(
    db_factory, monkeypatch, spoken
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    monkeypatch.setattr(client._transport.app.state.settings, "coach_project_strategy", "bound")
    actual = "二十六份" if spoken else "26份"
    statement = (
        f"核查时，最终导出成功的有{actual}。"
        if spoken
        else f"核查时，进度核查这边的导出数确实是{actual}。"
    )
    second = _OPENING + "【S2】团队：本次送审31份。" + statement
    third = second + _ARCHIVE
    # Position 1 is an input count. Position 3 exists only in the third grant.
    _script(monkeypatch, model, ("A",), ("2,", "0"), ("2", ",3"), ("2,", "3"))
    cases = (
        (_OPENING, "【S6】", "第一项"),
        (second, "【S6】【S2】", "第二项"),
        (third, "【S6】【S2】【S3】", "第二项"),
        (second, "【S6】【S2】", "第一项"),
    )
    async with client:
        path, thread = await _open(client, owner)
        expected = {}
        receipts = []
        for i, (raw, labels, ordinal) in enumerate(cases, 1):
            body = _body(owner, path, raw)
            run, turn, live = await _post(client, path, owner, body)
            assert len(model.requests) == i
            question = live[-1]["payload"]["output"]
            assert question.startswith(labels) and question.count("【") == labels.count("【")
            assert ordinal in question
            assert ("偏差" in question) == (i == 3)
            assert _check_text(live, question, live=True) == [question]
            status = await _status(client, owner, path, thread, run, question)
            expected[run] = turn, PROJECT_REQUEST
            receipts.append((run, turn, body, question))
            _absent((*_PRIVATE, body["learning_context"]["signature"]), (live, status))

            messages = model.requests[-1].messages
            prompt = messages[-1].content
            assert "进度核查" in prompt
            _absent(("【S6】", "【S2】", "【S3】", body["learning_context"]["signature"]), messages)
            if i == 1:
                assert "⟦" not in prompt
                _absent(("26份", "20份"), [m.content for m in messages])
            else:
                assert "⟦1⟧31份" in prompt and f"⟦2⟧{actual}" in prompt
                assert ("⟦3⟧18份" in prompt) == (i == 3)
                assert "20份" not in prompt
                if i != 3:
                    _absent(("⟦3⟧", "18份"), [m.content for m in messages])

        # Replay older grants after the scope has changed, without a fifth model call.
        assert len(expected) == len(cases)
        for run, turn, body, question in receipts:
            again, rt, replay = await _post(client, path, owner, body)
            assert (again, rt, len(model.requests)) == (run, turn, len(cases))
            _check_text(replay, question, live=False)
            _absent((*_PRIVATE, body["learning_context"]["signature"]), replay)
        await _check_storage(db_factory, thread, expected, _PRIVATE)

        run, _, body, question = receipts[2]
        other = owner | {"X-Coach-Subject": str(uuid4())}
        await _hidden(client, path, other, run, body, question)
        assert (await client.delete(path, headers=owner)).status_code == 204
        await _hidden(client, path, owner, run, body, question)
        assert len(model.requests) == len(cases)


async def test_bound_split_draft_cannot_forge_a_source_or_publish_raw_text(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    monkeypatch.setattr(client._transport.app.state.settings, "coach_project_strategy", "bound")
    _script(monkeypatch, model, ("2,0", "【S", "99】DraftCanary", "⟦2⟧26份"))
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, _OPENING + "【S2】团队：本次送审31份。最终导出成功26份。")
        run, turn, live = await _post(client, path, owner, body)
        question = live[-1]["payload"]["output"]
        assert question.startswith("【S6】【S2】") and question.count("【") == 2
        assert "第一项" in question
        assert _check_text(live, question, live=True) == [question]
        status = await _status(client, owner, path, thread, run, question)
        again, rt, replay = await _post(client, path, owner, body)
        assert (again, rt, len(model.requests)) == (run, turn, 1)
        _check_text(replay, question, live=False)
        private = (*_PRIVATE, body["learning_context"]["signature"])
        _absent(private, (live, status, replay))
        await _check_storage(db_factory, thread, {run: (turn, PROJECT_REQUEST)}, private)


async def test_narrative_objective_exposes_only_field_labels_and_current_signed_observations(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    monkeypatch.setattr(client._transport.app.state.settings, "coach_project_strategy", "bound")
    heading = (
        "【S1】团队：周二 09:00 入仓75箱，其中31箱安排复验。预计 16:00 前复验合格28箱，返工3箱。"
    )
    seen = "【S2】团队：周二 13:40 查验，合格的实际有二十八箱。"
    changed = "【S3】团队：同日 15:35 统计，返工了四箱。"
    unknown = "【S4】团队：上周的合格记录是二十八箱，本周尚无记录。"
    missed = "【S3】团队：同日 15:35 统计，实际返工了四箱。"
    _script(monkeypatch, model, ("A",), ("1,0",), ("1,2",), ("1,0",), ("1,0",))
    secret = ("入仓", "75箱", "31箱", "16:00", "28箱", "3箱")
    async with client:
        path, thread = await _open(client, owner)
        records = {}
        for extra, focus in [
            ("", "第一项"),
            (seen, "第二项"),
            (seen + changed, "偏差"),
            (seen + missed, "如果原始记录"),
            (unknown, "第一项"),
        ]:
            body = _body(owner, path, heading + extra)
            run, turn, events = await _post(client, path, owner, body)
            records[run] = turn, PROJECT_REQUEST
            text = events[-1]["payload"]["output"]
            assert focus in text
            _absent((*secret, "二十八箱", "四箱", "⟦"), events)
            contents = [m.content for m in model.requests[-1].messages]
            assert "合格" in contents[-1] and "返工" in contents[-1]
            _absent(secret, contents)
            repeated, rt, replay = await _post(client, path, owner, body)
            assert (repeated, rt, len(model.requests)) == (run, turn, len(records))
            _check_text(replay, text, live=False)
        await _check_storage(db_factory, thread, records, secret)
        assert (await client.delete(path, headers=owner)).status_code == 204
        await _hidden(client, path, owner, run, body, text)
