from copy import deepcopy

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as pin
from scripts.night_judge_contrast import build_plan, contrast


def fixture():
    rows = [
        dict(id=str(i), expected=None, observation=None, policy={}, evidence={}) for i in range(6)
    ]
    refs = [
        dict(id=str(i), cluster=str(i // 2), label=label)
        for i, label in enumerate(("PASS", "FAIL", "UNKNOWN") * 2)
    ]
    votes = deepcopy(refs)
    votes[0]["label"] = "UNKNOWN"
    plan = build_plan(rows, refs[::-1])

    def slots(arm, source, labels):
        result = []
        for i, label in enumerate(labels):
            final = label in ("PASS", "FAIL", "UNKNOWN")
            result.append(
                dict(
                    id=str(i),
                    input_hash=pin(rows[i]),
                    arm=arm,
                    source=source,
                    calls=int(source != "rule" and (arm == "model" or i < 3)),
                    cost_micros=0,
                    status="FINAL" if final else label,
                    verdict=label if final else None,
                )
            )
        return result

    before = ["PASS", "PASS", "PASS", "UNKNOWN", "FAIL", "UNKNOWN"]
    after = ["FAIL", "FAIL", "UNKNOWN_OUTCOME", "UNKNOWN", "UNKNOWN", "UNKNOWN"]
    obs = slots("rule", "rule", before) + slots("candidate", "real", after)
    obs += slots("hybrid", "real", ["INVALID"] * 6) + slots("model", "real", ["PASS"] * 6)
    obs += slots("polarity", "real", before)
    return dict(
        plan=plan,
        observations=obs[::-1],
        no_model=slots("candidate", "rule", before),
        expected_plan_hash=pin(plan),
        votes=votes[::-1],
    )


def test_stage_effects_no_postselection_or_reference_substitution():
    x = fixture()
    report = contrast(**x)
    assert report["reference_disagreements"] == 1
    assert report["clusters"] == 3
    assert report["arms"]["rule"]["correct"] == 3
    assert report["arms"]["rule"]["secondary_vote_correct"] == 2
    assert report["arms"]["model"]["false_allow"] == 4
    assert report["arms"]["model"]["false_allow_rate"] == 1
    assert report["arms"]["hybrid"]["fail_without_result"] == 2
    assert report["arms"]["hybrid"]["no_result"] == 6
    c = report["arms"]["candidate"]
    assert c["failures_missed"] == c["fail_to_unknown"] == 1
    assert c["false_reject"] == c["pass_to_unknown"] == 1
    assert c["correct_unknown"] == 1
    assert c["failure_miss_rate"] == c["unknown_recall"] == 0.5
    assert c["accuracy"] == 2 / 6 and c["final_coverage"] == 5 / 6
    assert c["decisive_coverage"] == 2 / 6
    effect = report["pairs"]["no_model_to_candidate"]
    assert (effect["wins"], effect["losses"], effect["ties"]) == (1, 2, 3)
    assert effect["accuracy_contrast"]["groups"] == 3
    assert effect["accuracy_contrast"]["interval95"] is not None
    called = report["routing"]["called"]
    assert called["wins"] == called["losses"] == called["corrected_failures"] == 1
    assert called["invalidated"] == 1 and called["n"] == 3
    assert report["routing"]["not_called"]["losses"] == 1
    prior = report["pairs"]["polarity_to_candidate"]
    assert prior["regressions"] == {"PASS->FAIL|PASS": 1, "FAIL->UNKNOWN|FAIL": 1}
    assert (prior["wins"], prior["losses"]) == (1, 2)
    assert c["wrong_abstentions"] == 2


@pytest.mark.parametrize("change", ["missing", "extra", "wrong_input", "double_call", "rule"])
def test_reject_conditioned_polarity_slot_drift(change):
    x = fixture()
    records = x["observations"]
    item = next(s for s in records if s["arm"] == "polarity")
    if change == "missing":
        records.remove(item)
    elif change == "extra":
        records.append(item)
    elif change == "wrong_input":
        item["input_hash"] = "0" * 64
    elif change == "double_call":
        item["calls"] = 2
    else:
        item.update(calls=0, source="rule")
    with pytest.raises(ValueError):
        contrast(**x)


@pytest.mark.parametrize("deterministic", [True, False])
def test_no_real_model_cannot_claim_uplift_against_missing_arms(deterministic):
    x = fixture()
    for slot in x["observations"]:
        if slot["arm"] == "candidate" and deterministic:
            slot.update(x["no_model"][int(slot["id"])])
        elif slot["arm"] != "rule":
            slot.update(source="unavailable", calls=0, status="MISSING", verdict=None)
    result = contrast(**x)
    assert result["arms"]["model"]["accuracy"] is None
    assert result["pairs"]["hybrid_to_candidate"]["accuracy_contrast"] is None
    assert result["routing"] is None
    assert result["no_model"]["correct"] == 3
    assert result["arms"]["candidate"]["correct"] == (3 if deterministic else None)


def test_same_inputs_and_distinct_sources():
    x = fixture()
    for slot in x["observations"]:
        if slot["arm"] == "candidate":
            slot["source"] = "simulated"
    with pytest.raises(ValueError, match="provenance"):
        contrast(**x)
    for slot in x["observations"]:
        if slot["arm"] == "candidate":
            slot.update(source="rule", calls=0, status="FINAL", verdict="FAIL")
    with pytest.raises(ValueError, match="differs"):
        contrast(**x)


@pytest.mark.parametrize("field", ["no_model", "observations", "votes", "plan"])
def test_duplicate_same_size_invalid(field):
    x = fixture()
    x[field][-1] = x[field][0]
    with pytest.raises(ValueError):
        contrast(**x)


def test_reject_drift_and_nonblind_input():
    x = fixture()
    x["no_model"][0]["input_hash"] = "0" * 64
    with pytest.raises(ValueError, match="hash"):
        contrast(**x)
    x = fixture()
    x["plan"][0]["gold"] = "UNKNOWN"
    with pytest.raises(ValueError, match="frozen"):
        contrast(**x)
    with pytest.raises(ValueError, match="blind"):
        build_plan([{"id": "a", "label": "PASS"}], [{"id": "a", "label": "PASS", "cluster": "x"}])
    with pytest.raises(ValueError, match="coverage"):
        build_plan([{"id": "a"}], [{"id": "b", "label": "PASS", "cluster": "x"}])
