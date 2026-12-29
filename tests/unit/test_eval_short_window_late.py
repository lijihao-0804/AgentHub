"""Synthetic regressions for late settlement and duplicate reservation races."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace as NS

import pytest

from scripts import ctx43_gateway as gateway
from scripts.eval4_gateway import _request_hash
from scripts.eval_cost_window import CostWindow, Tariff
from scripts.eval_short_window import SharedShortLedger, SharedShortTransport

PRICE = Tariff(gateway.MODEL, 2, 8, 50_000_000, 5_000_000, 1000, "a" * 64)
BOUND = PRICE.charge(8192, 160)
HOST = "ws-example.cn-beijing.maas.aliyuncs.com"


@pytest.fixture()
def pool(tmp_path):
    def build(rate=PRICE, name="shared.sqlite3"):
        window = CostWindow(tmp_path / name, rate)
        window.initialize()
        return window

    return build


@pytest.mark.parametrize("failure", ["timeout", "cancel"])
def test_late_terminal_cannot_settle_after_transport_failure(
    monkeypatch, tmp_path, pool, failure
):
    calls = []

    async def send(*args):
        calls.append(True)
        yield NS(message_delta="[]", response=None)
        if failure == "timeout":
            raise TimeoutError
        raise asyncio.CancelledError

    monkeypatch.setattr(
        gateway, "build_gateway", lambda *args, **kwargs: (NS(stream=send), None)
    )
    window = pool()

    async def run():
        async with SharedShortTransport(
            HOST,
            "fixture",
            tmp_path / "lane",
            window=window,
            reservation_fen=8,
        ) as transport:
            transport.accept_metered_limits()
            expected = gateway.MeteringFailure if failure == "timeout" else asyncio.CancelledError
            with pytest.raises(expected):
                await transport.request(
                    "late",
                    [{"role": "user", "content": "synthetic"}],
                    window=8192,
                    reserve=160,
                )

            ledger = transport._ledger
            before = window.audit()
            assert len(calls) == 1
            assert (before.unknown, before.metered, before.unknown_calls) == (BOUND, 0, 1)
            assert ledger._connection().execute(
                "SELECT status,input_tokens,output_tokens,cost_cny FROM attempts"
            ).fetchall() == [("RESERVED_OR_UNKNOWN", None, None, None)]
            assert ledger._connection().execute(
                "SELECT state,input,output,charge FROM cap.calls"
            ).fetchall() == [("UNKNOWN", None, None, None)]
            assert ledger._connection().execute(
                "SELECT stopped FROM short_policy"
            ).fetchone() == (1,)

            with pytest.raises(ValueError, match="No live reservation"):
                ledger.settle("late", input_tokens=27, output_tokens=5)

            after = window.audit()
            assert after == before
            assert ledger._connection().execute(
                "SELECT status,input_tokens,output_tokens,cost_cny FROM attempts"
            ).fetchall() == [("RESERVED_OR_UNKNOWN", None, None, None)]
            assert ledger._connection().execute(
                "SELECT state,input,output,charge FROM cap.calls"
            ).fetchall() == [("UNKNOWN", None, None, None)]

            with pytest.raises(gateway.MeteringFailure):
                await transport.request(
                    "late",
                    [{"role": "user", "content": "synthetic"}],
                    window=8192,
                    reserve=160,
                )
            assert len(calls) == 1

    asyncio.run(run())


def test_duplicate_reserve_failure_does_not_revoke_inflight_settlement(
    monkeypatch, tmp_path, pool
):
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def send(*args):
        calls.append(True)
        yield NS(message_delta="[]", response=None)
        started.set()
        await release.wait()
        yield NS(
            message_delta=None,
            response=NS(
                content="[]",
                tool_calls=(),
                finish_reason="stop",
                usage=NS(input_tokens=27, output_tokens=5, cached_tokens=0),
            ),
        )

    monkeypatch.setattr(
        gateway, "build_gateway", lambda *args, **kwargs: (NS(stream=send), None)
    )
    window = pool()

    async def run():
        async with SharedShortTransport(
            HOST,
            "fixture",
            tmp_path / "lane",
            window=window,
            reservation_fen=8,
        ) as transport:
            transport.accept_metered_limits()
            first = asyncio.create_task(
                transport.request(
                    "same",
                    [{"role": "user", "content": "synthetic"}],
                    window=8192,
                    reserve=160,
                )
            )
            await started.wait()
            assert len(calls) == 1
            assert transport._ledger._pending == {_request_hash("same"): 160}

            try:
                with pytest.raises(gateway.MeteringFailure):
                    await transport.request(
                        "same",
                        [{"role": "user", "content": "synthetic"}],
                        window=8192,
                        reserve=160,
                    )
                assert transport._blocked is True
                assert transport._ledger._pending == {_request_hash("same"): 160}
                assert transport._ledger._connection().execute(
                    "SELECT stopped FROM short_policy"
                ).fetchone() == (1,)
            finally:
                release.set()

            text, metrics = await first
            assert text == "[]"
            assert metrics["output_tokens"] == 5
            assert len(calls) == 1

    asyncio.run(run())
    balance = window.audit()
    assert (balance.metered, balance.unknown, balance.completed_calls) == (94, 0, 1)


def test_two_concurrent_requests_compete_for_last_allowance(tmp_path, pool):
    last = replace(PRICE, total=PRICE.margin + PRICE.opening + BOUND)
    window = pool(last, "last.sqlite3")
    with SharedShortLedger(tmp_path / "lane", window=window, reservation_fen=2):
        pass

    ready = Barrier(2)

    def short_worker():
        try:
            with SharedShortLedger(
                tmp_path / "lane", window=window, reservation_fen=2
            ) as ledger:
                ready.wait(timeout=20)
                ledger.reserve("short-slot", input_bytes=44, max_tokens=160)
            return ("short", "admitted", "")
        except Exception as error:
            ready.abort()
            return ("short", "rejected", f"{type(error).__name__}: {error}")

    def standard_worker():
        try:
            ready.wait(timeout=20)
            window.reserve(
                "standard-slot", model=gateway.MODEL, input_limit=8192, output_limit=160
            )
            return ("standard", "admitted", "")
        except Exception as error:
            ready.abort()
            return ("standard", "rejected", f"{type(error).__name__}: {error}")

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda fn: fn(), (short_worker, standard_worker)))

    admitted = [result for result in results if result[1] == "admitted"]
    rejected = [result for result in results if result[1] == "rejected"]
    assert len(admitted) == 1, f"expected exactly one admission: {results}"
    assert len(rejected) == 1, f"expected exactly one rejection: {results}"
    assert "Insufficient" in rejected[0][2], f"wrong loser failure: {results}"
    assert "block dispatch" not in rejected[0][2], f"wrong stop reason: {results}"

    balance = window.audit()
    assert balance.completed_calls == 0
    assert balance.pending_calls + balance.unknown_calls == 1
    assert balance.pending + balance.unknown == BOUND
    assert balance.metered == 0
    assert balance.available == 0
