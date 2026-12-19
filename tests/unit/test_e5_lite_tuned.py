import asyncio
import json
from time import perf_counter
from unittest.mock import AsyncMock

import pytest

from benchmarks.experiments import e5_lite as base
from benchmarks.experiments import e5_lite_tuned as tuned


def make_benchmark():
    bench = tuned.TunedBenchmark(AsyncMock(), AsyncMock(), "fixture")
    bench.stage = base.Stage("P2-tuned", 50, 30)
    bench.phase = "fixture-queue"
    return bench


@pytest.mark.asyncio
async def test_saturated_local_gate_has_no_broker_or_database_io():
    bench = make_benchmark()
    bench.pending.update(str(index) for index in range(tuned.TUNED_QUEUE))
    response = await bench.run()
    assert response.status_code == 429
    assert bench.local_rejections == 1
    assert not bench.waiters
    assert not bench.broker.mock_calls and not bench.pool.mock_calls


@pytest.mark.asyncio
async def test_dequeue_releases_waiting_slot_and_returns_audited_success():
    bench = make_benchmark()
    queue = asyncio.Queue()

    async def push(key, item):
        await queue.put((key, item))

    async def pop(key, *, timeout):
        return await queue.get()

    async def execute(item):
        assert item["id"] not in bench.pending
        bench.waiters[item["id"]].set_result("ok")

    bench.broker.rpush.side_effect = push
    bench.broker.blpop.side_effect = pop
    bench.execute = execute
    consumer = asyncio.create_task(bench.consume())
    try:
        response = await asyncio.wait_for(bench.run(), 1)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
    assert response.status_code == 200
    payload = json.loads(bench.broker.rpush.call_args.args[1])
    assert payload["deadline"] - payload["accepted"] == pytest.approx(tuned.TUNED_DEADLINE_S)
    assert not bench.pending and not bench.waiters


@pytest.mark.asyncio
async def test_open_loop_keeps_fixed_arrivals_even_if_every_call_rejects(monkeypatch):
    async def reject(client, due, rows):
        rows.append({"scheduled": due, "status": 429})

    monkeypatch.setattr(tuned, "one_arrival", reject)
    begin = perf_counter()
    rows = []
    stop = asyncio.Event()
    await tuned.open_arrivals(50, 0.06, None, begin, begin + 0.06, stop, rows)
    assert not stop.is_set()
    assert [row["scheduled"] - begin for row in rows] == pytest.approx([0, 0.02, 0.04])
