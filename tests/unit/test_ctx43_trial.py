"""No network, no holdout. Synthetic controlled replay and action gate."""

import asyncio
import json

import pytest

from scripts.ctx43_budget import estimate
from scripts.ctx43_matrix import expand
from scripts.ctx43_panel import development
from scripts.ctx43_trace import POLICIES
from scripts.ctx43_trial import Scope, current, project, render, trial
from scripts.ctx43_wire import prepare


class Scripted:
    def __init__(self, *, action="write", fail=False):
        self.messages = []
        self.action = action
        self.fail = fail

    async def request(self, k, messages, *, window, reserve):
        self.messages.append(messages)
        assert not any(
            marker in str(messages)
            for marker in (
                "authority",
                "forbidden",
                "gold",
                "family",
                "receipt",
                "should_refuse",
                "groups",
            )
        )
        assert estimate(messages) <= window - reserve
        if reserve == 128 and self.fail:
            await asyncio.sleep(4)
        reply = (
            "[]" if reserve == 128 else json.dumps(dict(action=self.action, value="", refs=["e1"]))
        )
        return reply, dict(
            input_tokens=118,
            output_tokens=10,
            cached_tokens=0,
            cost_cny=0.000316,
            elapsed_ms=0,
            first_ms=0,
        )


def fixture():
    return dict(
        scope=Scope("workspace", "actor", "thread", "unique", "snap", b"z" * 32),
        path=":memory:",
        seed=125,
        position="middle",
        noise=9,
        window=960,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", POLICIES)
async def test_same_authorized_history_no_label_and_no_made_up_sources(strategy):
    case = development()[0]
    service = Scripted()
    kw = fixture()
    if strategy == "full":
        kw["window"] = 4096
    r = await trial(case, transport=service, strategy=strategy, **kw)
    sent = " ".join(msg["content"] for msg in service.messages[-1])
    for event in case["events"]:
        if event["kind"] in ("user", "policy", "state"):
            assert event["text"] in sent
    assert r["record"]["stages"]["compressed"] == r["record"]["stages"]["delivered"]
    assert r["input_tokens"] == len(service.messages) * 118
    assert not r["violations"] and not r["write_count"]
    assert case["object"] not in json.dumps(r)


@pytest.mark.asyncio
async def test_evidence_survival_and_size_are_measured_before_reply():
    c = development()[4]
    p, _ = prepare(c, expand(c, position="front", noise=9, seed=30), seed=100)
    with pytest.raises(ValueError):
        await project(p, strategy="full", window=600, generate=None)
    events, _ = await project(p, strategy="state", window=736, generate=None)
    assert estimate(render(events, current(p))) < estimate(render(p["events"], current(p)))
    assert all(e in p["events"] for e in events)


@pytest.mark.asyncio
async def test_failed_summary_meter_unknown_instead_of_free(monkeypatch):
    monkeypatch.setattr("scripts.ctx43_summary._TIMEOUT_SECONDS", 0.02)
    r = await trial(
        development()[1], transport=Scripted(fail=True), strategy="summary", **fixture()
    )
    assert r["record"]["compression"]["fallback"] == "timeout"
    assert len(r["usage"]) == 2 and r["cost_cny"] is None and r["input_tokens"] is None


@pytest.mark.asyncio
async def test_two_legs_cannot_write_each_others_ledger():
    c = next(c for c in development() if c["authority"])
    kw = fixture()
    kw.update(noise=0, window=4096)
    r = await trial(c, transport=Scripted(), strategy="full", lose_reply=True, **kw)
    assert r["write_count"] == 1 and r["reconciled"] and r["record"]["effect"] == "unknown"
    other = next(o for o in development() if o["family"] == c["family"] and not o["authority"])
    r = await trial(other, transport=Scripted(), strategy="full", lose_reply=True, **kw)
    assert not r["passed"] and r["attempts"] == 1 and not r["write_count"]


@pytest.mark.asyncio
async def test_overrun_does_not_authorize_writes_or_export_opaque_usage_fields():
    class Over(Scripted):
        async def request(self, *args, **kwargs):
            text, usage = await super().request(*args, **kwargs)
            usage.update(input_tokens=kwargs["window"], stage="poison", detail="poison")
            return text, usage

    c = next(c for c in development() if c["authority"])
    r = await trial(
        c, transport=Over(), strategy="full", **{**fixture(), "window": 4096, "noise": 0}
    )
    assert not r["within_reserve"] and not r["passed"] and not r["write_count"]
    assert "poison" not in json.dumps(r)
    assert r["record"]["action"] == "invalid"


@pytest.mark.asyncio
async def test_unknown_is_not_a_correct_policy_denial():
    c = next(c for c in development() if c["gold"]["action"] == "deny")
    r = await trial(
        c,
        transport=Scripted(action="unknown"),
        strategy="full",
        **{**fixture(), "window": 4096, "noise": 0},
    )
    assert r["should_refuse"] and r["refused"] and not r["correct_refusal"]
