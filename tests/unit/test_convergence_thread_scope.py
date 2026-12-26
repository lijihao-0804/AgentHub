"""In-memory SQLite checks of the ordinary and Coach ThreadService surfaces."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from packages.agent_runtime.models import Agent
from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_models import CoachBinding
from packages.threads.models import AgentThread, ThreadTurn
from packages.threads.service import ThreadService
from tests.unit.test_coach_v1_replay import store

__all__ = ["store"]
pytestmark = pytest.mark.asyncio


@pytest.fixture
def scoped(store):
    s = store
    s.context.permissions = frozenset({"workspace_read", "agent_run"})
    s.private = s.keys["thread_id"]
    s.agent = s.keys["agent_id"]
    s.public = uuid4()
    s.reserved = uuid4()
    agent = Table(
        Agent.__tablename__,
        MetaData(),
        *(
            Column(c.name, JSON() if isinstance(c.type, JSONB) else c.type)
            for c in Agent.__table__.columns
        ),
    )
    with s.engine.begin() as db:
        agent.create(db)
        db.execute(
            agent.insert().values(id=s.agent, workspace_id=s.rows[AgentThread]["workspace_id"])
        )
        db.execute(s.tables[AgentThread].update().values(kind="general", title="private"))
        db.execute(
            s.tables[ThreadTurn]
            .update()
            .values(sequence=1, input_hash=sha256(b"question").hexdigest())
        )
        db.execute(
            s.tables[CoachBinding]
            .insert()
            .values(
                {
                    **s.rows[CoachBinding],
                    "conversation_id": uuid4(),
                    "thread_id": s.reserved,
                }
            )
        )

    @asynccontextmanager
    async def sessions():
        with Session(s.engine, expire_on_commit=False) as session:
            yield SimpleNamespace(
                **{
                    name: AsyncMock(wraps=getattr(session, name))
                    for name in (
                        "scalar",
                        "scalars",
                        "execute",
                        "commit",
                        "rollback",
                        "refresh",
                        "delete",
                    )
                },
                add=session.add,
                expunge=session.expunge,
            )

    s.runtime = AsyncMock()
    options = dict(thread_protection=AsyncMock(), run_service=s.runtime)
    s.ordinary = ThreadService(sessions, **options)
    s.coach = ThreadService(sessions, coach_only=True, **options)
    return s


async def _hidden(operation, code="THREAD_NOT_FOUND"):
    with pytest.raises(AgentHubError) as exc:
        await operation
    assert (exc.value.status_code, exc.value.code) == (404, code)


async def _create(s, service, thread, title):
    return await service.create_thread(s.context, agent_id=s.agent, title=title, thread_id=thread)


async def test_creation_needs_the_right_reservation_and_preserves_identity_conflicts(scoped):
    s = scoped
    await _hidden(_create(s, s.ordinary, s.reserved, "reserved"))
    await _hidden(_create(s, s.coach, s.public, "public"))
    await _hidden(_create(s, s.coach, None, "anonymous"))
    for service, thread, title in (
        (s.coach, s.reserved, "reserved"),
        (s.ordinary, s.public, "public"),
    ):
        for _ in range(2):
            assert (await _create(s, service, thread, title)).id == thread
        with pytest.raises(AgentHubError) as exc:
            await _create(s, service, thread, "changed")
        assert exc.value.code == "THREAD_IDEMPOTENCY_CONFLICT"
    await _hidden(_create(s, s.ordinary, s.reserved, "reserved"))
    await _hidden(_create(s, s.coach, s.public, "public"))


async def test_stream_cannot_use_an_ordinary_thread_to_dispatch_a_coach_turn(scoped):
    s = scoped
    await _create(s, s.ordinary, s.public, "public")
    turn = await s.coach.token_turn(s.context, s.private, s.token, user_input="question")
    await _hidden(
        s.ordinary.ensure_stream_run(
            s.context, thread_id=s.public, agent_version_id=turn.agent_version_id, turn=turn
        )
    )
    s.runtime.prepare_stream.assert_not_awaited()


async def test_scope_filters_before_paging_and_preserves_in_scope_turns(scoped):
    s = scoped
    await _create(s, s.ordinary, s.public, "public")
    for service, thread, hidden in (
        (s.ordinary, s.public, s.private),
        (s.coach, s.private, s.public),
    ):
        await _hidden(service.get_thread(s.context, hidden))
        await _hidden(service.list_turns(s.context, hidden))
        await _hidden(service.open_turn(s.context, hidden, user_input="no"))
        turn = await service.open_turn(
            s.context, thread, user_input="question", client_token=s.token
        )
        replay = await service.token_turn(s.context, thread, s.token, user_input="question")
        assert turn.id == replay.id
        assert [t.id for t in await service.list_turns(s.context, thread)] == [turn.id]
        [(history, _, _)] = await service.turn_summaries(s.context, thread)
        assert history.id == turn.id
        [visible] = await service.list_threads(
            s.context, agent_id=s.agent, kind="general", include_turn_count=True, limit=1
        )
        assert (visible.id, visible.turn_count) == (thread, 1)
        assert await service.list_threads(s.context, offset=1) == []
        updated = await service.update_thread(s.context, thread, title="edited")
        assert updated.title == (await service.get_thread(s.context, thread)).title == "edited"


@pytest.mark.parametrize("state", ["active", "revoked", "ledger_only"])
async def test_reserved_history_never_becomes_ordinary(scoped, state):
    s = scoped
    ctx, thread = s.context, s.private
    turn = await s.coach.token_turn(ctx, thread, s.token, user_input="question")
    with s.engine.begin() as db:
        if state == "revoked":
            db.execute(s.tables[CoachBinding].update().values(revoked_at=datetime.now(UTC)))
        elif state == "ledger_only":
            db.execute(s.tables[CoachBinding].delete())
    for service in [s.ordinary] if state == "active" else [s.ordinary, s.coach]:
        for role in (
            ctx,
            SimpleNamespace(workspace_id=ctx.workspace_id, permissions={"workspace_read"}),
        ):
            assert await service.list_threads(role) == []
            await _hidden(service.get_thread(role, thread))
            await _hidden(service.list_turns(role, thread))
            await _hidden(service.turn_summaries(role, thread))
        await _hidden(_create(s, service, thread, "private"))
        await _hidden(service.update_thread(ctx, thread, title="no"))
        await _hidden(service.delete_thread(ctx, thread))
        await _hidden(service.resolve_agent_version(ctx, thread))
        await _hidden(service.submit_turn(ctx, thread, user_input="no"))
        await _hidden(service.open_turn(ctx, thread, user_input="question", client_token=s.token))
        await _hidden(
            service.token_turn(ctx, thread, s.token, user_input="changed"), "THREAD_TURN_NOT_FOUND"
        )
        await _hidden(service.attach_run(ctx, turn_id=s.turn, run_id=s.run))
        await _hidden(
            service.ensure_stream_run(
                ctx, thread_id=thread, agent_version_id=turn.agent_version_id, turn=turn
            )
        )
    s.runtime.prepare_run.assert_not_awaited()
    s.runtime.prepare_stream.assert_not_awaited()
