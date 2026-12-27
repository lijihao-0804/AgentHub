"""Synthetic project turns, real signature verification and in-memory reservations."""

import asyncio
import hmac
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api import coach_grant, coach_turns
from apps.api.coach_input import CoachTurn
from apps.api.coach_revocation import guarded_stream, revoke_subscribers
from apps.api.routes import coach
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.turn_material import (
    TurnMaterial,
    current_turn_material,
    prepare_material,
)
from packages.core.canonical.json_hash import canonical_json
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    PROJECT_REQUEST,
    parse_material,
    select_evidence,
    selection_data,
    selection_task,
)
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_coach_turns import case
from tests.unit.test_coach_v1_replay import _event, store

__all__ = ["case", "store"]
pytestmark = pytest.mark.asyncio


async def test_project_retry_binds_even_unselected_sources_and_scope(store, monkeypatch):
    key, token, conversation = uuid4().hex, uuid4().hex, uuid4()
    access = SimpleNamespace(context=store.context, subject_id=uuid4(), agent_id=uuid4())
    monkeypatch.setattr(
        coach_grant, "os", SimpleNamespace(environ={"AGENTHUB_COACH_LEARNING_KEY": key})
    )
    monkeypatch.setattr(coach_grant, "time", SimpleNamespace(time=lambda: 100))
    monkeypatch.setattr(coach, "get_db_session_factory", lambda _: store.factory)
    bound = AsyncMock(return_value=store.keys["thread_id"])
    monkeypatch.setattr(coach.CoachBindings, "require", bound)
    submit = AsyncMock()
    monkeypatch.setattr(coach, "submit_coach_turn", submit)

    async def send(*, issued=90, other="BirchMarker", scope="a", subject=None):
        project = {
            "material": f"【S1】团队：CedarMarker 消息重投去重。\n【S2】本人：{other} 日志采集。",
            "scope_digest": scope * 64,
        }
        grant = {
            "subject_id": str(subject or access.subject_id),
            "conversation_id": str(conversation),
            "client_token": token,
            "issued_at": issued,
            "expires_at": issued + 60,
            "facts": {"project": project},
        }
        data = b"coach-learning-v1\n" + canonical_json(grant).encode()
        grant["signature"] = hmac.digest(key.encode(), data, "sha256").hex()
        payload = CoachTurn(input_text=PROJECT_REQUEST, client_token=token, learning_context=grant)
        await coach.stream_turn(conversation, payload, None, access)
        args = submit.await_args.kwargs
        run = uuid4()
        material = TurnMaterial(
            run,
            args["material_text"],
            model_task=args["model_task"],
            project_source=args["project_source"],
        )
        original = ModelMessage("user", args["input_text"])
        prompt = prepare_material([original], material, run_id=run)[0].content
        assert "CedarMarker" in prompt
        for hidden in (other, project["scope_digest"], grant["signature"], token):
            assert hidden not in prompt

    await send()
    await send(issued=98)
    for change, status in (
        (dict(issued=40), 403),
        (dict(subject=uuid4()), 403),
        (dict(scope="b"), 409),
        (dict(other="WillowMarker"), 409),
    ):
        with pytest.raises(AgentHubError) as rejected:
            await send(**change)
        assert rejected.value.status_code == status
    assert submit.await_count == 2


async def test_cancel_before_first_read_only_replays_terminal_event(case):
    case.turn.user_input = PROJECT_REQUEST
    case.run.status = "RUNNING"
    case.run.final_output = None
    source = select_evidence(parse_material("【S1】本人：负责 CedarMarker 日志采集。"))
    response = await coach_turns.submit_coach_turn(
        *case.args[:3],
        PROJECT_REQUEST,
        case.turn.client_token,
        material_text=selection_data(source),
        model_task=selection_task(source),
        project_source=source,
    )

    async def replay(*args, **kwargs):
        assert current_turn_material() is None
        stale = _event(case.run, 1, "CedarMarker")
        yield stale
        yield AgentEvent(
            sequence=2,
            type="run.cancelled",
            request_id=stale.request_id,
            run_id=stale.run_id,
            agent_version_id=stale.agent_version_id,
            timestamp=stale.timestamp,
            payload={"status": "CANCELLED"},
        )

    case.runtime.attach_stream.side_effect = replay
    case.run.status = "CANCELLED"
    sent = AsyncMock()
    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), sent)
    body = b"".join(call.args[0].get("body", b"") for call in sent.await_args_list)
    assert b"run.cancelled" in body and b"CedarMarker" not in body
    case.runtime.open_stream.assert_not_called()
    case.runtime.attach_stream.assert_called_once()


async def test_revoke_drops_late_project_answer_even_if_upstream_swallows_cancel():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    thread = uuid4()
    waiting = asyncio.Event()
    cancelled = asyncio.Event()

    async def upstream():
        yield "started"
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            yield "late project answer"

    async with asyncio.timeout(3):
        stream = guarded_stream(request, thread, upstream(), AsyncMock())
        assert await anext(stream) == "started"
        pending = asyncio.create_task(anext(stream, None))
        await waiting.wait()
        revoke_subscribers(request, thread)
        assert await pending is None
        assert cancelled.is_set()
        assert not request.app.state.coach_subscriptions
