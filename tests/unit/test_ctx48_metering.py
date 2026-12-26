"""Offline short ledger integration. Only the streaming provider is synthetic."""

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS

import pytest

from packages.model_gateway.errors import EmptyModelResponseError
from scripts import ctx43_gateway as gw
from scripts.eval4_gateway import EvaluationLedger

PARTIAL = '{"action":"write","refs":["synthetic-fragment'
KEY = "synthetic-first-request"
BUDGET = dict(reservation_fen=6, short_context=True)
pytestmark = pytest.mark.asyncio


def transport(path):
    return gw.ContextTransport("ws-dev.cn-beijing.maas.aliyuncs.com", "synthetic", path, **BUDGET)


async def ask(client, key=KEY):
    return await client.request(
        key, [{"role": "user", "content": "synthetic-input"}], window=1536, reserve=160
    )


def snapshot(path):
    with closing(sqlite3.connect(path / "eval4.sqlite3")) as db:
        dump = "\n".join(db.iterdump())
        assert all(text not in dump for text in (KEY, "synthetic-input", "synthetic-fragment"))
        (stopped,) = db.execute("SELECT stopped FROM short_policy").fetchone()
        rows = db.execute(
            "SELECT status,input_tokens,output_tokens FROM attempts ORDER BY rowid"
        ).fetchall()
        return stopped, rows


def usage(**changes):
    return NS(**(dict(input_tokens=1376, output_tokens=160, cached_tokens=64) | changes))


def final(text=PARTIAL, reason="length", **changes):
    data = dict(content=text, finish_reason=reason, usage=usage(), tool_calls=())
    return NS(message_delta=None, response=NS(**(data | changes)))


def delta(text):
    return NS(message_delta=text, response=None)


@pytest.fixture
def streams(monkeypatch):
    calls = []
    batches = []

    async def stream(*_):
        calls.append(1)
        for event in batches.pop(0):
            if isinstance(event, BaseException):
                raise event
            yield event

    monkeypatch.setattr(gw, "build_gateway", lambda *a, **k: (NS(stream=stream), "dummy"))
    return batches, calls


async def test_metered_limit_is_not_a_decision_or_a_retry(tmp_path, streams):
    batches, calls = streams
    batches.append([delta(PARTIAL[:9]), delta(PARTIAL[9:]), final()])
    batches.append([delta("完整"), final("完整", "stop", usage=usage(output_tokens=2))])
    async with transport(tmp_path) as client:
        client.accept_metered_limits()
        text, receipt = await ask(client)
        assert text == "" and receipt["limited"] is True
        assert "synthetic-fragment" not in repr(receipt)
        assert receipt["input_tokens"] == 1376
        assert receipt["output_tokens"] == 160
        assert receipt["cached_tokens"] == 64
        assert receipt["cost_cny"] == pytest.approx(0.004032)
        assert calls == [1]
        settled = [("SETTLED_ESTIMATE", 1376, 160)]
        assert snapshot(tmp_path) == (0, settled)

        other, ordinary = await ask(client, "independent")
        assert other == "完整" and not ordinary.get("limited", False)
        settled.append(("SETTLED_ESTIMATE", 1376, 2))
        assert snapshot(tmp_path) == (0, settled)

    # A restart cannot grant a second physical call for an already settled key.
    async with transport(tmp_path) as client:
        client.accept_metered_limits()
        with pytest.raises(gw.MeteringFailure):
            await ask(client)
    assert snapshot(tmp_path)[1] == settled
    assert calls == [1, 1]


async def assert_halted(path, streams, events, *, enabled=True, cancelled=False):
    batches, calls = streams
    batches.append(events)
    async with transport(path) as client:
        if enabled:
            client.accept_metered_limits()
        with pytest.raises(asyncio.CancelledError if cancelled else gw.MeteringFailure):
            await ask(client)
        with pytest.raises(gw.MeteringFailure):
            await ask(client, "later")
    with pytest.raises(ValueError), EvaluationLedger(path, **BUDGET):
        pass
    assert calls == [1]
    assert snapshot(path) == (1, [("RESERVED_OR_UNKNOWN", None, None)])


async def test_length_requires_explicit_opt_in(tmp_path, streams):
    await assert_halted(tmp_path, streams, [delta(PARTIAL), final()], enabled=False)


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([delta(PARTIAL)], id="missing-final"),
        pytest.param([final()], id="missing-delta"),
        pytest.param([delta(""), final("")], id="empty"),
        pytest.param([delta("  "), final("  ")], id="whitespace"),
        pytest.param([delta(PARTIAL), final(PARTIAL + " ")], id="exact-match-required"),
        pytest.param([delta(PARTIAL), final(None)], id="missing-content"),
        pytest.param([delta(PARTIAL), final(reason=None)], id="missing-finish"),
        pytest.param([delta(PARTIAL), final(reason="max_tokens")], id="wrong-finish"),
        pytest.param([delta(PARTIAL), final(tool_calls=("tool",))], id="tool"),
        pytest.param([delta(PARTIAL), final(usage=None)], id="missing-usage"),
        pytest.param([delta(PARTIAL), final(usage=NS(input_tokens=8))], id="partial-usage"),
        pytest.param(
            [delta(PARTIAL), EmptyModelResponseError(output_limit_reached=True)],
            id="exception-is-not-a-metered-final",
        ),
        pytest.param([delta(PARTIAL), final(), TimeoutError()], id="interrupted-after-final"),
    ],
)
async def test_unverified_limit_stops(tmp_path, streams, events):
    await assert_halted(tmp_path, streams, events)


@pytest.mark.parametrize(
    "counts",
    [
        {"output_tokens": 161, "input_tokens": 100},
        {"input_tokens": 1377},
        {"output_tokens": 0},
        {"input_tokens": 0, "cached_tokens": 0},
        {"input_tokens": None},
        {"output_tokens": True},
        {"input_tokens": 1376.0},
        {"cached_tokens": -1},
        {"cached_tokens": 1377},
        {"cached_tokens": True},
    ],
)
async def test_invalid_totals_never_settle(tmp_path, streams, counts):
    await assert_halted(tmp_path, streams, [delta(PARTIAL), final(usage=usage(**counts))])


@pytest.mark.parametrize("after_final", [False, True])
async def test_cancellation_is_not_a_metered_result(tmp_path, streams, after_final):
    events = [delta(PARTIAL)]
    if after_final:
        events.append(final())
    events.append(asyncio.CancelledError())
    await assert_halted(tmp_path, streams, events, cancelled=True)


async def test_even_parseable_limited_output_is_discarded(tmp_path, streams):
    batches, calls = streams
    body = '{"action":"deny","value":"","refs":["e1"]}'
    batches.append([delta(body), final(body, usage=usage(input_tokens=100, output_tokens=20))])
    async with transport(tmp_path) as client:
        client.accept_metered_limits()
        text, receipt = await ask(client)
        assert text == "" and receipt["limited"] is True
    assert calls == [1]
    assert snapshot(tmp_path) == (0, [("SETTLED_ESTIMATE", 100, 20)])


async def test_sqlite_settlement_failure_stops(tmp_path, streams):
    with EvaluationLedger(tmp_path, **BUDGET):
        with closing(sqlite3.connect(tmp_path / "eval4.sqlite3")) as db:
            db.execute(
                """CREATE TRIGGER refuse_settlement BEFORE UPDATE OF status ON attempts
                   WHEN NEW.status = 'SETTLED_ESTIMATE'
                   BEGIN SELECT RAISE(ABORT, 'synthetic settlement fault'); END"""
            )
    await assert_halted(tmp_path, streams, [delta(PARTIAL), final()])
