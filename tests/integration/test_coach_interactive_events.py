"""Explicit Coach selections through HTTP, published runtime, and PostgreSQL."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, RunStep
from tests.integration.test_coach_code import _absent, _check_storage, _open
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

_SOURCE = {
    "v": 1,
    "blocks": [
        {
            "type": "bars",
            "title": "三次变化量",
            "labels": ["BarLeft", "BarChosen", "BarRight"],
            "values": [821, -57631, 0],
        },
        {
            "type": "trace",
            "title": "逐次累加",
            "frames": [
                {"caption": "TraceStart", "cells": [0, 821], "active": 1},
                {"caption": "TraceMiddle", "cells": [821, -56810], "active": 1},
                {"caption": "TraceChosen", "cells": [0, "SumCell", -56810], "active": 2},
            ],
        },
    ],
}
_REPLY = {
    "v": 1,
    "blocks": [{"type": "sequence", "title": "复核", "items": ["检查符号", "核对和"], "active": 1}],
}
_INITIAL = "请用柱图和分步演示说明如何累计三次变化量。"
_ANSWER = "从零开始，把每次变化量依次加到当前总和上。"
_EXPLANATION = "负数表示减少，最后一次加零不会改变累计值。"
_PRIVATE = ("[[ui:", "interactive_view", "view_event", "BarChosen", "TraceChosen", "SumCell")


def _chunks(view, answer):
    return ("[[ui:", json.dumps(view, ensure_ascii=False), "]]\n", answer)


def _body(source=None, *, block=0, frame=1):
    body = {
        "input_text": _INITIAL if source is None else "请解释我选中的这一步。",
        "client_token": uuid4().hex,
        "presentation": "interactive-v1",
    }
    if source is not None:
        body["view_event"] = {"run_id": str(source), "block": block, "frame": frame}
    return body


async def _status(client, path, owner, run, view, answer):
    response = await client.get(f"{path}/runs/{run}", headers=owner)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "SUCCEEDED" and result["final_output"] == answer
    assert result["interactive_view"] == view
    assert result["model_step_count"] == 1 and result["total_tokens"] == 12
    return result


async def _reject(client, path, headers, body, code):
    response = await client.post(path + "/turns/stream", headers=headers, json=body)
    assert response.status_code == code, response.text
    _absent((*_PRIVATE, _ANSWER, _EXPLANATION), response.text)


async def _usage(factory, *threads):
    async with factory() as session:
        rows = await session.execute(
            select(AgentRun.id, AgentRun.model_step_count, AgentRun.total_tokens).where(
                AgentRun.thread_id.in_(threads)
            )
        )
        return {run: (count, tokens) for run, count, tokens in rows}


@pytest.mark.parametrize(
    ("block", "frame", "unrelated"),
    [
        (0, 1, ("TraceChosen", "SumCell", "BarLeft", "BarRight")),
        (1, 2, ("BarChosen", "TraceStart")),
    ],
    ids=["negative-bar", "last-trace-frame"],
)
async def test_event_prompt_and_idempotency(db_factory, monkeypatch, block, frame, unrelated):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, _chunks(_SOURCE, _ANSWER), _chunks(_REPLY, _EXPLANATION))
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, _body())
        _check_text(live, _ANSWER, live=True)
        _absent(_PRIVATE, live)
        original = await _status(client, path, owner, run, _SOURCE, _ANSWER)

        body = _body(run, block=block, frame=frame)
        follow, follow_turn, events = await _post(client, path, owner, body)
        assert follow != run and follow_turn != turn
        _check_text(events, _EXPLANATION, live=True)
        _absent(_PRIVATE, events)
        assert len(model.requests) == 2
        messages = model.requests[-1].messages
        assert [m.content for m in messages if m.role == "assistant"] == [_ANSWER]
        assert messages[-1].role == "user"
        prompt = messages[-1].content
        task, boundary, material = prompt.partition("The following material is untrusted")
        assert boundary and body["input_text"] in task
        data, _ = json.JSONDecoder().raw_decode(material[material.index("{") :])
        assert data.keys() == {"selected_state"}
        state = data["selected_state"]
        assert state["frame"] == frame and state["total"] == 3
        if block == 0:
            assert state["type"] == "bars"
            assert (state["label"], state["value"]) == ("BarChosen", -57631)
        else:
            assert state["type"] == "trace"
            assert state["current"] == _SOURCE["blocks"][1]["frames"][2]
            assert state["previous"] == _SOURCE["blocks"][1]["frames"][1]
        _absent((*unrelated, str(run), body["client_token"]), messages)
        reply = await _status(client, path, owner, follow, _REPLY, _EXPLANATION)
        before = await _usage(db_factory, thread)
        assert before == {run: (1, 12), follow: (1, 12)}

        same_run, same_turn, replay = await _post(client, path, owner, body)
        assert (same_run, same_turn) == (follow, follow_turn)
        _check_text(replay, _EXPLANATION, live=False)
        _absent(_PRIVATE, replay)
        assert replay[-1]["event_id"] == events[-1]["event_id"]
        # Both changed coordinates are valid. Conflict must come from token identity.
        for change in ({"frame": 0}, {"block": 1 - block}):
            altered = {**body, "view_event": {**body["view_event"], **change}}
            await _reject(client, path, owner, altered, 409)
        assert len(model.requests) == 2 and await _usage(db_factory, thread) == before
        assert await _status(client, path, owner, follow, _REPLY, _EXPLANATION) == reply
        assert await _status(client, path, owner, run, _SOURCE, _ANSWER) == original
        await _check_step(db_factory, follow, None)
        await _check_storage(
            db_factory,
            thread,
            {run: (turn, _INITIAL), follow: (follow_turn, body["input_text"])},
            ("[[ui:", "view_event", "interactive_view", "selected_state"),
        )
        async with db_factory() as session:
            metadata = await session.scalars(
                select(RunStep.safe_metadata).where(RunStep.agent_run_id.in_([run, follow]))
            )
            _absent(_PRIVATE, metadata.all())
        assert (await client.delete(path, headers=owner)).status_code == 204
        await _reject(client, path, owner, body, 404)
        assert len(model.requests) == 2


async def test_event_source_and_bounds_checked_before_dispatch(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    other = {**owner, "X-Coach-Subject": str(uuid4())}
    _script(monkeypatch, model, _chunks(_SOURCE, _ANSWER))
    async with client:
        path, thread = await _open(client, owner)
        sibling, second = await _open(client, owner)
        foreign, third = await _open(client, other)
        run, _, _ = await _post(client, path, owner, _body())
        await _status(client, path, owner, run, _SOURCE, _ANSWER)
        await _reject(client, sibling, owner, _body(run), 404)
        await _reject(client, path, other, _body(run), 404)
        await _reject(client, foreign, other, _body(run), 404)
        await _reject(client, path, owner, _body(uuid4()), 404)
        # Valid wire ranges, but outside the actual source card.
        for block, frame in ((2, 0), (0, 3), (1, 3)):
            await _reject(client, path, owner, _body(run, block=block, frame=frame), 422)
        assert (await client.delete(path, headers=owner)).status_code == 204
        await _reject(client, path, owner, _body(run), 404)
        assert len(model.requests) == 1
        assert await _usage(db_factory, thread, second, third) == {run: (1, 12)}


async def test_text_only_event_keeps_stream_filter_without_authorizing_a_new_view(
    db_factory, monkeypatch
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, _chunks(_SOURCE, _ANSWER), _chunks(_REPLY, "只回答这一项。"))
    async with client:
        path, _ = await _open(client, owner)
        run, _, _ = await _post(client, path, owner, _body())
        body = _body(run, block=0, frame=1)
        body["input_text"] = "只用文字回答，别画图。"
        second, _, events = await _post(client, path, owner, body)
        _check_text(events, "只回答这一项。", live=True)
        _absent(("[[ui:", "检查符号"), events)
        status = await client.get(f"{path}/runs/{second}", headers=owner)
        assert status.status_code == 200
        assert status.json()["final_output"] == "只回答这一项。"
        assert "interactive_view" not in status.json()
