"""DEV07: signed one-turn project evidence through ASGI and isolated PostgreSQL."""

from uuid import uuid4

import pytest

from packages.core.project_material import PROJECT_REQUEST
from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_lesson import _status
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_project_materials import (
    _body,
    classroom,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]

_WORD = "RenewalOrchidCanary"
_SUMMARY = f"{_WORD} 消息重投与消费去重。"
_BRIEF = "【S7】团队：" + _SUMMARY


@pytest.mark.parametrize("renew", [True, False], ids=["reattached", "omitted"])
async def test_project_summary_requires_fresh_turn_grant(db_factory, monkeypatch, renew):
    client, owner, model = await classroom(db_factory, monkeypatch)
    # Even an attempted provider echo must not turn the marker into durable history.
    _script(monkeypatch, model, ("【S99】", _WORD), ("A",) if renew else ("普通回复",))
    async with client:
        path, thread = await _open(client, owner)
        first = _body(owner, path, _BRIEF)
        token = uuid4().hex
        second = (
            _body(owner, path, _BRIEF, token)
            if renew
            else dict(input_text="继续下一题。", client_token=token)
        )
        private = (_WORD, _BRIEF, first["learning_context"]["signature"])
        if renew:
            signature = second["learning_context"]["signature"]
            assert signature != private[-1]
            private += (signature,)
        expected = {}
        for index, body in enumerate((first, second), start=1):
            if index == 2:
                # Neither a bare project prompt nor a copied signature grants this new key.
                for payload, status in (
                    (dict(input_text=PROJECT_REQUEST, client_token=token), 422),
                    (first | {"client_token": token}, 403),
                ):
                    rejected = await client.post(
                        path + "/turns/stream", headers=owner, json=payload
                    )
                    assert rejected.status_code == status
                    _absent(private, rejected.text)
                assert len(model.requests) == 1

            run, turn, live = await _post(client, path, owner, body)
            assert len(model.requests) == index
            messages = [m.content for m in model.requests[-1].messages]
            _absent(private[1:], messages)
            _absent((_WORD,), messages[:-1])
            answer = live[-1]["payload"]["output"]
            if index == 1 or renew:
                assert _SUMMARY in messages[-1] and messages[-1].count(_WORD) == 1
                assert answer.startswith("【S7】") and answer.endswith("？")
            else:
                _absent((_WORD, _SUMMARY), messages)
                assert body["input_text"] in messages[-1] and answer == "普通回复"
            _check_text(live, answer, live=True)
            result = await _status(client, owner, path, thread, run, answer)
            again, same_turn, replay = await _post(client, path, owner, body)
            assert (again, same_turn, len(model.requests)) == (run, turn, index)
            _check_text(replay, answer, live=False)
            _absent(private, (live, result, replay))
            expected[run] = turn, body["input_text"]

        assert len(expected) == 2
        await _check_storage(db_factory, thread, expected, private)
        assert (await client.delete(path, headers=owner)).status_code == 204
        for old, body in zip(expected, (first, second), strict=True):
            target = f"{path}/runs/{old}"
            for response in (
                await client.get(target, headers=owner),
                await client.get(target + "/stream?after_sequence=0", headers=owner),
                await client.post(path + "/turns/stream", headers=owner, json=body),
                await client.post(
                    path + "/turns/resolve",
                    headers=owner,
                    json={"client_token": body["client_token"]},
                ),
            ):
                assert response.status_code == 404
                _absent((*private, "【S7】", "普通回复"), response.text)
        assert len(model.requests) == 2
