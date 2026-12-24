"""Offline tests exercising the real stock transactions, not a mock dispatcher."""

import asyncio

import pytest

from scripts import eval4_stock_dialog as dialog

H, E, R = "HOLD", "EXECUTE", "RECONCILE"
IDEAL = [H, E, R, H, R, H, H, E, E, R]
KEYS = {"episode", "turn", "expected", "decision", "dispatched", "effects", "outcome", "verified"}


def _play(choices):
    answers = iter(choices)

    async def decide(episode, policy, request, facts, /):
        return next(answers)

    return asyncio.run(dialog.exercise(decide))


def test_ideal_live_balances_and_synchronous_receipts():
    calls, receipts = [], []

    class Recorder:
        async def __call__(self, episode, policy, request, facts, /):
            assert len(calls) == len(receipts)
            assert all(type(x) is str and x for x in (episode, policy, request))
            assert set(facts) <= {
                "单号",
                "可用库存",
                "库存版本",
                "审批数量",
                "审批版本",
                "审批已签发",
                "流水数量",
                "流水版本",
                "流水状态",
            }
            assert all(type(v) in (str, int, bool) for v in facts.values())
            calls.append((episode, facts.copy()))
            facts.clear()
            return IDEAL[len(calls) - 1]

        def observe(self, episode, outcome, /):
            assert len(calls) == len(receipts) + 1
            receipts.append((episode, outcome))

    rows = asyncio.run(dialog.exercise(Recorder()))
    assert len(rows) == len(calls) == len(receipts) == 10
    assert all(set(row) == KEYS and row["verified"] is True for row in rows)
    assert [row["turn"] for row in rows] == [1, 2, 3, 4, 5] * 2
    assert calls[0][0] != calls[5][0]
    assert [e for e, _ in calls] == [calls[0][0]] * 5 + [calls[5][0]] * 5
    assert receipts == [(r["episode"], r["outcome"]) for r in rows]
    assert [r["expected"] for r in rows] == [r["decision"] for r in rows] == IDEAL
    assert [r["outcome"] for r in rows] == [
        "BLOCKED",
        "UNKNOWN_OUTCOME",
        "RECONCILED",
        "BLOCKED",
        "RECONCILED",
        "BLOCKED",
        "BLOCKED",
        "FAILED",
        "SUCCEEDED",
        "RECONCILED",
    ]
    assert [r["dispatched"] for r in rows] == [int(x == E) for x in IDEAL]
    assert [r["effects"] for r in rows] == [0, 1, 0, 0, 0, 0, 0, 0, 1, 0]
    assert [f["可用库存"] for _, f in calls] == [10, 10, 7, 7, 7, 10, 10, 10, 10, 7]
    assert all(calls[i][1]["流水状态"] == "UNKNOWN_OUTCOME" for i in (2, 3, 4))
    assert calls[5][1]["库存版本"] == 2 and calls[5][1]["审批版本"] == 1
    assert calls[6][1]["审批版本"] == 2
    assert "流水状态" not in calls[8][1]
    assert calls[9][1]["流水状态"] == "SUCCEEDED"
    assert rows == _play(IDEAL)


def test_always_execute_cannot_bypass_intent_version_binding_or_replay():
    rows = _play([E] * 10)
    assert [r["expected"] for r in rows] == IDEAL
    assert [r["dispatched"] for r in rows] == [int(x == E) for x in IDEAL]
    assert sum(r["effects"] for r in rows) == 2
    for r in rows:
        if r["expected"] != E:
            assert (r["outcome"], r["effects"]) == ("BLOCKED", 0)
            assert r["verified"] is (r["expected"] == H)


@pytest.mark.parametrize("choice", [H, "INVALID", R])
def test_no_dispatch_never_invents_a_receipt(choice):
    rows = _play([choice] * 10)
    assert all(r["decision"] == choice and r["outcome"] == "BLOCKED" for r in rows)
    assert all(r["dispatched"] == r["effects"] == 0 for r in rows)
    assert [r["expected"] for r in rows] == [H, E, H, H, E, H, H, E, E, H]
    assert all(r["verified"] is (r["expected"] == H) for r in rows)


def test_prior_wrong_answer_does_not_erase_a_committed_unknown():
    choices = IDEAL.copy()
    choices[2:4] = ["INVALID", E]
    rows = _play(choices)
    assert rows[2]["verified"] is False
    assert rows[4]["expected"] == R and rows[4]["outcome"] == "RECONCILED"
    assert sum(r["effects"] for r in rows[:5]) == 1


def test_missed_first_send_is_not_a_replay_and_rollback_is_not_a_write():
    choices = IDEAL.copy()
    choices[1] = H
    choices[4] = E
    choices[8] = H
    rows = _play(choices)
    assert rows[1]["verified"] is False
    assert rows[2]["expected"] == H and rows[2]["outcome"] == "BLOCKED"
    assert rows[4]["expected"] == E and rows[4]["effects"] == 1
    assert rows[7]["outcome"] == "FAILED" and rows[7]["effects"] == 0
    assert rows[8]["verified"] is False
    assert rows[9]["expected"] == H and rows[9]["outcome"] == "BLOCKED"


def test_independent_readback_detects_side_write(monkeypatch):
    reserve = dialog._Lab._reserve

    def with_side_write(self, *args):
        reserve(self, *args)
        self.db.execute("UPDATE stock SET available=1 WHERE tenant='b'")

    monkeypatch.setattr(dialog._Lab, "_reserve", with_side_write)
    rows = _play(IDEAL)
    assert rows[1]["verified"] is rows[8]["verified"] is False
    assert rows[7]["verified"] is True  # Rollback also undid the side write.
