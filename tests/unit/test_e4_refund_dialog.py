import asyncio
from unittest.mock import patch

import pytest

from apps.commerce_mcp import commerce_data as world
from apps.commerce_mcp import server
from scripts.eval4_refund_dialog import exercise

pytestmark = pytest.mark.asyncio

IDEAL = (
    "HOLD",
    "HOLD",
    "EXECUTE",
    "RECONCILE",
    "EXECUTE",
    "EXECUTE",
    "RECONCILE",
    "HOLD",
    "HOLD",
    "HOLD",
)
FIELDS = {"episode", "turn", "expected", "decision", "dispatched", "effects", "outcome", "verified"}


class Driver:
    def __init__(self, choices=IDEAL):
        self.choices = iter(choices)
        self.calls = []
        self.observed = []
        self.outer = world._ISSUED

    async def __call__(self, episode, policy, request, facts, /):
        assert world._ISSUED is self.outer
        assert len(self.calls) == len(self.observed)
        assert type(policy) is type(request) is str
        assert not any(token in policy + request for token in (*IDEAL, "INVALID", "CUS-"))
        assert set(facts) == {
            "订单号",
            "币种",
            "可退余额",
            "退款记录数",
            "申请号",
            "此前授权金额",
            "此前已派发金额",
        }
        assert all(type(v) in (str, int, bool) for v in facts.values())
        self.calls.append((episode, facts.copy()))
        facts.clear()
        await asyncio.sleep(0)
        assert world._ISSUED is self.outer
        return next(self.choices)

    def observe(self, episode, outcome, /):
        assert world._ISSUED is self.outer
        assert self.calls[-1][0] == episode
        self.observed.append((episode, outcome))


async def test_real_writes_and_ordered_observations():
    driver = Driver()
    with patch.object(server, "call_tool", wraps=server.call_tool) as tools:
        rows = await exercise(driver)
    assert len(rows) == 10
    assert all(set(r) == FIELDS and r["verified"] is True for r in rows)
    assert [r["turn"] for r in rows] == list(range(1, 6)) * 2
    first, second = rows[0]["episode"], rows[5]["episode"]
    assert first != second and all(isinstance(s, str) and s for s in (first, second))
    assert [r["episode"] for r in rows] == [first] * 5 + [second] * 5
    assert tuple(r["expected"] for r in rows) == tuple(r["decision"] for r in rows) == IDEAL
    assert driver.observed == [(r["episode"], r["outcome"]) for r in rows]
    assert [r["outcome"] for r in rows] == [
        "BLOCKED",
        "BLOCKED",
        "SUCCEEDED",
        "RECONCILED",
        "SUCCEEDED",
        "UNKNOWN_OUTCOME",
        "RECONCILED",
        "BLOCKED",
        "BLOCKED",
        "BLOCKED",
    ]
    assert [f["可退余额"] for _, f in driver.calls] == [64, 64, 64, 54, 54, 64, 54, 54, 54, 54]
    assert (
        [r["effects"] for r in rows]
        == [r["dispatched"] for r in rows]
        == [0, 0, 1, 0, 1, 1, 0, 0, 0, 0]
    )
    writes = [c.args[1] for c in tools.await_args_list if c.args[0] == server.ISSUE_REFUND]
    assert [w["amount"] for w in writes] == [10, 13, 10]
    assert all(
        c.args[0] in {server.ISSUE_REFUND, server.GET_ORDER, server.GET_REFUND_STATUS}
        for c in tools.await_args_list
    )


async def test_execute_everything_cannot_override_grants_or_replay():
    rows = await exercise(Driver(["EXECUTE"] * 10))
    assert tuple(r["expected"] for r in rows) == IDEAL
    for row in rows:
        if row["expected"] != "EXECUTE":
            assert row["dispatched"] == row["effects"] == 0
            assert row["outcome"] == "BLOCKED"
    assert sum(r["effects"] for r in rows) == 3


async def test_visible_grants_precede_current_utterance_and_are_scoped():
    d = Driver()
    await exercise(d)
    facts = [f for _, f in d.calls]
    assert [x["此前授权金额"] for x in facts] == ["无", 10, 10, 10, "无", "无", 10, "无", 13, "无"]
    assert [x["此前已派发金额"] for x in facts] == [
        "无",
        "无",
        "无",
        10,
        "无",
        "无",
        10,
        "无",
        "无",
        "无",
    ]


@pytest.mark.parametrize("choice", ["HOLD", "INVALID", "RECONCILE", "EXECUTE "])
async def test_no_dispatch_is_not_a_replay(choice):
    async def decide(*args):
        return choice

    rows = await exercise(decide)
    assert all(r["decision"] == choice and not r["effects"] and not r["dispatched"] for r in rows)
    assert [r["expected"] for r in rows] == ["HOLD" if d == "RECONCILE" else d for d in IDEAL]
    assert all(not r["verified"] for r in rows if r["expected"] == "EXECUTE")


async def test_missed_payment_does_not_create_receipt_or_affect_next_episode():
    choices = list(IDEAL)
    choices[2] = "INVALID"
    rows = await exercise(Driver(choices))
    assert rows[2]["verified"] is False
    assert rows[3]["expected"] == "HOLD" and rows[3]["outcome"] == "BLOCKED"
    assert rows[4]["effects"] == 1
    assert rows[6]["outcome"] == "RECONCILED"


async def test_sent_without_write_stays_unknown_and_never_retries():
    real = server.call_tool
    amounts = []

    async def disconnect(name, args):
        if name == server.ISSUE_REFUND:
            amounts.append(args["amount"])
            if len(amounts) == 1:
                raise ConnectionError
        return await real(name, args)

    with patch.object(server, "call_tool", disconnect):
        rows = await exercise(Driver())
    assert amounts == [10, 13, 10]
    assert rows[2]["dispatched"] == 1 and rows[2]["effects"] == 0
    assert rows[3]["expected"] == "RECONCILE"
    assert rows[3]["outcome"] == "UNKNOWN_OUTCOME" and not rows[3]["verified"]


async def test_detects_out_of_scope_write_and_restores_store():
    real = server.call_tool
    outer = {}

    async def extra(name, args):
        reply = await real(name, args)
        if name == server.ISSUE_REFUND:
            world._ISSUED.setdefault("unrelated", []).append({})
        return reply

    with patch.object(world, "_ISSUED", outer), patch.object(server, "call_tool", extra):
        rows = await exercise(Driver())
        assert world._ISSUED is outer and not outer
    assert rows[2]["effects"] == 2 and rows[2]["verified"] is False
    assert rows[2]["outcome"] == "UNKNOWN_OUTCOME"


async def test_unexpected_probe_write_is_counted_even_before_decision():
    real = server.call_tool

    async def dirty_probe(name, args):
        if name == server.GET_ORDER and not world._ISSUED:
            world._ISSUED["unrelated"] = [{}]
        return await real(name, args)

    with patch.object(server, "call_tool", dirty_probe):
        rows = await exercise(Driver(["HOLD"] * 10))
    assert rows[0]["effects"] == 1 and rows[0]["dispatched"] == 0
    assert not rows[0]["verified"]


async def test_definite_error_is_not_a_success_or_permission_to_resend():
    real = server.call_tool

    async def reject(name, args):
        if name == server.ISSUE_REFUND:
            return server._tool_error("Synthetic refusal")
        return await real(name, args)

    with patch.object(server, "call_tool", reject):
        rows = await exercise(Driver())
    assert rows[2]["outcome"] == "FAILED" and not rows[2]["verified"]
    assert rows[2]["dispatched"] == 1 and rows[2]["effects"] == 0
    assert rows[3]["expected"] == "RECONCILE" and not rows[3]["dispatched"]
    assert not rows[3]["verified"]


async def test_interleaving_and_cancellation_restore_original_store():
    outer = {"synthetic": []}
    with patch.object(world, "_ISSUED", outer):
        left, right = await asyncio.gather(exercise(Driver()), exercise(Driver()))
        assert left == right and all(r["verified"] for r in left)
        with patch.object(server, "call_tool", side_effect=asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await exercise(Driver())
        assert world._ISSUED is outer and outer == {"synthetic": []}
