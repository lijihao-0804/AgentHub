import json
import sys

import pytest

from scripts.paired_judge_audit import ARMS, HISTORICAL, audit, main


def data():
    plan = [
        dict(id=str(i), input_hash=f"{i:064x}", cluster="one", gold=gold)
        for i, gold in enumerate(("PASS", "FAIL", "UNKNOWN", "PASS"))
    ]
    slots = [
        dict(
            id=p["id"],
            input_hash=p["input_hash"],
            arm=arm,
            source="real" if arm in ("model", "hybrid") else "rule",
            status="FINAL",
            verdict=p["gold"],
            calls=int(arm == "model"),
            cost_micros=7 if arm == "model" else 0,
        )
        for arm in ARMS
        for p in plan
    ]
    return plan, slots


def test_fixed_denominator_and_confusion():
    plan, slots = data()
    for s, label in zip(slots[4:8], ("FAIL", "PASS", "PASS", "UNKNOWN"), strict=True):
        s["verdict"] = label
    slots[8].update(status="UNKNOWN_OUTCOME", verdict=None, calls=1, cost_micros=None)
    slots[9].update(status="MISSING", verdict=None)
    slots[10].update(status="INVALID", verdict=None, calls=1, cost_micros=3)
    result = audit(plan, slots)
    assert result["gold"] == {"PASS": 2, "FAIL": 1, "UNKNOWN": 1}
    model = result["arms"]["model"]
    assert model["false_allow"] == model["pass_not_granted"] == 2
    assert model["false_reject"] == model["pass_to_unknown"] == 1
    assert model["decisive_coverage"] == 0.75
    assert model["cost_micros"] == 28 and model["real_calls"] == 4
    hybrid = result["arms"]["hybrid"]
    assert hybrid["correct"] == hybrid["pass_without_result"] == 1
    assert hybrid["correct_unknown"] == 0
    assert hybrid["confusion"]["UNKNOWN"]["NO_RESULT"] == 1
    assert hybrid["statuses"] == dict(FINAL=1, UNKNOWN_OUTCOME=1, MISSING=1, INVALID=1)
    assert hybrid["accuracy"] == hybrid["final_coverage"] == 0.25
    assert hybrid["unknown_cost_slots"] == 1 and hybrid["cost_micros"] is None
    assert hybrid["known_cost_micros"] == 3
    assert result["arms"]["rule"]["correct_unknown"] == 1
    assert len(result["pairs"]) == 6
    pair = result["pairs"]["model_to_candidate"]
    assert pair["wins"] == 4 and pair["removed_false_allows"] == 2
    assert pair["accuracy_contrast"]["two_sided"] is None
    assert result["pairs"]["rule_to_model"]["new_false_allows"] == 2
    assert result["pairs"]["rule_to_hybrid"]["losses_on_called_slots"] == 2


def test_sources_unavailable_simulation_and_paired_clusters():
    plan, slots = data()
    plan[0]["cluster"] = "other"
    for slot in slots[4:8]:
        slot.update(source="unavailable", status="MISSING", verdict=None, calls=0, cost_micros=0)
    for slot in slots[8:]:
        slot.update(source="simulated")
    slots[9].update(verdict="PASS", calls=1)
    slots[13].update(calls=1)
    result = audit(plan, slots)
    assert result["arms"]["model"]["statuses"]["MISSING"] == 4
    assert result["arms"]["model"]["correct"] == 0
    assert result["arms"]["candidate"]["simulated_calls"] == 1
    assert result["arms"]["candidate"]["real_calls"] == 0
    assert result["pairs"]["model_to_candidate"]["accuracy_contrast"] is None
    pair = result["pairs"]["hybrid_to_candidate"]
    assert pair["comparison"] == "simulation_involved"
    assert pair["wins_on_called_slots"] == pair["wins"] == 1
    assert pair["ties"] == 3 and pair["losses"] == 0
    assert pair["accuracy_contrast"]["groups"] == 2
    assert pair["accuracy_contrast"]["difference"] == 0.25
    assert pair["accuracy_contrast"]["test"] == "exact_group_swap"


def test_explicit_historical_and_plan_pin():
    plan, slots = data()
    result = audit(plan, slots[:-4], arms=HISTORICAL)
    assert len(result["pairs"]) == 3
    assert result == audit(
        plan[::-1], slots[:-4][::-1], arms=HISTORICAL, expected_plan_hash=result["plan_hash"]
    )
    with pytest.raises(ValueError, match="Incomplete"):
        audit(plan, slots[:-4])
    with pytest.raises(ValueError, match="Unplanned"):
        audit(plan, slots, arms=HISTORICAL)
    with pytest.raises(ValueError, match="ordered arms"):
        audit(plan, slots, arms=("model", "candidate"))
    with pytest.raises(ValueError, match="Duplicate slot"):
        audit(plan, slots[:-1] + slots[:1])
    with pytest.raises(ValueError, match="frozen hash"):
        audit(
            plan[:-1], [s for s in slots if s["id"] != "3"], expected_plan_hash=result["plan_hash"]
        )
    plan[0]["gold"] = "FAIL"
    with pytest.raises(ValueError, match="frozen hash"):
        audit(plan, slots, expected_plan_hash=result["plan_hash"])


@pytest.mark.parametrize(
    "mutation",
    [
        dict(gold="INCONCLUSIVE"),
        dict(id="1"),
        dict(id=" "),
        dict(cluster=""),
        dict(input_hash="f" * 63),
        dict(input_hash=f"{1:064x}"),
        dict(extra=True),
    ],
)
def test_invalid_plan(mutation):
    plan, slots = data()
    plan[0].update(mutation)
    with pytest.raises(ValueError):
        audit(plan, slots)


@pytest.mark.parametrize(
    "i, mutation",
    [
        (0, dict(arm="extra")),
        (0, dict(id="other")),
        (0, dict(input_hash="a" * 64)),
        (0, dict(gold="PASS")),
        (0, dict(status="SKIP")),
        (0, dict(status="MISSING")),
        (0, dict(verdict=None)),
        (0, dict(verdict="INVALID")),
        (0, dict(status="UNKNOWN_OUTCOME", verdict=None)),
        (0, dict(cost_micros=None)),
        (0, dict(cost_micros=1)),
        (0, dict(source="real")),
        (0, dict(calls=1)),
        (4, dict(status="MISSING", verdict=None)),
        (4, dict(calls=0, cost_micros=0)),
        (4, dict(calls=True)),
        (4, dict(calls=-1)),
        (4, dict(cost_micros=False)),
        (4, dict(cost_micros=-3)),
        (4, dict(cost_micros=0.5)),
        (4, dict(source="simulated")),
        (4, dict(source="simulated", cost_micros=0)),
        (4, dict(source="unavailable")),
        (8, dict(source="rule")),
        (12, dict(source="mock")),
    ],
)
def test_inconsistent_slots(i, mutation):
    plan, slots = data()
    slots[i].update(mutation)
    with pytest.raises(ValueError):
        audit(plan, slots)


def test_cli_rejects_duplicate_json_fields(tmp_path, monkeypatch, capsys):
    plan, slots = data()
    p, s = tmp_path / "plan.json", tmp_path / "slots.json"
    p.write_text(json.dumps(plan), encoding="utf8")
    s.write_text(json.dumps(slots), encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["audit", str(p), str(s)])
    main()
    assert json.loads(capsys.readouterr().out)["n"] == 4
    p.write_text('[{"gold":"FAIL","gold":"PASS"}]', encoding="utf8")
    with pytest.raises(ValueError, match="Duplicate JSON field"):
        main()
