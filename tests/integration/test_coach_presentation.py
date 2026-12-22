"""Coach presentation through the published classroom, ASGI and PostgreSQL.

Only the provider stream is scripted. Exercise the real request fingerprint,
turn material, runtime parser, event log, step metadata and owner projection.
"""

from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import RunStep
from packages.model_gateway.contracts import ModelStreamEventType
from tests.integration.test_coach_chat import _events
from tests.integration.test_coach_code import _check_storage, _open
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

_QUESTION = "请用图解演示一下 LRU 缓存如何淘汰旧键"
_VIEW = {"v": 1, "kind": "lru_cache", "example_id": "lru_cache-v1", "problem_id": 146}
_ANSWER = "容量为 2，读键 1 后它排到最前。\n再写键 3 会淘汰键 2。"


def _script(monkeypatch, model, *answers):
    """Give the runtime both split deltas and the unmodified whole completion."""
    original = model.stream_resolved
    scripts = iter(answers)

    async def stream(*args, **kwargs):
        chunks = next(scripts)
        async for event in original(*args, **kwargs):
            if event.event_type is ModelStreamEventType.MESSAGE_DELTA:
                for chunk in chunks:
                    yield replace(event, message_delta=chunk)
            elif event.event_type is ModelStreamEventType.COMPLETED:
                yield replace(event, response=replace(event.response, content="".join(chunks)))
            else:
                yield event

    monkeypatch.setattr(model, "stream_resolved", stream)


async def _post(client, path, headers, body):
    response = await client.post(path + "/turns/stream", headers=headers, json=body)
    assert response.status_code == 200, response.text
    run = UUID(response.headers["x-agenthub-run-id"])
    turn = UUID(response.headers["x-agenthub-turn-id"])
    return run, turn, _events(response, run)


def _check_text(events, expected, *, live):
    # Only structural events and the final output are durable. A replay need
    # not reproduce the original token boundaries, or even contain deltas.
    deltas = [e["payload"]["delta"] for e in events if e["type"] == "message.delta"]
    if live or deltas:
        assert "".join(deltas) == expected
    assert events[-1]["payload"]["output"] == expected
    if "[[view:" not in expected:
        assert "[[view:" not in str(events)
    assert "presentation_v1" not in str(events)
    assert "teaching_view" not in str(events)
    return deltas


async def _check_step(factory, run, expected):
    async with factory() as session:
        steps = (await session.scalars(select(RunStep).where(RunStep.agent_run_id == run))).all()
        (model,) = [step for step in steps if step.kind == "MODEL"]
        assert model.status == "SUCCEEDED"
        assert model.safe_metadata["usage_source"] == "generation"
        for step in steps:
            if step is model and expected is not None:
                assert step.safe_metadata["presentation_v1"] == expected
            else:
                assert "presentation_v1" not in step.safe_metadata


async def _denied(client, path, target, headers, body):
    for response in (
        await client.get(target, headers=headers),
        await client.get(target + "/stream?after_sequence=0", headers=headers),
        await client.post(path + "/turns/stream", headers=headers, json=body),
    ):
        assert response.status_code == 404, response.text
        assert "teaching_view" not in response.text and "lru_cache" not in response.text
        assert _QUESTION not in response.text
        assert all(line not in response.text for line in _ANSWER.splitlines())


async def test_split_lru_header_is_private_and_replay_is_owner_bound(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    # Split both delimiters, the kind, and the newline from the closing brackets.
    chunks = ("[", "[vi", "ew:lru_", "cache]", "]", "\n", *_ANSWER.splitlines(keepends=True))
    _script(monkeypatch, model, chunks)
    body = {"input_text": _QUESTION, "client_token": uuid4().hex, "presentation": "teaching-v1"}
    async with client:
        path, thread = await _open(client, owner)
        run, turn, live = await _post(client, path, owner, body)
        deltas = _check_text(live, _ANSWER, live=True)
        assert len(deltas) >= 2 and all(deltas)
        types = [event["type"] for event in live]
        assert types.index("message.delta") < types.index("usage")
        task = model.requests[0].messages[-1].content
        assert _QUESTION in task and "lru_cache" in task
        target = f"{path}/runs/{run}"
        status = await client.get(target, headers=owner)
        assert status.status_code == 200, status.text
        result = status.json()
        assert result["id"] == str(run) and result["thread_id"] == str(thread)
        assert result["status"] == "SUCCEEDED" and result["final_output"] == _ANSWER
        assert result["tool_call_count"] == 0 and result["model_step_count"] == 1
        assert result["teaching_view"] == _VIEW
        assert "presentation_v1" not in result and "[[view:" not in status.text

        replay_run, replay_turn, replay = await _post(client, path, owner, body)
        assert (replay_run, replay_turn) == (run, turn)
        _check_text(replay, _ANSWER, live=False)
        cursor = live[0]["sequence"]
        resumed = await client.get(f"{target}/stream?after_sequence={cursor}", headers=owner)
        tail = _events(resumed, run)
        assert tail[0]["sequence"] > cursor
        _check_text(tail, _ANSWER, live=False)
        assert tail[-1]["event_id"] == replay[-1]["event_id"] == live[-1]["event_id"]
        assert (await client.get(target, headers=owner)).json() == result

        plain = {"input_text": _QUESTION, "client_token": body["client_token"]}
        conflict = await client.post(path + "/turns/stream", headers=owner, json=plain)
        assert conflict.status_code == 409, conflict.text
        await _check_step(db_factory, run, "lru_cache")
        await _check_storage(db_factory, thread, {run: (turn, _QUESTION)}, ("[[view:",))
        other = {**owner, "X-Coach-Subject": str(uuid4())}
        await _denied(client, path, target, other, body)
        assert (await client.delete(path, headers=owner)).status_code == 204
        await _denied(client, path, target, owner, body)
        assert len(model.requests) == 1


async def test_none_and_plain_turn_never_promote_body_markers(db_factory, monkeypatch):
    client, headers, model = await classroom(db_factory, monkeypatch)
    literal = "以下只是正文。\n```text\n[[view:lru_cache]]\n```\n[[view:lru_cache]]"
    plain = "[[view:lru_cache]]\n" + _ANSWER
    _script(monkeypatch, model, ("[[view:n", "one]]\n" + literal[:2], literal[2:]), (plain,))
    async with client:
        path, _ = await _open(client, headers)
        for fields, expected in (({"presentation": "teaching-v1"}, literal), ({}, plain)):
            body = {"input_text": _QUESTION, "client_token": uuid4().hex, **fields}
            run, _, events = await _post(client, path, headers, body)
            _check_text(events, expected, live=True)
            status = await client.get(f"{path}/runs/{run}", headers=headers)
            assert status.status_code == 200, status.text
            result = status.json()
            assert result["status"] == "SUCCEEDED" and result["final_output"] == expected
            assert "teaching_view" not in result
            await _check_step(db_factory, run, None)
        assert len(model.requests) == 2
        assert model.requests[1].messages[-1].content == _QUESTION
        assert [m.content for m in model.requests[1].messages if m.role == "assistant"] == [literal]


async def test_catalog_kind_outside_this_questions_choices_cannot_select_a_view(
    db_factory, monkeypatch
):
    client, headers, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, ("[[view:gra", "ph]]\n", _ANSWER))
    body = {
        "input_text": "#146 " + _QUESTION,
        "client_token": uuid4().hex,
        "presentation": "teaching-v1",
    }
    async with client:
        path, _ = await _open(client, headers)
        run, _, events = await _post(client, path, headers, body)
        task = model.requests[0].messages[-1].content
        assert "[[view:lru_cache]]" in task and "[[view:graph]]" not in task
        _check_text(events, _ANSWER, live=True)
        response = await client.get(f"{path}/runs/{run}", headers=headers)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["final_output"] == _ANSWER and "teaching_view" not in result
        await _check_step(db_factory, run, None)
