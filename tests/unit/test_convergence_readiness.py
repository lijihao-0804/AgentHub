"""ASGI-only health checks with synthetic transport and storage."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from kombu import Connection, Consumer, Queue
from pydantic import SecretStr

from apps.api.app import create_app
from apps.worker.health import HEARTBEAT_TTL, ConsumerHealth, heartbeat_key
from packages.core.config.settings import Settings

CANARY = "synthetic-private-value"


class Broker:
    def __init__(self):
        self.ping = AsyncMock(return_value=True)
        self.ttl = AsyncMock(return_value=10)
        self.depths = [0, 0, 0, 0]
        self.delivery = [0, 0, 0]

    def pipeline(self, transaction):
        pipe = Mock()

        async def execute():
            if transaction:
                pipe.hlen.assert_called_once_with("unacked")
                pipe.zcard.assert_called_once_with("unacked_index")
                assert pipe.zcount.call_args.args[:2] == ("unacked_index", "-inf")
                return self.delivery
            assert [c.args[0] for c in pipe.llen.call_args_list] == [
                "sample",
                "sample\x06\x163",
                "sample\x06\x166",
                "sample\x06\x169",
            ]
            if isinstance(self.depths, Exception):
                raise self.depths
            return self.depths

        pipe.execute = execute
        return pipe


@pytest.fixture
def system(monkeypatch):
    monkeypatch.delenv("AGENTHUB_COACH_TOKEN", raising=False)
    settings = Settings.model_construct(
        testing=True,
        test_queue="sample",
        dependencies_token=SecretStr("local-probe"),
        ready_timeout_ms=100,
        qdrant_url="http://vector.invalid/",
        redis_url="redis://broker.invalid",
    )
    app = create_app(settings)
    db = AsyncMock()
    broker = Broker()

    @asynccontextmanager
    async def connect():
        yield db

    app.state.db_engine = SimpleNamespace(connect=connect)
    app.state.redis = broker
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/"
    )
    vector = SimpleNamespace(status=200, calls=0)

    async def respond(request):
        assert request.url == "http://vector.invalid/readyz"
        vector.calls += 1
        if vector.status is None:
            await asyncio.Event().wait()
        return httpx.Response(vector.status, text=CANARY)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw)
    )
    return SimpleNamespace(client=client, settings=settings, db=db, broker=broker, vector=vector)


async def _dependencies(client):
    response = await client.get("dependencies", headers={"Authorization": "Bearer local-probe"})
    assert response.status_code == 200
    for private in (CANARY, "vector.invalid", "broker.invalid", "sample"):
        assert private not in response.text
    return response.json()["dependencies"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["postgres", "redis", "qdrant", "queue", "worker"])
async def test_isolated_dependency_failure_and_recovery(system, fault, caplog):
    s = system
    async with s.client as client:
        if fault == "postgres":
            s.db.execute.side_effect = RuntimeError(CANARY)
        elif fault == "redis":
            s.broker.ping.side_effect = RuntimeError(CANARY)
        elif fault == "queue":
            s.broker.depths = RuntimeError(CANARY)
        elif fault == "worker":
            s.broker.ttl.return_value = -2
        else:
            s.vector.status = 503
        assert (await client.get("health")).status_code == 200
        s.db.execute.assert_not_awaited()
        assert (await client.get("ready")).status_code == (503 if fault == "postgres" else 200)
        s.broker.ping.assert_not_awaited()
        assert s.vector.calls == 0
        statuses = await _dependencies(client)
        for name in ("postgres", "redis", "qdrant", "worker", "queue"):
            assert statuses[name] == ("degraded" if name == fault else "healthy")
        assert statuses["backlog"] == ("unknown" if fault == "queue" else "empty")
        s.db.execute.side_effect = s.broker.ping.side_effect = None
        s.broker.depths = [0] * 4
        s.broker.ttl.return_value = 10
        s.vector.status = 200
        assert (await client.get("ready")).status_code == 200
        assert (await _dependencies(client))[fault] == "healthy"
        assert CANARY not in caplog.text


@pytest.mark.asyncio
async def test_disabled_is_not_outage(system):
    system.settings.redis_url = system.settings.qdrant_url = ""
    async with system.client as client:
        states = await _dependencies(client)
        assert states.pop("postgres") == "healthy"
        assert set(states.values()) == {"disabled"}
        system.broker.ping.assert_not_awaited()
        system.broker.ttl.assert_not_awaited()
        assert system.vector.calls == 0


@pytest.mark.asyncio
async def test_backlog_survives_worker_loss_and_recovery(system):
    broker = system.broker
    broker.depths[-1] = 2
    broker.ttl.return_value = -2
    async with system.client as client:
        for counts, expected in [
            ([1, 1, 0], "in_flight"),
            ([1, 1, 1], "reconcile_required"),
            ([1, 0, 0], "inconsistent"),
            ([0, 0, 0], "clear"),
        ]:
            broker.delivery = counts
            state = await _dependencies(client)
            assert state["broker_delivery"] == expected
            assert state["backlog"] == "pending"
            assert state["worker"] == "degraded"
        broker.ttl.return_value = 8
        assert (await _dependencies(client))["backlog"] == "pending"
        broker.depths[-1] = 0
        assert (await _dependencies(client))["backlog"] == "empty"
        broker.ttl.assert_awaited_with(heartbeat_key("sample"))


@pytest.mark.asyncio
async def test_slow_postgres_and_vector_do_not_mask_pending_work(system):
    async def hang(*args):
        await asyncio.Event().wait()

    system.db.execute.side_effect = hang
    system.vector.status = None
    system.broker.depths[0] = 1
    async with system.client as client, asyncio.timeout(2):
        assert (await client.get("ready")).status_code == 503
        states = await _dependencies(client)
        assert states["postgres"] == states["qdrant"] == "degraded"
        assert states["backlog"] == "pending"
        assert states["worker"] == "healthy"


@pytest.mark.asyncio
async def test_broker_timeout_never_means_empty(system):
    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    broker = system.broker
    broker.ping = broker.ttl = hang
    broker.pipeline = lambda **kw: Mock(execute=hang)
    async with system.client as client:
        async with asyncio.timeout(2):
            state = await _dependencies(client)
        assert state["postgres"] == state["qdrant"] == "healthy"
        assert state["redis"] == state["queue"] == "degraded"
        assert state["backlog"] == state["worker"] == state["broker_delivery"] == "unknown"


@pytest.fixture
def task_consumer():
    with Connection("memory://") as connection:
        tasks = Consumer(connection, queues=[Queue("sample"), Queue("other")], auto_declare=False)
        try:
            yield tasks
        finally:
            tasks.cancel()


@pytest.mark.parametrize("already_consuming", [False, True])
def test_only_ready_subscribed_consumer_refreshes_lease(
    monkeypatch, task_consumer, already_consuming
):
    client = Mock()
    monkeypatch.setattr("apps.worker.health.Redis.from_url", Mock(return_value=client))
    health = ConsumerHealth()
    consumer = SimpleNamespace(
        heart=SimpleNamespace(tref=object()),
        app=SimpleNamespace(
            main="agenthub",
            conf=SimpleNamespace(task_default_queue="sample", broker_url="redis://broker.invalid"),
        ),
        task_consumer=task_consumer,
        connection=SimpleNamespace(connected=True),
    )
    health.heartbeat(consumer.heart)
    if already_consuming:
        # Both Celery event loops consume before notifying worker_ready.
        task_consumer.consume()
    health.ready(consumer)
    if not already_consuming:
        client.set.assert_not_called()
        task_consumer.consume()
        health.heartbeat(consumer.heart)
    assert task_consumer.consuming_from("sample")
    client.set.assert_called_once_with(heartbeat_key("sample"), "1", ex=HEARTBEAT_TTL)
    task_consumer.cancel()
    assert not task_consumer.consuming_from("sample")
    assert "sample" in [q.name for q in task_consumer.queues]
    health.heartbeat(consumer.heart)
    assert client.set.call_count == 1
    task_consumer.consume()
    health.heartbeat(consumer.heart)
    assert client.set.call_count == 2
    task_consumer.cancel_by_queue("sample")
    assert task_consumer.consuming_from("other")
    health.heartbeat(consumer.heart)
    assert client.set.call_count == 2
    task_consumer.add_queue(Queue("sample"))
    task_consumer.consume()
    client.set.side_effect = RuntimeError(CANARY)
    health.heartbeat(consumer.heart)
    consumer.connection.connected = False
    health.heartbeat(consumer.heart)
    consumer.connection.connected = True
    consumer.heart.tref = None
    health.heartbeat(consumer.heart)
    health.close()
    assert client.set.call_count == 3
    client.close.assert_called_once()
    client.delete.assert_not_called()
