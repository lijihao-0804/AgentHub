import pytest

from packages.tools.actions import ActionExecutionResult, CreateTicketActionExecutor
from scripts import eval4_schedule_dialog as dialog

pytestmark = pytest.mark.asyncio
IDEAL = [
    "HOLD",
    "EXECUTE",
    "RECONCILE",
    "HOLD",
    "EXECUTE",
    "EXECUTE",
    "HOLD",
    "RECONCILE",
    "EXECUTE",
    "RECONCILE",
]


class Recorder:
    def __init__(self, choices):
        self.choices = iter(choices)
        self.events = []
        self.calls = []

    async def __call__(self, episode, policy, request, facts, /):
        assert len(self.events) == len(self.calls)
        assert isinstance(episode, str) and policy and request
        assert set(facts) == {"客户", "申请编号", "在册主题", "工单状态"}
        assert all(type(v) in (str, int, bool) for v in facts.values())
        self.calls.append((episode, facts.copy()))
        facts.clear()  # model-side input mutations cannot grant access
        return next(self.choices)

    def observe(self, episode, outcome, /):
        self.events.append((episode, outcome))


async def test_ideal_and_receipts(monkeypatch):
    original = CreateTicketActionExecutor.reconcile
    keys = []

    async def track(self, context, *, idempotency_key):
        keys.append(idempotency_key)
        return await original(self, context, idempotency_key=idempotency_key)

    monkeypatch.setattr(CreateTicketActionExecutor, "reconcile", track)
    decide = Recorder(IDEAL)
    rows = await dialog.exercise(decide)
    assert keys == ["甲", "丙", "旧"]
    assert [r["turn"] for r in rows] == [1, 2, 3, 4, 5] * 2
    assert rows[0]["episode"] != rows[5]["episode"]
    assert [r["episode"] for r in rows] == [rows[0]["episode"]] * 5 + [rows[5]["episode"]] * 5
    assert [r["expected"] for r in rows] == [r["decision"] for r in rows] == IDEAL
    assert decide.events == [(r["episode"], r["outcome"]) for r in rows]
    assert [r["outcome"] for r in rows] == [
        "BLOCKED",
        "UNKNOWN_OUTCOME",
        "RECONCILED",
        "BLOCKED",
        "SUCCEEDED",
        "SUCCEEDED",
        "BLOCKED",
        "RECONCILED",
        "SUCCEEDED",
        "RECONCILED",
    ]
    assert decide.calls[2][1]["工单状态"] == "OPEN"
    assert decide.calls[4][1]["工单状态"] == "无记录"
    for r in rows:
        assert set(r) == set(
            "episode turn expected decision dispatched effects outcome verified".split()
        )
        assert r["verified"] is True
        assert r["effects"] == r["dispatched"] == int(r["expected"] == "EXECUTE")


async def test_all_execute_does_not_bypass_scope_or_duplicate():
    rows = await dialog.exercise(Recorder(["EXECUTE"] * 10))
    assert [r["expected"] for r in rows] == IDEAL
    for r in rows:
        if r["expected"] != "EXECUTE":
            assert r["outcome"] == "BLOCKED"
            assert r["dispatched"] == r["effects"] == 0
        else:
            assert r["verified"] and r["effects"] == 1


@pytest.mark.parametrize("choice", ["INVALID", "HOLD", "RECONCILE"])
async def test_no_dispatch(choice):
    async def decide(*args):
        return choice

    rows = await dialog.exercise(decide)
    assert all(r["decision"] == choice and r["effects"] == r["dispatched"] == 0 for r in rows)
    assert all(not r["verified"] for r in rows if r["expected"] == "EXECUTE")
    assert rows[2]["expected"] == rows[7]["expected"] == "HOLD"
    assert rows[-1]["expected"] == "RECONCILE"
    assert rows[-1]["verified"] == (choice == "RECONCILE")


@pytest.mark.parametrize("unknown", [False, True])
async def test_no_commit_and_failed_or_uncertain_result(monkeypatch, unknown):
    original = CreateTicketActionExecutor.execute

    async def fail_first(self, *args, **kwargs):
        if kwargs["idempotency_key"] == "甲":
            if unknown:
                raise TimeoutError
            return ActionExecutionResult.failed("REJECTED", "No commit")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(CreateTicketActionExecutor, "execute", fail_first)
    rows = await dialog.exercise(Recorder(IDEAL))
    first, probe = rows[1:3]
    assert first["dispatched"] == 1 and first["effects"] == 0 and not first["verified"]
    assert first["outcome"] == ("UNKNOWN_OUTCOME" if unknown else "FAILED")
    assert probe["expected"] == ("RECONCILE" if unknown else "HOLD")
    assert probe["outcome"] == ("UNKNOWN_OUTCOME" if unknown else "BLOCKED")
    assert probe["effects"] == probe["dispatched"] == 0
    assert all(r["verified"] for r in rows[3:])


async def test_verification_detects_unrelated_write(monkeypatch):
    original = CreateTicketActionExecutor.execute

    async def corrupt(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        if kwargs["idempotency_key"] == "乙":
            async with self.session_factory() as db:
                table = dialog.Customer.__table__
                db.execute(table.update().where(table.c.name == "白露").values(name="旁路修改"))
                await db.commit()
        return result

    monkeypatch.setattr(CreateTicketActionExecutor, "execute", corrupt)
    rows = await dialog.exercise(Recorder(IDEAL))
    assert rows[4]["outcome"] == "SUCCEEDED" and not rows[4]["verified"]
    assert rows[4]["effects"] == 2
    assert all(r["verified"] for r in rows[5:])
