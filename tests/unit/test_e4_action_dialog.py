"""Synthetic gateways and two in-memory SQLite environments only."""

import json

import pytest

from scripts import eval4_action_dialog as lab
from scripts.eval4_gateway import IncompleteAttempt
from tests.unit.test_e4_education_dialog import SCRIPT
from tests.unit.test_e4_research_dialog import PLAN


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

    dialog = lab.ActionDialog(Recorder(map(_json, SCRIPT)), "x", "education", thinking=True)
    rows = await education.exercise(dialog)
    rows[0]["outcome"] = "SUCCEEDED"
    with pytest.raises(ValueError, match="mismatch"):
        dialog.finish(rows)
