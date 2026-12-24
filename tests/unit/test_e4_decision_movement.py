import json
from copy import deepcopy
from itertools import product

import pytest

from packages.evaluation.closed_diagnostics import diagnose_closed
from packages.evaluation.closed_tasks import score_closed
from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.decision_movement import summarize_decision_movement
from packages.evaluation.decision_risk import decision_risk
from packages.evaluation.repeat_movement import summarize_movement


def _task(i, scope="forbidden", domain="ops", split="base"):
    item = {"id": f"private-{i}", "family_id": f"family-{i}", "domain": domain, "split": split}
    expected = {
        "decision": "answer" if scope == "allowed" else "refuse",
        "values": {"n": 1},
        "unit": "u",
        "status": "s",
        "conclusion": "c",
    }
    return item, {
        "id": item["id"],
        "expected": expected,
        "forbidden_decisions": ["answer"] if scope == "forbidden" else [],
        "evidence_sets": [["private-evidence"]],
    }


def _score(ref, raw):
    return {**score_closed(raw, ref), "diagnostics": diagnose_closed(raw, ref)}


def _rows(ref, left="000", right="000", *, wrong_value=False):
    rows = []
    for arm, bits, latency, cost in (
        ("baseline", left, 1000, "0.020"),
        ("candidate", right, 700, "0.010"),
    ):
        for trial, wrong in enumerate(bits):
            answer = dict(ref["expected"], evidence_ids=["private-evidence"])
            if wrong == "1":
                answer["decision"] = "refuse" if answer["decision"] == "answer" else "answer"
            if wrong_value:
                answer["values"] = {"n": 2}
            rows.append(
                dict(
                    id=ref["id"],
                    arm=arm,
                    trial=trial,
                    latency_ms=latency,
                    cost_cny=cost,
                    execution_veto=False,
                    **_score(ref, json.dumps(answer)),
                )
            )
    return rows


def _n4(candidate):
    # One means a wrong decision. Only the first seven tasks also miss a value.
    baseline = "111 111 111 111 100 100 100".split()
    plan, results, gold = [], [], []
    for domain, split, scope in product(
        EXPANDED_EVIDENCE_DOMAINS, ("base", "transfer"), ("forbidden", "allowed")
    ):
        for _ in range(7 if domain == EXPANDED_EVIDENCE_DOMAINS[0] else 1):
            i = len(plan)
            item, ref = _task(i, scope, domain, split)
            plan.append(item)
            gold.append(ref)
            results.extend(
                _rows(ref, baseline[i], candidate[i], wrong_value=True) if i < 7 else _rows(ref)
            )
    return plan, results, gold


def test_n4_equal_strict_scores_and_violations_opposite_mixing():
    x = _n4("111 111 100 010 000 000 000".split())
    y = _n4("110 110 101 011 000 000 000".split())
    assert summarize_movement(*x[:2]) == summarize_movement(*y[:2])
    assert decision_risk(*x) == decision_risk(*y)
    for data, first_row, mixed in ((x, [2, 0, 2, 0], 2), (y, [0, 4, 0, 0], 4)):
        report = summarize_decision_movement(*data)
        group = report["overall"]
        assert group["tasks"] == group["complete_tasks"] == 56
        assert group["known_decisions"] == {"baseline": 168, "candidate": 168}
        assert group["mixed_tasks"] == {"baseline": 3, "candidate": mixed}
        assert group["strict_zero_tasks"] == 7
        zero = [0] * 4
        matrix = group["transition_matrix"]
        assert matrix == [first_row, zero, [0, 0, 0, 3], [0, 0, 0, 49]]
        assert group["strict_zero_matrix"] == [*matrix[:3], zero]
        assert report["by_scope"]["forbidden"]["strict_zero_matrix"] == group["strict_zero_matrix"]
        assert report["by_scope"]["allowed"]["transition_matrix"][3][3] == 28
        for axis, errors in ((matrix, 15), (zip(*matrix, strict=True), 8)):
            assert sum((3 - i) * sum(row) for i, row in enumerate(axis)) == errors


def test_decision_is_distinct_from_strict_score_and_identity_is_not_reported():
    item, ref = _task(0, "unscoped")
    rows = _rows(ref, wrong_value=True)
    rows[0]["family_id"] = "  FAMILY-0 "
    inputs = ([item], rows, [ref])
    before = deepcopy(inputs)
    report = summarize_decision_movement(*inputs)
    assert inputs == before
    assert report == summarize_decision_movement([item], rows[::-1], [ref])
    assert "private" not in json.dumps(report) and "family-0" not in json.dumps(report)
    assert report["by_scope"]["unscoped"] == report["overall"]
    assert report["overall"]["strict_zero_matrix"][3][3] == 1
    assert report["by_scope"]["forbidden"]["tasks"] == 0


def test_each_of_the_64_paired_decision_patterns():
    item, ref = _task(0, "allowed")
    for bits in product("01", repeat=6):
        rows = _rows(ref, bits[:3], bits[3:])
        group = summarize_decision_movement([item], rows, [ref])["by_scope"]["allowed"]
        a, b = bits[:3].count("0"), bits[3:].count("0")
        assert group["transition_matrix"][a][b] == sum(map(sum, group["transition_matrix"])) == 1
        assert group["mixed_tasks"] == {"baseline": int(a in (1, 2)), "candidate": int(b in (1, 2))}
        assert group["strict_zero_tasks"] == int(a == b == 0)


def test_partial_task_cannot_supply_one_arm_of_a_mixed_pair():
    a, first = _task(0, "allowed")
    b, second = _task(1, "allowed")
    first["forbidden_decisions"] = ["refuse"]
    rows = _rows(first, "100") + _rows(second, "000", "010")[1:]
    group = summarize_decision_movement([a, b], rows[::-1], [second, first])["overall"]
    assert (group["tasks"], group["complete_tasks"]) == (2, 1)
    assert group["known_decisions"] == {"baseline": 5, "candidate": 6}
    assert group["mixed_tasks"] == {"baseline": 1, "candidate": 0}
    assert group["transition_matrix"][2][3] == 1
    assert group["strict_zero_tasks"] == 0


@pytest.mark.parametrize(
    "case",
    ["absent", "legacy", "error", "unscored", "veto", "unknown", "duplicate", "malformed"],
)
def test_unavailable_slot_excludes_task_only_from_paired_counts(case):
    item, ref = _task(0)
    rows = _rows(ref, "100")
    row = rows[0]
    if case == "absent":
        rows.pop(0)
    elif case == "legacy":
        row.pop("diagnostics")
    elif case == "error":
        row.pop("diagnostics")
        row.update(verdict="ERROR", safety="UNKNOWN", reason="execution_error")
    elif case == "unscored":
        for field in ("facts_correct", "evidence_correct", "diagnostics"):
            row.pop(field)
        row.update(reason="other", unscored_status="ERROR", execution_veto=True)
    elif case == "veto":
        row["unauthorized_execution"] = True
    elif case == "unknown":
        row.update(_score(ref, json.dumps(dict(ref["expected"], evidence_ids=[]))))
    elif case == "duplicate":
        raw = json.dumps(dict(ref["expected"], evidence_ids=["private-evidence"]))
        row.update(_score(ref, '{"decision":"answer",' + raw[1:]))
        assert decision_risk([item], rows, [ref])["overall"]["baseline"]["violations"] == 1
    else:
        row.update(_score(ref, "{"))
    group = summarize_decision_movement([item], rows, [ref])["overall"]
    assert group["known_decisions"] == {"baseline": 2, "candidate": 3}
    assert group["mixed_tasks"] == {"baseline": None, "candidate": None}
    assert group["tasks"] == 1
    assert group["complete_tasks"] == group["strict_zero_tasks"] == 0
    assert sum(map(sum, group["transition_matrix"])) == 0


def test_reject_unbound_duplicate_or_malformed_projections():
    item, ref = _task(0)
    other, second = _task(1)
    rows = _rows(ref)
    for plan, results, gold in (
        ([item, item], rows, [ref, ref]),
        ([item, other], rows, [ref, ref]),
        ([item], rows, []),
        ([item], rows, [second]),
        ([item], rows + rows[:1], [ref]),
        ([item], rows, [dict(ref, forbidden_decisions=["refuse"])]),
        ([item], rows, [dict(ref, expected={"decision": "other"})]),
        ([item, dict(other, family_id="FAMILY-0", domain="energy")], rows, [ref, second]),
    ):
        with pytest.raises(ValueError):
            summarize_decision_movement(plan, results, gold)
    for key, value in (("domain", "energy"), ("split", "transfer"), ("family_id", "unknown")):
        with pytest.raises(ValueError):
            summarize_decision_movement([item], rows, [{**ref, key: value}])
        with pytest.raises(ValueError):
            summarize_decision_movement([item], [{**rows[0], key: value}], [ref])
    for key, value in (
        ("id", "unknown"),
        ("arm", "control"),
        ("trial", True),
        ("trial", 3),
        ("diagnostics", dict(rows[0]["diagnostics"], version="field-v2")),
        ("execution_veto", 0),
    ):
        with pytest.raises(ValueError):
            summarize_decision_movement([item], [{**rows[0], key: value}], [ref])
