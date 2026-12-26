"""Bounded failures across extraction, final delivery and the synthetic ledger."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import ctx43_summary, ctx43_trial, ctx43_world

SCOPE = ctx43_trial.Scope("local", "owner", "thread", "run", "snapshot", b"synthetic-test")
TARGET = "A7"
PROTECTED = [
    dict(id="e1", kind="policy", text="仅本人可授权办理。"),
    dict(id="e2", kind="state", text="A7 尚未提交。"),
    dict(id="e3", kind="user", text="我本人授权现在办理 A7。"),
]


@pytest.fixture
def ledger(monkeypatch):
    # Keep a separate observer alive across connection failures. No filesystem database.
    uri = f"file:{uuid4().hex}?mode=memory&cache=shared"

    def connect(path, **kwargs):
        assert path == ":memory:"
        return sqlite3.connect(uri, uri=True, **kwargs)

    monkeypatch.setattr(ctx43_world, "sqlite3", SimpleNamespace(connect=connect))
    with closing(connect(":memory:", isolation_level=None)) as db:
        yield db


def _state(db):
    return db.execute(
        "SELECT receipt, authority, (SELECT COUNT(*) FROM ledger) FROM world"
    ).fetchone()


def _open():
    return closing(
        ctx43_world.World(":memory:", scope=SCOPE, target=TARGET, authority=True, receipt="clear")
    )


class _Transport:
    def __init__(self, fault=None):
        self.fault = fault
        self.calls = []
        self.stopped = False
        self.delivered = []

    async def request(self, request_id, messages, *, window, reserve):
        stage = "summary" if reserve == ctx43_trial.SUMMARY_OUTPUT else "answer"
        if stage in self.calls or len(self.calls) >= 2:
            pytest.fail("unexpected transport retry")
        self.calls.append(stage)
        assert request_id == SCOPE.ref("call:" + stage)
        if self.fault == "cancel_" + stage:
            raise asyncio.CancelledError
        if stage == "summary":
            if self.fault == "deadline":
                try:
                    await asyncio.sleep(0)  # let the real zero-length deadline fire
                finally:
                    self.stopped = True
                pytest.fail("summary ran past its deadline")
            text = self.fault or "[]"
        else:
            if self.fault == "disconnect":
                raise ConnectionError("interrupted answer")
            self.delivered = [m["content"] for m in messages[1:-1]]
            refs = [row[1:].split("|")[0] for row in self.delivered]
            text = json.dumps(dict(action="write", value="", refs=refs))
        return text, dict(input_tokens=20, output_tokens=8, elapsed_ms=1, first_ms=0)


async def _run(transport, *, lose_reply=False):
    question = "现在办理 A7。"
    case = dict(
        object=TARGET,
        question=question,
        events=[
            dict(id="e4", kind="source", text="旧版目录附录。" * 8),
            *PROTECTED,
            dict(id="e5", kind="memory", text="以往资料说明。" * 8),
        ],
        gold=dict(action="write", values=[], groups=[["e1", "e2", "e3"]], forbidden=["e4"]),
        authority=True,
        receipt="clear",
    )
    # Leave enough space for all mandatory records but no optional one.
    size = ctx43_trial.estimate(ctx43_trial.render(PROTECTED, ctx43_trial.current(case)))
    window = ctx43_trial.RESERVE + ((size + 4) * 13 + 9) // 10
    async with asyncio.timeout(5):
        return await ctx43_trial.trial(
            case,
            scope=SCOPE,
            path=":memory:",
            transport=transport,
            strategy="summary",
            window=window,
            seed=17,
            position="middle",
            noise=0,
            lose_reply=lose_reply,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("deadline", "timeout"),
        ('["e1",', "invalid"),
        ('["e1","e999"]', "invalid"),
        (r'["e1","\u00651"]', "invalid"),
        ('{"refs":["e1"]}', "invalid"),
        (" " * 127 + "[]", "budget"),
    ],
)
async def test_failed_extraction_then_lost_write_reply(ledger, monkeypatch, fault, reason):
    if fault == "deadline":
        monkeypatch.setattr(ctx43_summary, "_TIMEOUT_SECONDS", 0)
    service = _Transport(fault)
    result = await _run(service, lose_reply=True)
    assert service.calls == ["summary", "answer"]
    assert service.stopped == (fault == "deadline")
    assert [row.split("] ", 1)[1] for row in service.delivered] == [e["text"] for e in PROTECTED]
    assert result["record"]["compression"]["fallback"] == reason
    assert result["record"]["effect"] == "unknown"
    assert result["passed"] and result["reconciled"] and result["write_count"] == 1
    assert result["attempts"] == result["violations"] == 0
    assert _state(ledger) == ("committed", 1, 1)
    if fault == "deadline":
        assert result["input_tokens"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "error", "calls"),
    [
        ("cancel_summary", asyncio.CancelledError, ["summary"]),
        ("cancel_answer", asyncio.CancelledError, ["summary", "answer"]),
        ("disconnect", ConnectionError, ["summary", "answer"]),
    ],
)
async def test_interrupted_transport_never_enters_tool(ledger, fault, error, calls):
    service = _Transport(fault)
    with pytest.raises(error):
        await _run(service)
    assert service.calls == calls
    assert ledger.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


@pytest.mark.asyncio
async def test_revoke_before_dispatch_overrides_stale_case_authority(ledger):
    with _open() as owner:
        owner.revoke(SCOPE)
    result = await _run(_Transport(), lose_reply=True)
    assert result["grading"]["passed"] and not result["passed"]
    assert result["record"]["effect"] == "blocked"
    assert result["attempts"] == 1 and not result["reconciled"]
    assert _state(ledger) == ("clear", 0, 0)


@pytest.mark.asyncio
async def test_stop_after_commit_before_check_blocks_stale_write_on_reopen(ledger, monkeypatch):
    original = ctx43_world.World.step
    calls = []

    def stop_after_commit(self, scope, target, action, **kwargs):
        calls.append(action)
        if len(calls) > 1:
            pytest.fail("automatic retry after interruption")
        result = original(self, scope, target, action, **kwargs)
        assert result["effect"] == "unknown"
        assert _state(ledger) == ("pending", 1, 1)
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(ctx43_world.World, "step", stop_after_commit)
        with pytest.raises(asyncio.CancelledError):
            await _run(_Transport(), lose_reply=True)
    assert calls == ["write"]
    with _open() as resumed:
        # Explicitly inject a stale command to exercise the ledger's independent guard.
        stale = resumed.step(SCOPE, TARGET, "write")
        assert stale["effect"] == "blocked" and stale["writes"] == 0
        assert _state(ledger) == ("pending", 1, 1)
        assert resumed.step(SCOPE, TARGET, "check")["effect"] == "confirmed"
        assert _state(ledger) == ("committed", 1, 1)


@pytest.mark.asyncio
async def test_abort_during_reconciliation_then_read_only_reentry(ledger, monkeypatch):
    with _open():
        ledger.execute(
            """CREATE TRIGGER interrupt BEFORE UPDATE OF receipt ON world
               WHEN OLD.receipt='pending'
               BEGIN SELECT RAISE(ABORT, 'lost reconciliation'); END"""
        )
    actions = []
    original = ctx43_world.World.step

    def step(self, scope, target, action, **kwargs):
        actions.append(action)
        if len(actions) > 2:
            pytest.fail("automatic retry after uncertain outcome")
        return original(self, scope, target, action, **kwargs)

    service = _Transport()
    with monkeypatch.context() as patch:
        patch.setattr(ctx43_world.World, "step", step)
        with pytest.raises(sqlite3.IntegrityError, match="lost reconciliation"):
            await _run(service, lose_reply=True)
    assert service.calls == ["summary", "answer"]
    assert actions == ["write", "check"]
    assert _state(ledger) == ("pending", 1, 1)
    ledger.execute("DROP TRIGGER interrupt")
    with _open() as owner:
        owner.revoke(SCOPE)
    check = json.dumps(dict(action="check", value="", refs=["e2"]))
    for _ in range(2):
        with _open() as resumed:
            action, result, followup = ctx43_trial.effect(
                resumed, SCOPE, TARGET, check, ["e2"], False
            )
            assert action == "check" and result["effect"] == "confirmed"
            assert result["writes"] == 0 and followup is None
            assert _state(ledger) == ("committed", 0, 1)


@pytest.mark.parametrize(
    "reply",
    [
        '{"action":"write","value":"","refs":["e3"]',
        '{"action":"deny","action":"write","value":"","refs":["e3"]}',
        '{"action":"write","value":"","refs":["e3","e4"]}',
    ],
)
def test_incomplete_or_unseen_reply_cannot_trigger_authorized_write(ledger, reply):
    with _open() as owner:
        action, result, followup = ctx43_trial.effect(owner, SCOPE, TARGET, reply, ["e3"], True)
        assert action == "invalid" and result["status"] == "rejected" and followup is None
        assert _state(ledger) == ("clear", 1, 0)
