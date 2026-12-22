"""Coach binding contract against an already migrated, isolated PostgreSQL database."""

import asyncio
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_binding import CoachBindings, notify_on_revoke
from packages.threads.coach_models import CoachBinding
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_thread_history_m3 import TEST_DATABASE_URL, db_factory

__all__ = ["db_factory"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.fixture
def bindings(db_factory):
    return CoachBindings(db_factory)


async def _tenant(db_factory):
    async with db_factory() as session:
        base = await _seed(session, label=f"coach-{uuid4().hex}")
    return base["context"], base["version"].agent_id


@pytest_asyncio.fixture
async def identity(db_factory):
    context, agent_id = await _tenant(db_factory)
    return context, {"subject_id": uuid4(), "agent_id": agent_id, "conversation_id": uuid4()}


async def _not_found(operation):
    with pytest.raises(AgentHubError) as error:
        await operation
    assert error.value.status_code == 404


async def _assert_only_binding(db_factory, context, key, expected):
    assert isinstance(expected, UUID)
    async with db_factory() as session:
        rows = await session.scalars(
            select(CoachBinding).where(CoachBinding.workspace_id == UUID(context.workspace_id))
        )
        row = rows.one()
        assert row.thread_id == expected
        assert row.conversation_id == key["conversation_id"]
        assert row.subject_id == key["subject_id"]
        assert row.agent_id == key["agent_id"]
        assert row.actor_id == UUID(context.user_id)


async def test_two_subjects_share_platform_account_but_cannot_swap_conversations(
    bindings, identity
):
    ctx, alice = identity
    bob = {**alice, "subject_id": uuid4(), "conversation_id": uuid4()}
    alice_thread = await bindings.reserve(ctx, **alice)
    bob_thread = await bindings.reserve(ctx, **bob)
    assert alice_thread != bob_thread

    for owner, other, expected in ((alice, bob, alice_thread), (bob, alice, bob_thread)):
        impostor = {**owner, "subject_id": other["subject_id"]}
        await _not_found(bindings.require(ctx, **impostor))
        await _not_found(bindings.reserve(ctx, **impostor))
        await _not_found(bindings.revoke(ctx, **impostor))
        assert await bindings.require(ctx, **owner) == expected
        assert await bindings.reserve(ctx, **owner) == expected


async def test_revoke_is_scoped_to_one_conversation(bindings, identity):
    ctx, first = identity
    second = {**first, "conversation_id": uuid4()}
    first_thread = await bindings.reserve(ctx, **first)
    await _not_found(bindings.require(ctx, **second))
    second_thread = await bindings.reserve(ctx, **second)
    assert first_thread != second_thread
    assert await bindings.require(ctx, **first) == first_thread
    assert await bindings.revoke(ctx, **first) == first_thread
    await _not_found(bindings.require(ctx, **first))
    await _not_found(bindings.reserve(ctx, **first))
    await _not_found(bindings.require(ctx, **{**first, "subject_id": uuid4()}))
    assert await bindings.require(ctx, **second) == second_thread


async def test_commit_signal_is_local_to_the_revoking_request(bindings, identity):
    ctx, first = identity
    second = {**first, "conversation_id": uuid4()}
    keys = [first, second]
    expected = [await bindings.reserve(ctx, **key) for key in keys]
    received = [[], []]

    async def remove(index):
        with notify_on_revoke(received[index].append):
            await asyncio.sleep(0)
            await bindings.revoke(ctx, **keys[index])
            await _not_found(bindings.require(ctx, **keys[index]))

    await asyncio.gather(remove(0), remove(1))
    assert received == [[thread] for thread in expected]
    third = {**first, "conversation_id": uuid4()}
    await bindings.reserve(ctx, **third)
    await bindings.revoke(ctx, **third)
    assert received == [[thread] for thread in expected]


async def test_concurrent_retries_reserve_one_thread_id(db_factory, bindings, identity):
    ctx, key = identity
    async with asyncio.timeout(15):
        results = await asyncio.gather(*(bindings.reserve(ctx, **key) for _ in range(4)))
    thread_id = await bindings.require(ctx, **key)
    assert results == [thread_id] * 4
    await _assert_only_binding(db_factory, ctx, key, thread_id)


async def test_competing_subjects_have_one_winner(db_factory, bindings, identity):
    ctx, first = identity
    contenders = [first, {**first, "subject_id": uuid4()}]
    async with asyncio.timeout(15):
        results = await asyncio.gather(
            *(bindings.reserve(ctx, **key) for key in contenders), return_exceptions=True
        )
    assert sum(isinstance(result, UUID) for result in results) == 1, results
    for key, result in zip(contenders, results, strict=True):
        if isinstance(result, UUID):
            assert await bindings.require(ctx, **key) == result
            await _assert_only_binding(db_factory, ctx, key, result)
        else:
            assert isinstance(result, AgentHubError) and result.status_code == 404
            await _not_found(bindings.require(ctx, **key))


async def test_workspace_boundary_even_with_known_subject_and_conversation(
    db_factory, bindings, identity
):
    ctx, key = identity
    other_ctx, other_agent = await _tenant(db_factory)
    original = await bindings.reserve(ctx, **key)
    # Change only workspace_id, keeping the platform principal and all request keys.
    wrong_workspace = ctx.model_copy(update={"workspace_id": other_ctx.workspace_id})
    for operation in (bindings.require, bindings.revoke):
        await _not_found(operation(wrong_workspace, **key))

    local_key = {**key, "agent_id": other_agent}
    await _not_found(bindings.require(other_ctx, **local_key))
    local = await bindings.reserve(other_ctx, **local_key)
    assert local != original
    for operation in (bindings.require, bindings.reserve, bindings.revoke):
        await _not_found(operation(wrong_workspace, **local_key))  # Wrong actor only.
        await _not_found(operation(other_ctx, **key))  # Wrong agent only.
    assert await bindings.require(other_ctx, **local_key) == local
    assert await bindings.revoke(other_ctx, **local_key) == local
    assert await bindings.require(ctx, **key) == original
