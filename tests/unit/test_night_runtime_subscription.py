"""Cancellation boundaries of the Redis SSE follower (no external services)."""

import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.agent_runtime.streaming.event_wakeup import (
    RedisRunEventWakeup,
    WakeupDisconnectedError,
    run_events_channel,
)


def client_pair():
    pubsub = AsyncMock()
    pubsub.get_message.return_value = {"type": "subscribe"}
    return Mock(pubsub=Mock(return_value=pubsub), aclose=AsyncMock()), pubsub


def bus_for(*clients):
    return RedisRunEventWakeup("memory://", client_factory=Mock(side_effect=clients))


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["subscribe", "get_message", "body", "unsubscribe", "aclose"])
async def test_cancel_before_or_after_ack_closes_once(phase):
    client, pubsub = client_pair()
    bus = bus_for(client)
    entered = asyncio.Event()
    release = asyncio.Event()
    closing = asyncio.Event()

    async def pause(*args, **kwargs):
        entered.set()
        await release.wait()

    async def close():
        closing.set()
        await release.wait()
        raise OSError("client close")

    client.aclose.side_effect = close
    if phase != "body":
        getattr(pubsub, phase).side_effect = pause

    async def listen():
        async with bus.subscribe(uuid4()) as subscription:
            assert subscription is not None
            if phase == "body":
                await pause()

    async with asyncio.timeout(2):
        task = asyncio.create_task(listen())
        try:
            await entered.wait()
            task.cancel("first")
            if phase not in ("unsubscribe", "aclose"):
                await closing.wait()
            await asyncio.sleep(0)
            task.cancel("second")
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="first"):
                await task
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert pubsub.unsubscribe.await_count == int(phase not in ("subscribe", "get_message"))
    pubsub.aclose.assert_awaited_once()
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_errors_do_not_mask_initial_cancellation():
    client, pubsub = client_pair()
    pubsub.get_message.side_effect = asyncio.CancelledError("initial")
    pubsub.aclose.side_effect = asyncio.CancelledError("inner")
    client.aclose.side_effect = RuntimeError("client")
    with pytest.raises(asyncio.CancelledError, match="initial"):
        async with bus_for(client).subscribe(uuid4()):
            pytest.fail("cancel must not become fallback")
    pubsub.aclose.assert_awaited_once()
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_setup_falls_back_after_release_and_next_subscription_recovers():
    partial, _ = client_pair()
    partial.pubsub.side_effect = OSError("construction")
    broken, failed = client_pair()
    failed.get_message.side_effect = TimeoutError()
    failed.aclose.side_effect = OSError("close")
    healthy, active = client_pair()
    bus = bus_for(partial, broken, healthy)
    run = uuid4()
    for client in (partial, broken):
        async with bus.subscribe(run) as subscription:
            assert subscription is None
            client.aclose.assert_awaited_once()
    failed.aclose.assert_awaited_once()
    async with bus.subscribe(run) as subscription:
        assert subscription is not None
        active.get_message.side_effect = [{"type": "message"}, None, OSError("disconnect")]
        assert await subscription.wait(timeout_seconds=1)
        with pytest.raises(WakeupDisconnectedError):
            await subscription.wait(timeout_seconds=1)
    active.unsubscribe.assert_awaited_once_with(run_events_channel(run))
    active.aclose.assert_awaited_once()
    healthy.aclose.assert_awaited_once()


def test_subscription_ownership_across_successive_loops():
    loops = []
    closed = []

    def make(_url):
        client, pubsub = client_pair()
        loops.append(asyncio.get_running_loop())

        async def record():
            closed.append(asyncio.get_running_loop())

        client.aclose.side_effect = pubsub.aclose.side_effect = record
        return client

    bus = RedisRunEventWakeup("memory://", client_factory=make)

    async def follow():
        async with bus.subscribe(uuid4()) as subscription:
            assert subscription is not None
        assert len(asyncio.all_tasks()) == 1

    asyncio.run(follow())
    asyncio.run(follow())
    assert loops[0] is not loops[1]
    assert closed == [loops[0], loops[0], loops[1], loops[1]]


@pytest.mark.asyncio
async def test_body_error_is_not_a_subscribe_failure():
    client, pubsub = client_pair()
    pubsub.unsubscribe.side_effect = ConnectionError()

    async def fail():
        async with bus_for(client).subscribe(uuid4()):
            raise ValueError("consumer")

    with pytest.raises(ValueError, match="consumer"):
        await fail()
    pubsub.aclose.assert_awaited_once()
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", [None, Mock(is_connected=False)])
async def test_cleanup_never_reconnects_a_disconnected_pubsub(connection):
    client, pubsub = client_pair()
    async with bus_for(client).subscribe(uuid4()) as subscription:
        assert subscription is not None
        pubsub.connection = connection
    pubsub.unsubscribe.assert_not_called()
    pubsub.aclose.assert_awaited_once()
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_stalled_unsubscribe_cannot_block_release():
    client, pubsub = client_pair()

    async def hang(channel):
        await asyncio.Future()

    pubsub.unsubscribe.side_effect = hang
    bus = RedisRunEventWakeup(
        "memory://", connect_timeout_seconds=0.05, client_factory=lambda _: client
    )
    async with asyncio.timeout(2), bus.subscribe(uuid4()) as subscription:
        assert subscription is not None
    pubsub.unsubscribe.assert_awaited_once()
    pubsub.aclose.assert_awaited_once()
    client.aclose.assert_awaited_once()
