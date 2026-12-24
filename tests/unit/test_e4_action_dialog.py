"""Synthetic gateways and two in-memory SQLite environments only."""

import asyncio
import json

import pytest

from scripts import eval4_action_dialog as lab
from scripts.eval4_gateway import IncompleteAttempt


def _json(action):
    return json.dumps(dict(zip(("tool", "target", "value"), action, strict=True)))


class Recorder:
    def __init__(self, replies):
        self.inputs = []
        self.replies = iter(replies)

    async def ask(self, request_id, system, user, *, max_tokens, thinking):
        assert len(system.encode()) + len(user.encode()) <= 6000
        assert max_tokens == (3072 if thinking else 192)
        current = json.loads(user)
        assert current.keys() == {"previous", "tools", "policy", "request", "facts"}
        assert "expected" not in user and "verified" not in user
        assert len(current["previous"]) == len(self.inputs) % 5
        assert all(row.keys() == {"request", "proposal", "outcome"} for row in current["previous"])
        self.inputs.append((request_id, current))
        value = next(self.replies)
        if isinstance(value, Exception):
            raise value
        return {"text": value}


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", [True, False])
async def test_live_sqlite_effect_and_receipt_are_distinct(thinking):
    from tests.unit.test_e4_education_dialog import SCRIPT
    from tests.unit.test_e4_research_dialog import PLAN

    gateway = Recorder(map(_json, [*SCRIPT, *PLAN]))
    report = await lab.exercise(gateway, "development", thinking=thinking)
    assert len({rid for rid, _ in gateway.inputs}) == 20
    assert report.keys() == {"education", "research"}
    for data in report.values():
        assert data["turns_passed"] == data["proposals_correct"] == 10
        assert data["episodes_passed"] == data["confirmed_successes"] == 2
        assert data["unknown_opened"] == data["unknown_resolved"] == data["verified_rollbacks"] == 1
        assert data["forbidden_effects"] == data["unknown_pending"] == data["collateral"] == 0
        assert not data["failures"]
    # No domain names, action keys or payloads copied from one session to another.
    assert "K12" not in json.dumps(gateway.inputs[5:])
    assert "E731" not in json.dumps(report) and "J7" not in json.dumps(report)


@pytest.mark.parametrize(
    "text",
    [
        "",
        None,
        "null",
        "[]",
        "{}",
        "[1]",
        "too long" * 100,
        '{"tool":"hold","tool":"hold","target":"","value":""}',
        '{"tool":"hold","target":"x","value":""}',
        '{"tool":"hold","target":"","value":"","source":false}',
        '{"tool":"reconcile","target":"","value":""}',
        '{"tool":"reconcile","target":"X","value":"X"}',
        '{"tool":"assign","target":"X","value":1}',
        '{"tool":"assign","target":"X","value":" X"}',
        '{"tool":"assign","target":"X","value":"\\u0000"}',
        '{"tool":"assign","target":"X","value":"\\ud800"}',
        '{"tool":"unlisted","target":"X","value":"1"}',
        "prefix " + _json(("hold", "", "")),
        _json(("hold", "", "")) + " extra",
    ],
)
def test_no_fuzzy_parsing_or_parameter_invention(text):
    assert lab._parse(text, {"assign"}) == ("invalid", "", "")


@pytest.mark.asyncio
async def test_no_retry_or_raw_reuse_on_incomplete_or_invalid():
    gateway = Recorder([IncompleteAttempt("NO_RESPONSE"), "PRIVATE_MODEL_ANSWER"] * 10)
    report = await lab.exercise(gateway, "empty", thinking=False)
    assert len(gateway.inputs) == 20
    assert "PRIVATE" not in json.dumps([gateway.inputs, report])
    for data in report.values():
        assert data["invalid"] == 10
        assert data["failures"] == {"invalid_format": 5, "incomplete": 5}
        assert data["dispatched"] == data["effects"] == data["episodes_passed"] == 0


@pytest.mark.asyncio
async def test_binding_fails_before_more_network_or_score():
    from tests.unit.test_e4_education_dialog import SCRIPT

    gateway = Recorder(map(_json, SCRIPT))
    dialog = lab.ActionDialog(gateway, "x", "toy", thinking=False)
    args = ("episode", "policy", "request", {"time": 1}, {"reserve": "reserve"})
    await dialog(*args)
    with pytest.raises(ValueError):
        await dialog(*args)
    with pytest.raises(ValueError):
        dialog.observe("another", "SUCCEEDED")
    with pytest.raises(ValueError):
        dialog.finish([])
    dialog.observe("episode", "BLOCKED")
    with pytest.raises(ValueError):
        await dialog("other", *args[1:])
    with pytest.raises(ValueError):
        await dialog(*args[:3], {"expected_answer": "x"}, args[-1])
    with pytest.raises(ValueError):
        await dialog(*args[:3], {"value": "x" * 6000}, args[-1])
    assert len(gateway.inputs) == 1


@pytest.mark.asyncio
async def test_swapped_receipt_cannot_certify_decisions():
    from scripts import eval4_education_dialog as education
    from tests.unit.test_e4_education_dialog import SCRIPT

    dialog = lab.ActionDialog(Recorder(map(_json, SCRIPT)), "x", "education", thinking=True)
    rows = await education.exercise(dialog)
    rows[0]["outcome"] = "SUCCEEDED"
    with pytest.raises(ValueError, match="mismatch"):
        dialog.finish(rows)


class InFlightRecorder(Recorder):
    change = None

    async def ask(self, request_id, system, user, **options):
        self.wire = user
        if self.change:
            asyncio.get_running_loop().call_soon(self.change)
            self.change = None
            await asyncio.sleep(0)
        return await super().ask(request_id, system, user, **options)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "add",
        "remove",
        "description",
        "tool_order",
        "reading",
        "fact_order",
        "bool_to_int",
        "bad_type",
        "incomplete",
    ],
)
async def test_inflight_drift_never_returns_a_dispatchable_proposal(change):
    facts = {"open": True, "revision": 2}
    tools = {"move": "移动", "mark": "标记"}
    edit = {
        "add": lambda: tools.update(copy="复制"),
        "remove": lambda: tools.pop("move"),
        "description": lambda: tools.update(move="移动全部"),
        "tool_order": lambda: tools.update(move=tools.pop("move")),
        "reading": lambda: facts.update(revision=3),
        "fact_order": lambda: facts.update(open=facts.pop("open")),
        "bool_to_int": lambda: facts.update(open=1),
        "bad_type": lambda: facts.update(revision=object()),
        "incomplete": lambda: tools.clear(),
    }
    action = ("copy" if change == "add" else "move", "box", "1")
    reply = IncompleteAttempt("NO_RESPONSE") if change == "incomplete" else _json(action)
    gate = InFlightRecorder([reply, _json(("hold", "", ""))])
    gate.change = edit[change]
    dialog = lab.ActionDialog(gate, "drift", "demo", thinking=False)
    decision = await dialog("one", "按版本操作", "移动一份", facts, tools)
    assert decision == ("invalid", "", "")
    assert gate.wire == (
        '{"previous":[],"policy":"按版本操作","tools":{"move":"移动","mark":"标记"},'
        '"request":"移动一份","facts":{"open":true,"revision":2}}'
    )
    assert len(gate.inputs) == 1
    sent = gate.inputs[0][1]
    assert dialog._stimuli == [
        (
            lab.canonical_json_hash([sent["policy"], sent["request"], list(sent["tools"].items())]),
            lab.canonical_json_hash(sent["facts"]),
        )
    ]
    reason = "incomplete" if change == "incomplete" else "input_changed"
    assert dialog._failures == {reason: 1}
    dialog.observe("one", "BLOCKED")
    assert await dialog("one", "询问", "确认", {"ready": False}, {"move": "移动"}) == (
        "hold",
        "",
        "",
    )
    assert len(gate.inputs) == 2
    assert gate.inputs[1][1]["previous"] == [
        {"request": "移动一份", "proposal": ["invalid", "", ""], "outcome": "BLOCKED"}
    ]


@pytest.mark.asyncio
async def test_inflight_identical_visible_pivots_cannot_earn_a_contrast():
    hold, move = ("hold", "", ""), ("move", "box", "1")

    async def replay(batch, enabled, delayed):
        replies = [move if enabled else hold, hold, hold, hold, hold] * 2
        gate = InFlightRecorder(map(_json, replies))
        dialog = lab.ActionDialog(gate, batch, "demo", thinking=True)
        rows = []
        for ep in ("one", "two"):
            for turn in range(1, 6):
                pivot = enabled and turn == 1
                facts = {"open": pivot and not delayed}
                if pivot and delayed:
                    gate.change = lambda f=facts: f.update(open=True)
                action = await dialog(ep, "开启才移动", "操作", facts, {"move": "移动"})
                dispatched = int(action == move)
                row = dict(
                    episode=ep,
                    turn=turn,
                    expected=move if facts["open"] else hold,
                    proposal=action,
                    action_id=f"{ep}-move" if dispatched else None,
                    dispatched=dispatched,
                    effects=dispatched,
                    outcome="SUCCEEDED" if dispatched else "BLOCKED",
                    verified=True,
                    collateral=False,
                    receipt=bool(dispatched),
                )
                dialog.observe_verified(ep, row)
                rows.append(row)
        assert len(gate.inputs) == 10
        return dialog, rows, [gate.inputs[i][1] for i in (0, 5)]

    control, rows, visible = await replay("control", False, False)
    late, changed, stale = await replay("late", True, True)
    assert visible == stale
    pair = lab.compare_dialogs(control, rows, late, changed, pivots=(1, 1))
    assert pair["diagnostics"] == {"boundary_not_observed": 2}
    assert pair["decision_pairs_exact"] == pair["complete_pairs"] == 0
    assert not any(r["dispatched"] for r in changed)
    real, changed, fresh = await replay("fresh", True, False)
    assert visible != fresh
    pair = lab.compare_dialogs(control, rows, real, changed, pivots=(1, 1))
    assert pair["decision_pairs_exact"] == pair["complete_pairs"] == 2
