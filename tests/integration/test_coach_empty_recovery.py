"""Coach completion, recovery and replay with a scripted provider and real storage."""

import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, AgentRunEvent, RunStep
from packages.model_gateway.contracts import ModelStreamEventType
from packages.threads.models import ThreadTurn
from tests.integration.test_coach_code import _open
from tests.integration.test_coach_interactive import _body
from tests.integration.test_coach_presentation import _script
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

_OBJECT = (
    '{"v":1,"blocks":[{"type":"sequence","title":"PRIVATE_HEADER","items":["甲","乙"],"active":0}]}'
)
_BODY = "先访问键一，再淘汰最久未使用的键。"
_EMPTY = "AGENT_MODEL_EMPTY_RESPONSE"


def _frames(response, run, cursor=0):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [json.loads(line[5:]) for line in response.iter_lines() if line.startswith("data:")]
    assert frames and all(e["run_id"] == str(run) for e in frames)
    sequences = [e["sequence"] for e in frames]
    assert sequences == sorted(set(sequences)) and sequences[0] > cursor
    assert not any(
        e["type"] in {"run.failed", "run.completed", "run.cancelled"} for e in frames[:-1]
    )
    return frames


async def _recover(client, owner, path, body, thread):
    submit = path + "/turns/stream"
    live = await client.post(submit, headers=owner, json=body)
    assert live.status_code == 200
    run = UUID(live.headers["x-agenthub-run-id"])
    turn = UUID(live.headers["x-agenthub-turn-id"])
    events = _frames(live, run)
    target = f"{path}/runs/{run}"
    resolve = path + "/turns/resolve"
    key = {"client_token": body["client_token"]}
    other = {**owner, "X-Coach-Subject": str(uuid4())}
    for denied in (
        await client.get(target, headers=other),
        await client.get(target + "/stream?after_sequence=0", headers=other),
        await client.post(resolve, headers=other, json=key),
        await client.post(submit, headers=other, json=body),
    ):
        assert denied.status_code == 404
        assert _BODY not in denied.text and "PRIVATE_HEADER" not in denied.text

    resolved = await client.post(resolve, headers=owner, json=key)
    assert resolved.status_code == 200
    assert resolved.json() == {"run_id": str(run), "turn_id": str(turn), "thread_id": str(thread)}
    status = await client.get(target, headers=owner)
    assert status.status_code == 200 and status.headers["cache-control"] == "no-store"
    assert status.json()["id"] == str(run) and status.json()["thread_id"] == str(thread)
    cursor = events[0]["sequence"]
    resumed = await client.get(f"{target}/stream?after_sequence={cursor}", headers=owner)
    replay = await client.post(submit, headers=owner, json=body)
    assert replay.headers["x-agenthub-run-id"] == str(run)
    assert replay.headers["x-agenthub-turn-id"] == str(turn)
    streams = (events, _frames(resumed, run, cursor), _frames(replay, run))
    assert all(stream[-1] == events[-1] for stream in streams)
    assert (await client.get(target, headers=owner)).json() == status.json()
    return run, turn, status.json(), streams


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        pytest.param(("",), None, id="empty"),
        pytest.param((" \t", "\n"), None, id="blank"),
        pytest.param(("\u200b", "\ufeff"), None, id="invisible"),
        pytest.param(("[[u", "i:" + _OBJECT, "]]\n"), None, id="only-header"),
        pytest.param(("[[ui:" + _OBJECT[:-1], "]\n", _BODY), None, id="unfinished-json"),
        pytest.param(("[[ui:" + _OBJECT, "]\r", "\n", _BODY), _BODY, id="verified-prose"),
    ],
)
async def test_visible_body_and_single_dispatch(db_factory, monkeypatch, chunks, expected):
    client, owner, model = await classroom(db_factory, monkeypatch)
    _script(monkeypatch, model, chunks, ("unexpected second generation",))
    async with client:
        path, thread = await _open(client, owner)
        run, turn, status, streams = await _recover(client, owner, path, _body(), thread)
    assert len(model.requests) == 1
    assert "PRIVATE_HEADER" not in repr((streams, status))
    assert "[[ui:" not in repr((streams, status))
    assert not status.get("interactive_view")
    assert status["final_output"] == expected
    for stream in streams:
        terminal = stream[-1]
        deltas = "".join(e["payload"]["delta"] for e in stream if e["type"] == "message.delta")
        if expected is None:
            assert not deltas.strip()
            assert terminal["type"] == "run.failed"
            assert terminal["payload"]["failure_code"] == status["failure_code"] == _EMPTY
            assert "output" not in terminal["payload"]
        else:
            if stream is streams[0] or deltas:
                assert deltas == expected
            assert terminal["type"] == "run.completed"
            assert terminal["payload"]["output"] == expected
    async with db_factory() as session:
        (saved,) = (
            await session.scalars(select(AgentRun).where(AgentRun.thread_id == thread))
        ).all()
        assert saved.id == run and saved.thread_turn_id == turn
        assert saved.status == status["status"] == ("SUCCEEDED" if expected else "FAILED")
        assert saved.final_output == expected
        assert (await session.get(ThreadTurn, turn)).agent_run_id == run
        step = (
            await session.execute(
                select(RunStep.status, RunStep.coach_view).where(
                    RunStep.agent_run_id == run, RunStep.kind == "MODEL"
                )
            )
        ).one()
        assert step.coach_view is None and step.status == saved.status
        (terminal,) = (
            await session.scalars(
                select(AgentRunEvent).where(
                    AgentRunEvent.agent_run_id == run,
                    AgentRunEvent.event_type.in_(("run.completed", "run.failed", "run.cancelled")),
                )
            )
        ).all()
        assert terminal.event_id == streams[0][-1]["event_id"]


@pytest.mark.parametrize("trailer", ["dropped", "empty"])
async def test_provisional_delta_is_not_a_recovery_source(db_factory, monkeypatch, trailer):
    client, owner, model = await classroom(db_factory, monkeypatch)
    model.answer = _BODY
    original = model.stream_resolved

    async def interrupted(*args, **kwargs):
        async for event in original(*args, **kwargs):
            if event.event_type is ModelStreamEventType.COMPLETED:
                if trailer == "dropped":
                    return
                event = replace(event, response=replace(event.response, content=""))
            yield event

    monkeypatch.setattr(model, "stream_resolved", interrupted)
    async with client:
        path, thread = await _open(client, owner)
        _, _, status, streams = await _recover(client, owner, path, _body(), thread)
    assert len(model.requests) == 1
    assert any(e["type"] == "message.delta" and e["payload"]["delta"] == _BODY for e in streams[0])
    assert status["status"] == "FAILED" and status["final_output"] is None
    assert status["failure_code"]
    for stream in streams:
        assert stream[-1]["type"] == "run.failed"
        assert stream[-1]["payload"]["failure_code"] == status["failure_code"]
        assert "output" not in stream[-1]["payload"]
    assert _BODY not in repr(streams[1:])


@pytest.mark.parametrize(
    ("stored", "frame"),
    [(" \n", " \n"), ("\u200b\ufeff", "\u200b\ufeff"), (None, _BODY)],
    ids=["blank", "invisible", "stale-frame"],
)
async def test_historical_blank_success_cannot_be_replayed_as_success(
    db_factory, monkeypatch, stored, frame
):
    client, owner, model = await classroom(db_factory, monkeypatch)
    body = _body()
    async with client:
        path, thread = await _open(client, owner)
        submit = path + "/turns/stream"
        first = await client.post(submit, headers=owner, json=body)
        run = UUID(first.headers["x-agenthub-run-id"])
        assert _frames(first, run)[-1]["type"] == "run.completed"
        # An old producer committed no visible answer. A stale frame cannot replace it.
        async with db_factory.begin() as session:
            saved = await session.get(AgentRun, run)
            terminal = (
                await session.scalars(
                    select(AgentRunEvent).where(
                        AgentRunEvent.agent_run_id == run,
                        AgentRunEvent.event_type == "run.completed",
                    )
                )
            ).one()
            saved.final_output = stored
            terminal.payload = {**terminal.payload, "output": frame}
            event_id, sequence = terminal.event_id, terminal.sequence
        target = f"{path}/runs/{run}"
        status = await client.get(target, headers=owner)
        resumed = await client.get(target + "/stream?after_sequence=0", headers=owner)
        replay = await client.post(submit, headers=owner, json=body)
        cancel = await client.post(target + "/cancel", headers=owner)
        resolved = await client.post(
            path + "/turns/resolve", headers=owner, json={"client_token": body["client_token"]}
        )
    assert len(model.requests) == 1
    assert resolved.status_code == 200
    assert resolved.json() == {
        "thread_id": str(thread),
        "turn_id": first.headers["x-agenthub-turn-id"],
        "run_id": str(run),
    }
    assert status.status_code == 200
    assert replay.headers["x-agenthub-run-id"] == str(run)
    assert replay.headers["x-agenthub-turn-id"] == first.headers["x-agenthub-turn-id"]
    assert cancel.status_code == 200 and cancel.json() == status.json()
    result = status.json()
    assert result["status"] == "FAILED" and result["failure_code"] == _EMPTY
    assert result["final_output"] is None and "interactive_view" not in result
    for response in (resumed, replay):
        last = _frames(response, run)[-1]
        assert last["type"] == "run.failed"
        assert (last["event_id"], last["sequence"]) == (event_id, sequence)
        assert last["payload"] == {
            "status": "FAILED",
            "failure_code": _EMPTY,
            "model_step_count": result["model_step_count"],
            "tool_call_count": result["tool_call_count"],
        }
        assert _BODY not in response.text
    async with db_factory() as session:
        saved = await session.get(AgentRun, run)
        assert saved.status == "SUCCEEDED" and saved.final_output == stored
        original = await session.scalar(
            select(AgentRunEvent).where(
                AgentRunEvent.agent_run_id == run, AgentRunEvent.event_id == event_id
            )
        )
        assert original.event_type == "run.completed" and original.payload["output"] == frame


@pytest.mark.parametrize("broken", [None, "\u200b", "错误的替代正文"])
async def test_bad_frame_alone_does_not_confirm_failure(db_factory, monkeypatch, broken):
    client, owner, model = await classroom(db_factory, monkeypatch)
    model.answer = _BODY
    body = _body()
    async with client:
        path, _ = await _open(client, owner)
        submit = path + "/turns/stream"
        first = await client.post(submit, headers=owner, json=body)
        run = UUID(first.headers["x-agenthub-run-id"])
        assert _frames(first, run)[-1]["payload"]["output"] == _BODY
        async with db_factory.begin() as session:
            terminal = (
                await session.scalars(
                    select(AgentRunEvent).where(
                        AgentRunEvent.agent_run_id == run,
                        AgentRunEvent.event_type == "run.completed",
                    )
                )
            ).one()
            terminal.payload = {**terminal.payload, "output": broken}
        target = f"{path}/runs/{run}"
        for response in (
            await client.get(target + "/stream?after_sequence=0", headers=owner),
            await client.post(submit, headers=owner, json=body),
        ):
            frames = _frames(response, run)
            assert not any(
                e["type"] in {"run.failed", "run.completed", "run.cancelled"} for e in frames
            )
        status = await client.get(target, headers=owner)
        assert status.status_code == 200
        assert status.json()["status"] == "SUCCEEDED" and status.json()["final_output"] == _BODY
    assert len(model.requests) == 1
