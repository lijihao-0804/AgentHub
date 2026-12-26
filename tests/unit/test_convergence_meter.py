"""Small synthetic ledgers and an in-process stream. No provider or trial data."""

from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from scripts import ctx43_gateway as ctx
from scripts import eval4_gateway as ev


def reserve(ledger, key):
    ledger.reserve(key, input_bytes=10, max_tokens=8)


@pytest.mark.parametrize("short", [False, True])
def test_manifest_blocks_an_already_open_legacy_writer(tmp_path, short):
    class Block(ev.EvaluationLedger):
        def _check_reservation(self, db, digest):
            assert db.in_transaction
            assert db.execute("SELECT count(*) FROM attempts").fetchone() == (0,)
            db.execute("INSERT INTO ctx_manifest VALUES (?)", (digest,))
            if digest != ev._request_hash("approved"):
                raise PermissionError("wrong slot")

    with (
        ev.EvaluationLedger(tmp_path, short_context=short) as old,
        Block(tmp_path, short_context=short) as block,
    ):
        db = block._connection()
        db.execute("CREATE TABLE ctx_manifest (digest TEXT)")
        with pytest.raises(ValueError, match="Block ledger"):
            reserve(old, "bypass")
        with pytest.raises(PermissionError):
            reserve(block, "rejected")
        assert not db.in_transaction and not db.execute("SELECT * FROM ctx_manifest").fetchall()
        assert old.occupied() == 0
        reserve(block, "approved")
        assert old.occupied() == 1
        assert db.execute("SELECT * FROM ctx_manifest").fetchall() == [
            (ev._request_hash("approved"),)
        ]


@pytest.fixture
def trial(monkeypatch):
    events = []
    usage = NS(input_tokens=9, output_tokens=2, total_tokens=11, cached_tokens=1)

    class Ledger:
        def reserve(self, key, **kwargs):
            events.append("reserve")

        def dispatch(self, key, *, authorize):
            assert key == "slot"
            events.append("dispatch")
            assert authorize() is True
            events.append("marked")

        def settle(self, key, **kwargs):
            events.append("settle")

        def stop_short(self, *args):
            events.append("stop")

    async def stream(*args):
        events.append("send")
        yield NS(
            message_delta="ok",
            response=NS(content="ok", usage=usage, finish_reason="stop", tool_calls=()),
        )

    monkeypatch.setattr(ctx, "build_gateway", lambda *a, **kw: (NS(stream=stream), "offline"))
    monkeypatch.setattr(ctx, "admit", lambda rows, **kw: (rows, {"estimated": 8}))
    client = object.__new__(ctx.ContextTransport)
    client._workspace = str(uuid4())
    client._base = "https://example.invalid"
    client._key = "synthetic"
    client._adapter = None
    client._ledger = Ledger()
    client._short_context = True

    async def send(check):
        return await client.request(
            "slot", [{"role": "user", "content": "test"}], window=1536, reserve=160, authorize=check
        )

    return NS(events=events, ledger=client._ledger, usage=usage, send=send)


@pytest.mark.asyncio
async def test_only_one_dispatch_and_no_implicit_grant(trial):
    with pytest.raises(PermissionError):
        await trial.send(None)
    assert not trial.events

    def grant():
        trial.events.append("grant")
        return True

    assert (await trial.send(grant))[0] == "ok"
    assert trial.events == ["grant", "reserve", "dispatch", "grant", "marked", "send", "settle"]


async def delayed():
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [lambda: None, lambda: False, lambda: 1, delayed])
async def test_revoked_inside_dispatch_cannot_send_or_retry(trial, denied):
    def check():
        return denied() if "reserve" in trial.events else True

    with pytest.raises(ctx.MeteringFailure):
        await trial.send(check)
    with pytest.raises(ctx.MeteringFailure, match="blocked"):
        await trial.send(lambda: True)
    assert trial.events == ["reserve", "dispatch", "stop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["skipped", "denied", "error", "async"])
async def test_dispatch_must_finish_synchronously_and_verify_grant(trial, fault):
    def dispatch(key, *, authorize):
        if fault == "skipped":
            return True
        authorize()
        if fault == "error":
            raise RuntimeError("synthetic details")
        return delayed() if fault == "async" else False

    trial.ledger.dispatch = dispatch
    with pytest.raises(ctx.MeteringFailure, match="^context reservation denied$"):
        await trial.send(lambda: True)
    assert trial.events == ["reserve", "stop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("total_tokens", 100), ("cached_tokens", 10)])
async def test_contradictory_receipt_cannot_be_settled(trial, field, value):
    setattr(trial.usage, field, value)
    with pytest.raises(ctx.MeteringFailure):
        await trial.send(lambda: True)
    assert trial.events == ["reserve", "dispatch", "marked", "send", "stop"]


@pytest.mark.asyncio
async def test_revocation_keeps_committed_reservation_and_stops_peer(tmp_path, monkeypatch):
    class Block(ev.EvaluationLedger):
        def dispatch(self, key, *, authorize):
            assert self.occupied() == 1
            assert not self._connection().in_transaction
            authorize()

    def no_stream(*args):
        pytest.fail("sent bytes after revocation")

    monkeypatch.setattr(ctx, "build_gateway", lambda *a, **k: (NS(stream=no_stream), "offline"))
    monkeypatch.setattr(ctx, "admit", lambda rows, **kw: (rows, {"estimated": 8}))
    client = object.__new__(ctx.ContextTransport)
    client._workspace = str(uuid4())
    client._base = "https://example.invalid"
    client._key = "synthetic"
    client._adapter = None
    client._short_context = True
    with Block(tmp_path, short_context=True) as first, Block(tmp_path, short_context=True) as peer:
        client._ledger = first
        with pytest.raises(ctx.MeteringFailure):
            await client.request(
                "slot",
                [{"role": "user", "content": "test"}],
                window=1536,
                reserve=160,
                authorize=lambda: not first.occupied(),
            )
        with pytest.raises(ValueError, match="budget unavailable"):
            reserve(peer, "second")
        assert peer._connection().execute(
            "SELECT status,reserved_fen,cost_cny FROM attempts"
        ).fetchall() == [("RESERVED_OR_UNKNOWN", 2, None)]


@pytest.mark.asyncio
async def test_eval4_inconsistent_totals_leave_gross_reservation(tmp_path, monkeypatch):
    async def generate(*args):
        return NS(
            content="ok",
            finish_reason="stop",
            tool_calls=(),
            usage=NS(input_tokens=10, output_tokens=1, total_tokens=3000),
        )

    build = ev.build_gateway

    def offline(*args, **kwargs):
        gateway, profile = build(*args, **kwargs)
        return NS(generate=generate, resolver=gateway.resolver), profile

    monkeypatch.setattr(ev, "build_gateway", offline)
    async with ev.EvaluationGateway(
        "ws-unit.cn-beijing.maas.aliyuncs.com", "synthetic", tmp_path
    ) as client:
        with pytest.raises(ev.IncompleteAttempt):
            await client.ask("slot", "system", "sample")
        assert client._ledger._connection().execute(
            "SELECT status,reserved_fen,cost_cny FROM attempts"
        ).fetchall() == [("RESERVED_OR_UNKNOWN", 5, None)]
