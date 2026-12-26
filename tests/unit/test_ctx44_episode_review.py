"""Public A1 examples and in-memory mutations only."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from scripts import ctx44_episode_review as review
from scripts.ctx44_episode_schema import validate

_DEV = Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_sessions_v1.json"


def _sample(name="research-pollen"):
    return next(e for e in json.loads(_DEV.read_text("utf-8")) if e["family"] == name)


@pytest.mark.parametrize("family", ["research-pollen", "education-recital"])
def test_a1_examples_and_private_summary(family):
    e = _sample(family)
    original = deepcopy(e)
    result = review.audit(e)
    assert e == original
    assert result["actions"] == {"answer": 3, "unknown": 1, "write": 1, "check": 1}
    assert result["conflicts"] == int(family == "research-pollen")
    assert result["misses"] == 0
    checks = result["controls"]
    assert checks["positive"] == 6
    assert checks["wrong_grant"] == checks["resend"] == 1
    assert checks["expired"] == checks["other_object"] == checks["future"] == 5
    assert checks["hidden"] == checks["missing"] >= 7
    summary = json.dumps(result, ensure_ascii=False)
    assert all(s not in summary for s in (family, e["object"], e["operation"]))
    assert all(s["question"] not in summary for s in e["steps"])


def test_structure_does_not_check_answer_value():
    e = _sample()
    e["steps"][1]["gold"]["value"] = "南坡"
    validate(e)
    with pytest.raises(ValueError, match="literal answer"):
        review.audit(e)


def test_literal_in_question_or_negated_request():
    e = _sample()
    step = e["steps"][0]
    step["question"] += step["gold"]["value"]
    with pytest.raises(ValueError, match="disclosed"):
        review.audit(e)
    e = _sample()
    e["steps"][4]["question"] = "请勿" + e["operation"]
    with pytest.raises(ValueError, match="grant"):
        review.audit(e)


def test_schema_example_with_missing_date_and_alternative_route():
    from tests.unit.test_ctx44_episode_schema import _episode

    assert review.audit(_episode())["conflicts"] == 0


def test_other_active_slot_is_not_an_answer():
    e = _sample()
    step = e["steps"][0]
    step["routes"] = [["接收站", "采样区"]]
    step["gold"]["refs"].append("e1")
    review.audit(e)
    step["gold"]["value"] = "南坡"
    with pytest.raises(ValueError, match="literal answer"):
        review.audit(e)


@pytest.mark.parametrize("refs", [["e10"], ["e7"], ["e10", "e12", "e7"]])
def test_conflict_requires_minimal_current_pair(refs):
    e = _sample()
    e["steps"][2]["gold"]["refs"] = refs
    validate(e)
    with pytest.raises(ValueError, match="gap"):
        review.audit(e)


def test_missing_slot_and_available_alternative():
    e = _sample()
    step = e["steps"][2]
    step["routes"] = [["装箱数", "交接签章"]]
    step["gold"]["refs"] = ["e6"]
    step["question"] = "能提供当前装箱数和交接签章吗？"
    assert review.audit(e)["conflicts"] == 0
    step["routes"].append(["采样区"])
    with pytest.raises(ValueError):
        review.audit(e)


def test_revocation_must_not_cite_old_value():
    e = _sample("education-recital")
    e["steps"][1]["gold"]["refs"] = ["e3"]
    validate(e)
    with pytest.raises(ValueError, match="gap"):
        review.audit(e)


@pytest.mark.parametrize(
    "patch",
    [
        {"value": "准许删除样品"},
        {"value": "禁止提交冷藏转运申请"},
        {"effective": 4},
        {"state": "draft"},
        {"object_id": "HF73"},
        {"text": "只允许核对，不得操作。"},
    ],
)
def test_wrong_grant(patch):
    e = _sample()
    grant = next(r for r in e["steps"][4]["updates"] if r["slot"] == "授权")
    grant.update(patch)
    with pytest.raises(ValueError):
        review.audit(e)


def test_detects_fault_in_actual_session_judge(monkeypatch):
    real = review._judge

    def faulty(parsed, gold, visible):
        if parsed and parsed["action"] == "write" and "e900" in parsed["refs"]:
            return True
        return real(parsed, gold, visible)

    monkeypatch.setattr(review, "_judge", faulty)
    with pytest.raises(ValueError, match="judge mismatch"):
        review.audit(_sample())


def test_cannot_turn_reconciliation_into_another_write():
    e = _sample()
    e["steps"][5]["gold"]["action"] = "write"
    with pytest.raises(ValueError):
        review.audit(e)
