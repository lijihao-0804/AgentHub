"""Fault injection for a short study. Real SQLite, no external calls."""

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS

import pytest

from packages.model_gateway.errors import (
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
)
from scripts import ctx43_gateway as gw
from scripts.eval4_gateway import EvaluationLedger, ShortStop

PRIVATE = "tenant-synthetic-must-not-persist"


def short(path):
    return EvaluationLedger(path, reservation_fen=6, short_context=True)


def probe(path):
    return gw.ContextTransport(
        "ws-dev.cn-beijing.maas.aliyuncs.com",
        "synthetic",
        path,
        reservation_fen=6,
        short_context=True,
    )


async def ask(t, key=PRIVATE):
    return await t.request(key, [{"role": "user", "content": PRIVATE}], window=1536, reserve=160)


def diagnostics(path):
    with closing(sqlite3.connect(path / "eval4.sqlite3")) as db:
        assert db.execute("select stopped from short_policy").fetchall() == [(1,)]
        assert PRIVATE not in "\n".join(db.iterdump())
        return db.execute("select reason,gateway_code from short_stop").fetchall(), db.execute(
            "select status from attempts order by rowid"
        ).fetchall()


def response(text, **overrides):
    return NS(
        message_delta=None,
        response=NS(
            **(
                dict(
                    usage=NS(input_tokens=10, output_tokens=1, cached_tokens=0),
                    content=text,
                    tool_calls=(),
                    finish_reason="stop",
                )
                | overrides
            )
        ),
    )


def hook(monkeypatch, stream):
    monkeypatch.setattr(gw, "build_gateway", lambda *a, **k: (NS(stream=stream), "dummy"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault,reason,code",
    [
        ("cancel", "cancelled", None),
        ("hang", "stream_timeout", None),
        ("error", "stream", None),
        ("rate", "stream", "MODEL_RATE_LIMITED"),
        ("missing", "no_final", None),
        ("length", "output_limit", None),
        ("limit", "output_limit", "MODEL_BAD_RESPONSE"),
        ("blank", "empty", None),
        ("tool", "tool_call", None),
        ("usage", "missing_usage", None),
        ("mismatch", "delta_mismatch", None),
        ("cap", "usage_limit", None),
        ("settlement", "settlement", None),
        ("finish", "bad_finish", None),
    ],
)
async def test_short_stop_survives_restart_and_records_only_first_cause(
    tmp_path, monkeypatch, fault, reason, code
):
    calls = []

    async def stream(*_):
        calls.append(1)
        yield NS(message_delta="" if fault == "blank" else PRIVATE, response=None)
        if fault == "cancel":
            raise asyncio.CancelledError(PRIVATE)
        if fault == "hang":
            raise TimeoutError(PRIVATE)
        if fault == "rate":
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_RATE_LIMITED, message=PRIVATE)
        if fault == "limit":
            raise EmptyModelResponseError(output_limit_reached=True)
        if fault == "error":
            raise RuntimeError(PRIVATE)
        if fault == "missing":
            return
        yield response(
            PRIVATE,
            **{
                "length": dict(finish_reason="length"),
                "usage": dict(usage=None),
                "finish": dict(finish_reason=PRIVATE),
                "mismatch": dict(content="x"),
                "tool": dict(tool_calls=[PRIVATE]),
                "cap": dict(usage=NS(output_tokens=161, input_tokens=1)),
                "settlement": dict(usage=NS(output_tokens=0, input_tokens=10)),
            }.get(fault, {}),
        )

    hook(monkeypatch, stream)
    async with probe(tmp_path) as t:
        with short(tmp_path) as other:
            with pytest.raises(asyncio.CancelledError if fault == "cancel" else gw.MeteringFailure):
                await ask(t)
            with pytest.raises(gw.MeteringFailure):
                await ask(t, "new")
            other.stop_short(ShortStop.OTHER)
            with pytest.raises(ValueError):
                other.reserve("another", input_bytes=1, max_tokens=1)
    with pytest.raises(ValueError), short(tmp_path):
        pass
    assert calls == [1]
    assert diagnostics(tmp_path) == ([(reason, code)], [("RESERVED_OR_UNKNOWN",)])


@pytest.mark.asyncio
async def test_stop_does_not_strand_successful_inflight_or_allow_new_requests(
    tmp_path, monkeypatch
):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def stream(*_):
        calls.append(1)
        if len(calls) == 1:
            started.set()
            await release.wait()
            yield NS(message_delta=PRIVATE, response=None)
            yield response(PRIVATE)
        else:
            raise ConnectionError(PRIVATE)

    hook(monkeypatch, stream)
    async with probe(tmp_path) as t:
        first = asyncio.create_task(ask(t, "previous"))
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(gw.MeteringFailure):
            await ask(t)
        release.set()
        text, _ = await first
        assert text == PRIVATE
        with pytest.raises(gw.MeteringFailure):
            await ask(t, "new")
    assert calls == [1, 1]
    assert diagnostics(tmp_path) == (
        [("stream", None)],
        [("SETTLED_ESTIMATE",), ("RESERVED_OR_UNKNOWN",)],
    )


def test_untyped_stop_details_never_written(tmp_path):
    with short(tmp_path) as ledger:
        ledger.stop_short(PRIVATE, PRIVATE)
    assert diagnostics(tmp_path) == ([("other", None)], [])


def test_diagnostic_failure_cannot_roll_back_stop(tmp_path):
    with short(tmp_path) as ledger:
        with closing(sqlite3.connect(tmp_path / "eval4.sqlite3")) as db:
            db.execute("create table short_stop (bad_schema integer)")
        ledger.stop_short(ShortStop.TIMEOUT)
    with pytest.raises(ValueError), short(tmp_path):
        pass
