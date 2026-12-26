"""Synthetic summary -> answer dispatch probes. No provider or persistent ledger."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import ctx43_gateway as gateway
from scripts import ctx43_summary as summary


class Ledger:
    def __init__(self, fault):
        self.fault = fault
        self.reserved = []
        self.settled = []
        self.sent = []
        self.started = asyncio.Event()

    def reserve(self, key, **kwargs):
        self.reserved.append(key)
        if self.fault == "reserve":
            raise ValueError("ledger limit")
        if self.fault == "denied":
            return False

    def settle(self, key, **kwargs):
        self.settled.append(key)
        if self.fault == "settle":
            raise ValueError("over budget")
        if self.fault == "settle_timeout":
            raise TimeoutError
        if self.fault == "rejected":
            return False

    async def stream(self, ctx, profile, request):
        self.sent.append(profile)
        self.started.set()
        yield SimpleNamespace(message_delta="[]", response=None)
        if self.fault == "interrupt":
            raise TimeoutError
        if self.fault == "hang":
            await asyncio.Event().wait()
        if self.fault == "partial":
            return
        usage = SimpleNamespace(
            input_tokens=20, output_tokens=129 if self.fault == "over" else 2, cached_tokens=0
        )
        response = SimpleNamespace(
            content="[]",
            finish_reason="stop",
            tool_calls=(),
            usage=None if self.fault == "missing" else usage,
        )
        yield SimpleNamespace(message_delta=None, response=response)


def _transport(monkeypatch, ledger):
    obj = object.__new__(gateway.ContextTransport)
    obj._ledger = ledger
    obj._workspace = str(uuid4())
    obj._base = "https://example.invalid"
    obj._key = "synthetic"
    obj._adapter = None
    monkeypatch.setattr(gateway, "build_gateway", lambda *a, **kw: (ledger, "fake"))
    monkeypatch.setattr(gateway, "admit", lambda rows, **kw: (rows, {"estimated": 20}))
    return obj


async def _run(obj, strategy="summary"):
    async def generate(messages):
        text, _ = await obj.request("summary", messages, window=2048, reserve=128)
        return text

    _, reason = await summary.summarize(
        [{"id": f"e{i}", "kind": "source", "text": "样例"} for i in range(1, 5)],
        strategy=strategy,
        question="颜色？",
        target="T",
        fits=lambda rows: len(rows) <= 2,
        generate=generate,
    )
    await obj.request("answer", [{"role": "user", "content": "颜色？"}], window=2048, reserve=128)
    return reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "calls", "settles"),
    [
        ("reserve", 0, 0),
        ("denied", 0, 0),
        ("settle", 1, 1),
        ("settle_timeout", 1, 1),
        ("rejected", 1, 1),
        ("interrupt", 1, 0),
        ("partial", 1, 0),
        ("missing", 1, 0),
        ("over", 1, 0),
        ("hang", 1, 0),
    ],
)
async def test_meter_failure_blocks_even_a_caught_error(monkeypatch, fault, calls, settles):
    ledger = Ledger(fault)
    obj = _transport(monkeypatch, ledger)
    if fault == "hang":
        monkeypatch.setattr(summary, "_TIMEOUT_SECONDS", 0.02)
    with pytest.raises(summary.SummaryHardFailure):
        await _run(obj, "hybrid")
    ledger.fault = None
    for transport in (obj, _transport(monkeypatch, ledger)):
        with pytest.raises(summary.SummaryHardFailure):
            await _run(transport)
    assert ledger.reserved == ["summary"]
    assert len(ledger.sent) == calls
    assert ledger.settled == ["summary"] * settles


@pytest.mark.asyncio
async def test_external_cancel_stays_cancelled_and_blocks_reuse(monkeypatch):
    ledger = Ledger("hang")
    obj = _transport(monkeypatch, ledger)
    task = asyncio.create_task(_run(obj))
    await asyncio.wait_for(ledger.started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(summary.SummaryHardFailure):
        await _run(obj)
    assert ledger.reserved == ["summary"] and not ledger.settled


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["budget", "local_timeout", "ok", "unexpected", "unclassified"])
async def test_safe_fallback_is_distinct_from_meter_failure(monkeypatch, fault):
    ledger = Ledger(None)
    obj = _transport(monkeypatch, ledger)
    if fault == "budget":

        def admit(rows, **kwargs):
            if len(rows) > 1:
                raise ValueError("summary input too large")
            return rows, {"estimated": 20}

        monkeypatch.setattr(gateway, "admit", admit)
    if fault in {"local_timeout", "unexpected", "unclassified"}:
        request = obj.request

        async def local(key, *args, **kwargs):
            if key == "summary":
                if fault == "unexpected":
                    raise ValueError("not a budget error")
                if fault == "unclassified":
                    raise TimeoutError
                await asyncio.Event().wait()
            return await request(key, *args, **kwargs)

        monkeypatch.setattr(obj, "request", local)
        monkeypatch.setattr(summary, "_TIMEOUT_SECONDS", 0.02)
    if fault in {"unexpected", "unclassified"}:
        with pytest.raises(ValueError if fault == "unexpected" else summary.SummaryHardFailure):
            await _run(obj)
        assert not ledger.reserved
        return
    assert await _run(obj) == {"ok": None, "local_timeout": "timeout", "budget": "budget"}[fault]
    assert (
        ledger.reserved
        == ledger.settled
        == (["summary", "answer"] if fault == "ok" else ["answer"])
    )
