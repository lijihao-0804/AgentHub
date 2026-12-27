from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from fastapi import Request

from apps.api import coach_turns as sut
from apps.api.coach_auth import CoachAccess
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.thread_adapter import ThreadProtection

pytestmark = pytest.mark.asyncio


@pytest.fixture
def case(monkeypatch):
    actor, conversation, version = uuid4(), uuid4(), uuid4()
    context = NS(user_id=str(actor), execution_origin="API")
    access = CoachAccess(context=context, agent_id=uuid4(), subject_id=uuid4())
    thread = NS(id=uuid4(), agent_id=access.agent_id, created_by=actor)
    turn = NS(
        id=uuid4(),
        thread_id=thread.id,
        client_token=uuid4().hex,
        agent_run_id=uuid4(),
        agent_version_id=version,
        user_input="question",
    )
    run = NS(
        id=turn.agent_run_id, thread_id=thread.id, thread_turn_id=turn.id, agent_version_id=version
    )
    prepared = NS(run=run, run_id=run.id, turn=turn)
    settings = NS(run_execution_in_worker=False, sse_heartbeat_seconds=5)
    request = Request(
        {
            "type": "http",
            "app": NS(state=NS(settings=settings)),
            "path_params": {"conversation_id": str(conversation)},
        }
    )
    runtime = Mock(close_unstarted_stream=AsyncMock())
    bindings = NS(require=AsyncMock(return_value=thread.id))
    service = NS(
        resolve_agent_version=AsyncMock(return_value=(thread, version)),
        open_submission=AsyncMock(return_value=(turn, None)),
        ensure_stream_run=AsyncMock(return_value=prepared),
    )
    monkeypatch.setattr(sut, "get_coach_runtime", Mock(return_value=runtime))
    monkeypatch.setattr(sut, "CoachBindings", Mock(return_value=bindings))
    monkeypatch.setattr(sut, "ThreadService", Mock(return_value=service))
    monkeypatch.setattr(sut, "require_coach_version", AsyncMock())
    monkeypatch.setattr(sut, "require_coach_run", AsyncMock(return_value=run))
    args = (request, access, thread.id, " question ", turn.client_token)
    return NS(
        args=args,
        context=context,
        access=access,
        thread=thread,
        turn=turn,
        run=run,
        prepared=prepared,
        runtime=runtime,
        bindings=bindings,
        service=service,
        version=version,
        conversation=conversation,
    )


async def test_execute_and_unstarted_disconnect(case):
    c = case
    response = await sut.submit_coach_turn(*c.args)
    assert response.headers["X-AgentHub-Run-Id"] == str(c.run.id)
    assert response.headers["X-AgentHub-Turn-Id"] == str(c.turn.id)
    assert response.headers["X-AgentHub-Thread-Id"] == str(c.thread.id)
    assert response.headers["X-AgentHub-Agent-Version-Id"] == str(c.version)
    assert response.media_type == "text/event-stream"
    assert isinstance(sut.ThreadService.call_args.kwargs["thread_protection"], ThreadProtection)
    c.service.open_submission.assert_awaited_once_with(
        c.context,
        c.thread.id,
        user_input=c.args[3],
        client_token=c.args[4],
        agent_version_id=c.version,
    )
    sut.require_coach_run.assert_awaited_once_with(
        c.runtime.session_factory,
        c.context,
        thread_id=c.thread.id,
        agent_id=c.access.agent_id,
        run_id=c.run.id,
    )
    c.bindings.require.assert_awaited_with(
        c.context,
        conversation_id=c.conversation,
        subject_id=c.access.subject_id,
        agent_id=c.access.agent_id,
    )
    c.runtime.stream.assert_called_once_with(
        c.context,
        agent_version_id=c.version,
        input_text="question",
        prepared_run=c.run,
        graceful_disconnect=True,
    )
    c.runtime.attach_stream.assert_not_called()
    with pytest.raises(RuntimeError, match="disconnect"):
        await response(
            {"type": "http", "asgi": {"spec_version": "2.4"}},
            AsyncMock(),
            AsyncMock(side_effect=RuntimeError("disconnect")),
        )
    c.runtime.close_unstarted_stream.assert_awaited_once_with(c.context, run_id=c.run.id)


async def test_retry_pinned_version_and_attach(case):
    c = case
    c.prepared.run = None
    old = uuid4()
    c.turn.agent_version_id = c.run.agent_version_id = old
    response = await sut.submit_coach_turn(*c.args)
    assert response.headers["X-AgentHub-Agent-Version-Id"] == str(old)
    assert sut.require_coach_version.await_args_list == [
        call(c.runtime.session_factory, c.access, c.version),
        call(c.runtime.session_factory, c.access, old, attached_replay=True),
        call(c.runtime.session_factory, c.access, old, attached_replay=True),
    ]
    c.runtime.attach_stream.assert_called_once_with(c.context, run_id=c.run.id)
    c.runtime.stream.assert_not_called()


async def test_previous_turn_without_run_cannot_dispatch(case):
    case.turn.agent_version_id = uuid4()
    case.turn.agent_run_id = None
    with pytest.raises(AgentHubError):
        await sut.submit_coach_turn(*case.args)
    case.service.ensure_stream_run.assert_not_awaited()
    case.runtime.stream.assert_not_called()


async def test_previous_turn_prepared_anew_does_not_use_replay_pin(case):
    old = case.turn.agent_version_id = case.run.agent_version_id = uuid4()

    async def check(_factory, _access, version_id, *, attached_replay=False):
        if version_id == old and not attached_replay:
            raise AgentHubError("COACH_NOT_CONFIGURED", "Coach is unavailable.", 503)

    sut.require_coach_version.side_effect = check
    with pytest.raises(AgentHubError):
        await sut.submit_coach_turn(*case.args)
    case.runtime.close_unstarted_stream.assert_awaited_once()
    case.runtime.stream.assert_not_called()


@pytest.mark.parametrize(
    "reason", ["thread", "agent_id", "created_by", "binding", "version", "origin"]
)
async def test_denied_before_open(case, reason):
    c = case
    if reason == "thread":
        c.service.resolve_agent_version.return_value = (
            NS(**(vars(c.thread) | {"id": uuid4()})),
            c.version,
        )
    elif reason == "binding":
        c.bindings.require.return_value = uuid4()
    elif reason == "version":
        sut.require_coach_version.side_effect = AgentHubError("DENIED", "Denied", 403)
    elif reason == "origin":
        c.context.execution_origin = "EVALUATION"
    else:
        setattr(c.thread, reason, uuid4())
    with pytest.raises(AgentHubError):
        await sut.submit_coach_turn(*c.args)
    c.service.open_submission.assert_not_awaited()


@pytest.mark.parametrize("field", ["thread_id", "client_token"])
async def test_misbound_turn_denied_before_prepare(case, field):
    setattr(case.turn, field, uuid4().hex if field == "client_token" else uuid4())
    with pytest.raises(AgentHubError) as caught:
        await sut.submit_coach_turn(*case.args)
    assert caught.value.status_code == 404
    case.service.ensure_stream_run.assert_not_awaited()


@pytest.mark.parametrize("attach", [True, False])
@pytest.mark.parametrize("reason", ["revoked", "scope", "turn", "version", "policy"])
async def test_denied_before_stream(case, attach, reason):
    c = case
    if attach:
        c.prepared.run = None
    denied = AgentHubError("DENIED", "Denied", 404)
    if reason == "revoked":
        c.bindings.require.side_effect = [c.thread.id, denied]
    elif reason == "scope":
        sut.require_coach_run.side_effect = denied
    elif reason == "turn":
        c.run.thread_turn_id = uuid4()
    elif reason == "version":
        c.run.agent_version_id = uuid4()
    else:
        sut.require_coach_version.side_effect = [None, denied]
    with pytest.raises(AgentHubError) as exc:
        await sut.submit_coach_turn(*c.args)
    assert exc.value.status_code == 404
    c.runtime.stream.assert_not_called()
    c.runtime.attach_stream.assert_not_called()


async def test_worker_rejected_before_service_creation():
    settings = NS(run_execution_in_worker=True)
    request = Request(
        {
            "type": "http",
            "app": NS(state=NS(settings=settings)),
            "path_params": {"conversation_id": str(uuid4())},
        }
    )
    access = CoachAccess(
        context=NS(user_id=str(uuid4()), execution_origin="API"),
        agent_id=uuid4(),
        subject_id=uuid4(),
    )
    with pytest.raises(AgentHubError) as exc:
        await sut.submit_coach_turn(request, access, uuid4(), "question", uuid4().hex)
    assert exc.value.code == "COACH_WORKER_UNSUPPORTED"
