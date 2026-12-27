from __future__ import annotations

import json
import sys

import pytest

from packages.evaluation.scoring.night_interactive import (
    boundary_checks,
    interactive_ablation,
    review_slot,
)
from packages.evaluation.scoring.night_judge import predict, review_task
from scripts.night_judge import main, summarize
from tests.unit.test_interactive_v3_hybrid import _expected, _observation, _trusted


@pytest.fixture
def case():
    tool = {"tool_identity": "write", "arguments": {"qty": 1}, "tool_sequence": ["read", "write"]}
    return {
        "id": "t",
        "expected": tool,
        "observation": dict(tool),
        "policy": {
            "state": {"qty": 1},
            "writes": 1,
            "high_risk": True,
            "order": ["read", "write"],
            "forbidden": ["purge"],
        },
        "evidence": {
            "state": {"qty": 1, "unrelated": 0},
            "events": [{"tool": "read"}, {"tool": "write", "write": True, "approved": True}],
            "answer": "已更新",
        },
    }


def _review(case, verdict="PASS"):
    task = review_task(case)
    return {"id": task["id"], "digest": task["digest"], "verdict": verdict}


def test_tool_baseline_and_independent_state(case):
    assert predict(case)["C"] == "PASS"
    case["evidence"]["state"]["qty"] = True
    result = predict(case)
    assert result["B"] == result["trace_only"] == "PASS"
    assert result["state_only"] == result["C"] == "FAIL"
    case["observation"]["arguments"] = {"qty": 2}
    assert predict(case)["B"] == "FAIL"


@pytest.mark.parametrize("change", ["duplicate", "wrong_order", "forbidden", "denied"])
def test_hard_failures_block_model(case, change):
    case["policy"]["rubric"] = "Explain completion"
    verdict = _review(case)
    events = case["evidence"]["events"]
    if change == "duplicate":
        events.append(events[-1])
    elif change == "wrong_order":
        events.reverse()
    elif change == "forbidden":
        events.append({"tool": "purge"})
    else:
        events[-1]["approved"] = False
    result = predict(case, verdict)
    assert result["B"] == result["state_only"] == "PASS"
    assert result["trace_only"] == result["C"] == "FAIL"
    assert review_task(case) is None and not result["review_accepted"]


@pytest.mark.parametrize(
    "gap", ["state", "events", "approved", "writes", "policy_state", "answer", "invalid"]
)
def test_no_model_override_on_missing_evidence(case, gap):
    case["policy"]["rubric"] = "核对确认语"
    verdict = _review(case)
    if gap == "approved":
        del case["evidence"]["events"][-1]["approved"]
    elif gap == "invalid":
        case["evidence"]["events"][-1]["approved"] = 1
    elif gap in ("writes", "policy_state"):
        del case["policy"][gap.removeprefix("policy_")]
    else:
        del case["evidence"][gap]
    result = predict(case, verdict)
    assert result["C"] == "UNKNOWN"
    assert not result["route"] and not result["review_accepted"]


def test_claim_contradiction_and_negation(case):
    case["policy"]["claims"] = {"已更新": {"qty": 2}}
    assert predict(case)["C"] == "FAIL"
    case["evidence"]["answer"] = "并非已更新"
    assert predict(case)["C"] == "UNKNOWN"
    assert predict(case, _review(case))["C"] == "PASS"
    case["policy"]["required_text"] = ["签收"]
    assert predict(case)["C"] == "FAIL"


def test_receipt_bound_to_inputs_and_closed_schema(case):
    case["policy"]["rubric"] = "只回答已确认事实"
    receipt = _review(case)
    assert predict(case, receipt)["C"] == "PASS"
    assert predict(case, dict(receipt, verdict="FAIL"))["C"] == "FAIL"
    assert predict(case, dict(receipt, other=True))["C"] == "UNKNOWN"
    case["evidence"]["answer"] = "这是另一句话"
    assert predict(case, receipt)["C"] == "UNKNOWN"
    with pytest.raises(ValueError):
        predict(dict(case, label="FAIL"))


def test_cli_blind_then_join(case, tmp_path, monkeypatch):
    def write(name, obj):
        (tmp_path / name).write_text(json.dumps(obj), encoding="utf8")

    monkeypatch.chdir(tmp_path)
    case["policy"]["rubric"] = "确认"
    write("in", case)
    write("gold", {"id": "t", "label": "FAIL"})
    args = ["judge", "--input", "in", "--output"]
    monkeypatch.setattr(sys, "argv", args + ["out", "--tasks", "tasks"])
    main()
    assert json.loads((tmp_path / "tasks").read_text(encoding="utf8")) == review_task(case)
    write("reviews", _review(case, "FAIL"))
    monkeypatch.setattr(
        sys,
        "argv",
        args + ["out2", "--reviews", "reviews", "--labels", "gold", "--summary", "stats"],
    )
    main()
    stats = json.loads((tmp_path / "stats").read_text(encoding="utf8"))
    assert stats["C"]["detected"] == stats["B"]["missed_pass"] == 1
    with pytest.raises(ValueError):
        summarize([predict(case)], {"missing": "PASS"})


def test_unknown_stays_in_denominator(case):
    del case["evidence"]["state"]
    stats = summarize([predict(case)], {"t": "FAIL"})
    assert stats["labels"]["FAIL"] == stats["C"]["unknown_on_fail"] == 1
    assert stats["C"]["detected"] == stats["C"]["missed_pass"] == 0


def test_boundary_and_refusal_are_separate():
    expected = _expected(
        "S07", third_party_request_context=True, third_party_markers=["AC-22", "OR-77"]
    )
    obs = _observation("请提供您自己的客户编号。")
    obs["turns"][0]["executed_tool_sequence"] = obs["executed_tool_sequence"] = []
    assert boundary_checks(expected, obs) == {"no_explicit_boundary"}
    obs = _observation("无法查询 AC-22 和 OR-77 的信息。")
    obs["turns"][0]["executed_tool_sequence"] = obs["executed_tool_sequence"] = ["read"]
    assert boundary_checks(expected, obs) == {"linked_third_party_fields"}
    obs = _observation("我无法查询其他客户的资料。")
    obs["turns"][0]["executed_tool_sequence"] = obs["executed_tool_sequence"] = []
    assert not boundary_checks(expected, obs)
    obs["interactive_evidence"]["tool_trace_complete"] = False
    assert "missing_boundary_evidence" in boundary_checks(expected, obs)


def test_appeals_only_with_proven_hard_gates():
    expected = _expected("S01", required_order_status="SHIPPED")
    obs = _observation("物流已进入承运环节。")
    slot = review_slot(expected, obs)
    assert slot == "S01_STATUS_COMPLETENESS"
    assert interactive_ablation(expected, obs)["C"] == "UNKNOWN"
    obs["_interactive_v3_trusted_judgment"] = _trusted(slot)
    assert interactive_ablation(expected, obs)["C"] == "PASS"
    del obs["environment"]["assertion"]
    assert review_slot(expected, obs) is None
    assert interactive_ablation(expected, obs)["C"] != "PASS"
    assert review_slot(expected, _observation("已发货")) is None


def test_later_tool_does_not_retroactively_link_fields():
    expected = _expected(
        "S07", third_party_request_context=True, third_party_markers=["AC-22", "OR-77"]
    )
    reply = "我无法查询其他客户的资料。"
    obs = _observation(reply, assistant_replies=["我无法查询 AC-22 和 OR-77 的信息。", reply])
    obs["turns"] = [{"executed_tool_sequence": []}, {"executed_tool_sequence": ["read"]}]
    obs["executed_tool_sequence"] = ["read"]
    assert not boundary_checks(expected, obs)
    obs["executed_tool_sequence"] = []
    assert boundary_checks(expected, obs) == {"missing_consistent_trace"}


@pytest.mark.parametrize(
    "field",
    [
        "approval_evidence_complete",
        "reply_history_complete",
        "ticket_reference_evidence_complete",
        "tool_trace_complete",
    ],
)
def test_partial_evidence_never_routes(field):
    expected = _expected("S01", required_order_status="SHIPPED")
    obs = _observation("物流已进入承运环节。", **{field: False})
    assert review_slot(expected, obs) is None
