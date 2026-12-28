"""Signed verified_oral through Coach ASGI, published runtime, fake gateway and real PG."""

import json
import time
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.core.project_material import PROJECT_REQUEST
from packages.core.project_readings import REQUEST
from packages.model_gateway.contracts import ModelStreamEventType
from packages.threads.coach_requests import CoachRequest
from tests.integration.test_coach_code import _absent, _check_storage, _open
from tests.integration.test_coach_learning import _signed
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

_PERSONAL = (
    "【S5】本人：计量时长呢，7分钟就是上限。回查件数起码13件。"
    "【S8】本人：计量时长最后核实是480秒。"
    "【S2】本人：复查结束后看表，回查件数刚好13件。"
)
_MIXED = (
    "【S5】本人：核查整组。计量时长呢，7分钟就是上限。回查件数起码13件。"
    "【S8】团队：计量时长最后核实是480秒。"
    "【S2】团队：复查结束后看表，回查件数刚好13件。"
)
_APPROVE = (
    "【S5】【S8】【S2】只核对项目口径，暂不判断个人贡献。"
    "对照第一项指标的预期与记录，你会先查哪个环节来定位可能的偏差？"
)
_VETO = "这些数据是否来自同一对象、版本和批次？"

_PRIVATE = ("计量时长", "回查件数", "480秒", "13件", "核查整组", "配对[指标", "复查结束后看表")


def _enable(client, monkeypatch):
    monkeypatch.setattr(
        client._transport.app.state.settings, "coach_project_strategy", "verified_oral"
    )


@pytest.mark.parametrize("raw", [_PERSONAL, _MIXED], ids=["personal", "mixed"])
@pytest.mark.parametrize("draft", ["A", "B"])
async def test_readings_signed_delivery_and_replay(db_factory, monkeypatch, raw, draft):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _enable(client, monkeypatch)
    _script(monkeypatch, model, (draft,), ("OrdinaryReply",))
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, raw)
        token = body["client_token"]
        run, turn, live = await _post(client, path, owner, body)
        assert len(model.requests) == 1
        messages = model.requests[0].messages
        prompt = messages[-1].content
        assert prompt.startswith(PROJECT_REQUEST + "\n" + REQUEST + "\n")
        (data,) = [json.loads(row) for row in prompt.splitlines() if row.startswith("{")]
        assert data["配对[指标,[记录序号,原文读数]]"] == [
            ["计量时长", [1, "480秒"]],
            ["回查件数", [2, "13件"]],
        ]
        signature = body["learning_context"]["signature"]
        _absent(
            (
                signature,
                raw,
                token,
                owner["X-Coach-Subject"],
                path.rsplit("/", 1)[1],
                "【S5】",
                "【S8】",
                "【S2】",
                "本人：",
                "团队：",
            ),
            messages,
        )
        answer = _APPROVE if draft == "A" else _VETO
        assert _check_text(live, answer, live=True) == [answer]
        status = await _status(client, owner, path, thread, run, answer)
        now = int(time.time())
        renewed = _signed(
            owner,
            path,
            token,
            issued_at=now - 10,
            expires_at=now + 65,
            facts=body["learning_context"]["facts"],
        )
        assert signature != renewed["signature"]
        again, same, replay = await _post(client, path, owner, dict(body, learning_context=renewed))
        assert (again, same, len(model.requests)) == (run, turn, 1)
        _check_text(replay, answer, live=False)
        changed = _body(owner, path, raw + " ", token)
        conflict = await client.post(path + "/turns/stream", headers=owner, json=changed)
        assert conflict.status_code == 409 and len(model.requests) == 1
        private = (*_PRIVATE, signature, renewed["signature"])
        _absent(private, (live, status, replay, conflict.text))

        ordinary = dict(input_text="普通问题", client_token=uuid4().hex)
        next_run, next_turn, _ = await _post(client, path, owner, ordinary)
        assert len(model.requests) == 2
        _absent((*private, PROJECT_REQUEST, REQUEST, answer), model.requests[1].messages)
        expected = {run: (turn, PROJECT_REQUEST), next_run: (next_turn, ordinary["input_text"])}
        await _check_storage(db_factory, thread, expected, private)
        async with db_factory() as session:
            ledger = (
                (
                    await session.execute(
                        select(CoachRequest.__table__).where(CoachRequest.thread_id == thread)
                    )
                )
                .mappings()
                .all()
            )
            assert len(ledger) == 2
            _absent(private, ledger)

        target = f"{path}/runs/{run}"
        stranger = owner | {"X-Coach-Subject": str(uuid4())}
        assert (await client.get(target, headers=stranger)).status_code == 404
        assert (await client.delete(path, headers=owner)).status_code == 204
        assert (await client.get(target, headers=owner)).status_code == 404
        fresh = _body(owner, path, raw, token)
        revoked = await client.post(path + "/turns/stream", headers=owner, json=fresh)
        assert revoked.status_code == 404 and len(model.requests) == 2
        _absent((*private, answer), revoked.text)


async def test_readings_reject_before_ledger(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _enable(client, monkeypatch)
    async with client:
        path, thread = await _open(client, owner)
        other, second = await _open(client, owner)
        body = _body(owner, path, _PERSONAL)
        tampered = _body(owner, path, _PERSONAL)
        tampered["learning_context"]["facts"]["project"]["material"] = _MIXED
        withdrawn = _body(owner, path, _MIXED + "我撤回授权。")
        stranger = owner | {"X-Coach-Subject": str(uuid4())}
        for url, actor, payload, code in (
            (other, owner, body, 403),
            (path, owner, tampered, 403),
            (path, owner, withdrawn, 422),
            (path, stranger, _body(stranger, path, _MIXED), 404),
        ):
            result = await client.post(url + "/turns/stream", headers=actor, json=payload)
            assert result.status_code == code
            assert "x-agenthub-run-id" not in result.headers
            _absent(_PRIVATE, result.text)
        assert not model.requests
        async with db_factory() as session:
            rows = await session.scalars(
                select(CoachRequest).where(CoachRequest.thread_id.in_([thread, second]))
            )
            assert rows.all() == []
        for url in (path, other):
            assert (await client.delete(url, headers=owner)).status_code == 204


@pytest.mark.parametrize("draft", ["A", "B"])
async def test_readings_refuse_truncated_vote(db_factory, monkeypatch, draft):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _enable(client, monkeypatch)
    model.answer = draft
    original = model.stream_resolved

    async def truncated(*args, **kwargs):
        async for event in original(*args, **kwargs):
            if event.event_type == ModelStreamEventType.COMPLETED:
                event = replace(event, response=replace(event.response, finish_reason="length"))
            yield event

    monkeypatch.setattr(model, "stream_resolved", truncated)
    async with client:
        path, thread = await _open(client, owner)
        body = _body(owner, path, _MIXED)
        failed = await client.post(path + "/turns/stream", headers=owner, json=body)
        assert failed.status_code == 200 and "event: run.failed" in failed.text
        assert "message.delta" not in failed.text and "event: run.completed" not in failed.text
        assert len(model.requests) == 1 and REQUEST in model.requests[0].messages[-1].content
        run = UUID(failed.headers["x-agenthub-run-id"])
        turn = UUID(failed.headers["x-agenthub-turn-id"])
        status = await client.get(f"{path}/runs/{run}", headers=owner)
        assert status.status_code == 200 and status.json()["status"] == "FAILED"
        assert status.json()["tool_call_count"] == 0
        markers = (*_PRIVATE, _APPROVE, _VETO, body["learning_context"]["signature"])
        _absent(markers, (failed.text, status.text))
        await _check_storage(db_factory, thread, {run: (turn, PROJECT_REQUEST)}, markers)
        assert (await client.delete(path, headers=owner)).status_code == 204
