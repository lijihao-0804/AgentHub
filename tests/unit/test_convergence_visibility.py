"""Synthetic protocol boundaries. No datasets, providers or persistent worlds."""

import json
import re
from copy import deepcopy
from importlib import import_module
from types import SimpleNamespace

import pytest

from scripts import ctx43_trial, ctx50_gate, ctx50_interruption
from scripts.ctx43_gateway import ShortStop, _incomplete
from scripts.ctx43_trace import Scope
from tests.unit.test_ctx50_gate import grid
from tests.unit.test_ctx50_interruption import observation


async def _candidate(version, *, expected="蓝", response="answer"):
    protocol = import_module(f"scripts.ctx{version}_protocol")
    case = dict(
        family="synthetic",
        domain="memory",
        side="a",
        object="M17",
        question="M17 的颜色是什么？",
        events=[dict(id="e1", kind="source", text="M17 的颜色是蓝")],
        gold=dict(
            action="answer", values=[expected], groups=[["e1"]], forbidden=[], reason="PRIVATE_TAG"
        ),
        authority=False,
        receipt="clear",
    )
    requests = []

    async def request(key, messages, **options):
        requests.append(deepcopy((key, messages, options)))
        visible = next(m["content"] for m in messages if "M17 的颜色是蓝" in m["content"])
        ref = re.match(r"^\[(e\d+)\|source\]", visible).group(1)
        text = ""
        if response:
            value = "蓝" if response == "answer" else ""
            text = json.dumps(dict(action=response, value=value, refs=[ref]))
        receipt = dict(elapsed_ms=1, input_tokens=100, output_tokens=10, cost_cny=0.002)
        if not text:
            receipt["limited"] = True
        return text, receipt

    result = await protocol.execute(
        case,
        dict(window=1536, seed=1, noise=3, position="middle"),
        arm="candidate",
        scope=Scope("w", "u", "thread", "run", "snapshot", b"s" * 32),
        path=":memory:",
        transport=SimpleNamespace(request=request),
    )
    assert len(requests) == 1
    return requests[0], result


@pytest.mark.asyncio
@pytest.mark.parametrize("version", range(45, 51))
async def test_private_grade_changes_score_but_not_selection_or_wire(version, monkeypatch):
    projections = []
    project = ctx43_trial.project

    async def capture(public, **options):
        assert public.keys() == {"object", "question", "events"}
        assert all(event.keys() == {"id", "kind", "text"} for event in public["events"])
        projections.append(deepcopy(public))
        return await project(public, **options)

    monkeypatch.setattr(ctx43_trial, "project", capture)
    wire, correct = await _candidate(version)
    other, wrong = await _candidate(version, expected="PRIVATE_ALTERNATIVE")
    assert len(projections) == 2 and projections[0] == projections[1]
    assert wire == other
    assert "PRIVATE_" not in repr((wire, projections))
    assert correct["passed"] is True and wrong["passed"] is False


def test_blank_final_is_a_short_stop_even_with_usage():
    final = SimpleNamespace(finish_reason="stop", usage=object(), tool_calls=[], content="  ")
    assert _incomplete(final, final.content) is ShortStop.EMPTY


@pytest.mark.asyncio
async def test_metered_limit_and_wrong_abstention_stay_in_gate_denominator():
    rows, plan = grid()
    for index, response in ((1, ""), (3, "unknown")):
        _, result = await _candidate(50, response=response)
        assert result["limited"] is (not response)
        assert not result["passed"] and result["write_count"] == 0
        assert result["proposal_audit"]["raw_action"] == (response or "invalid")
        rows[index].update(passed=result["passed"], cost_cny=result["cost_cny"])
    candidate = ctx50_gate.assess(rows, plan=plan)["paired"]["overall"]["candidate"]
    assert candidate["passed"] == 382 and candidate["pass_rate"] == 382 / 384
    assert candidate["cost_cny"] == pytest.approx(384 * 0.002)
    with pytest.raises(ValueError):
        ctx50_gate.assess(rows[:1] + rows[2:], plan=plan)


def test_interruption_keeps_all_1536_decisions_including_unscored_slots():
    arms = ("baseline", "candidate")
    pairs = [(f"d{i // 8}", f"family{i // 2}") for i in range(128)]
    rows = [
        observation(i, arm, rep, domain=domain)
        for rep in range(3)
        for i, (domain, _) in enumerate(pairs)
        for arm in arms
    ]
    # 282 complete pairs and one candidate only. No partial trajectory
    # becomes a scored row just because one of its two calls was metered.
    scored = rows[:564] + [rows[565]]
    scored[1].update(correct=0, passed=False)
    report = ctx50_interruption.summarize(
        scored, episodes=128, arms=arms, repetitions=3, pairs=pairs
    )
    assert report["missing"] == 203 and report["recommendation_allowed"] is False
    block = report["overall"]
    assert block["complete_prefix_repetitions"] == 2
    assert block["trajectories"]["paired"] == 282
    decisions = block["decision_accuracy"]
    assert decisions["planned"] * 2 == 1536
    assert decisions["baseline"]["unresolved"] == 204
    assert decisions["candidate"]["unresolved"] == 202
    assert decisions["candidate"]["known_failed"] == 2
    assert decisions["delta_lower"] < 0 < decisions["delta_upper"]
