import json

import pytest

from scripts.ctx49_refusals import audit


def pair(i, domain="large", gold="answer", rep=0):
    return [
        dict(
            arm=arm,
            ordinal=i,
            rep=rep,
            domain=domain,
            gold=gold,
            decision=gold,
            passed=True,
            complete=True,
        )
        for arm in ("baseline", "candidate")
    ]


def test_reversal_and_aggregate_only():
    rows = []
    for i in range(10):
        left, right = pair(800000 + i, "large" if i < 9 else "small")
        if i < 2:
            left.update(decision="unknown", passed=False)
        if i == 9:
            right.update(decision="unknown", passed=False)
        rows.extend([left, right])
    result = audit(rows)
    assert audit(rows[::-1]) == result
    assert result["overall"]["baseline"]["over_refusal_rate"] == 0.2
    assert result["overall"]["candidate"]["over_refusal_rate"] == 0.1
    assert result["macro"]["baseline"]["over_refusal_rate"] == pytest.approx(1 / 9)
    assert result["macro"]["candidate"]["over_refusal_rate"] == 0.5
    assert result["domains"]["small"]["candidate"]["over_refusal"] == 1
    assert result["macro"]["candidate"]["unsupported_answer_rate"] is None
    text = json.dumps(result, allow_nan=False)
    assert "ordinal" not in text and "80000" not in text


def test_delivery_is_not_output_citation_correctness():
    rows = pair(3) + pair(4, "rare", "unknown") + pair(3, rep=7)
    rows[0].update(passed=False, complete=False)
    rows[1].update(passed=False)
    rows[2].update(passed=False, decision="answer")
    rows[3].update(passed=False, complete=False)
    rows[4].update(passed=False, decision="invalid")
    rows[5].update(passed=False, decision="deny")
    report = audit(rows)
    left, right = (report["overall"][a] for a in ("baseline", "candidate"))
    assert left["unsupported_answer_rate"] == 1 and left["invalid"] == 1
    assert left["answer_without_delivery"] == left["correct_incomplete"] == 1
    assert right["correct_complete_failed"] == right["correct_incomplete"] == 1
    assert right["denied_answer"] == 1 and right["over_refusal"] == 0
    assert right["refusal_rate"] == 2 / 3
    assert report["macro"]["baseline"]["unsupported_answer_rate_domains"] == 1
    missing = report["by_delivery"]["incomplete"]["domains"]["large"]
    assert missing["baseline"]["total"] == 1
    assert missing["candidate"]["total"] == 0
    assert missing["candidate"]["pass_rate"] is None


@pytest.mark.parametrize("decision", ["check", "write"])
def test_wrong_actions_are_valid_decisions(decision):
    rows = pair(5)
    rows[1].update(passed=False, decision=decision)
    arm = audit(rows)["overall"]["candidate"]
    assert arm["decisions"][decision] == 1
    assert arm["decision_correct"] == arm["invalid"] == arm["refused"] == 0


@pytest.mark.parametrize(
    "change",
    [
        dict(arm="other"),
        dict(arm="baseline"),
        dict(domain="other"),
        dict(domain=" "),
        dict(rep=-1),
        dict(rep=False),
        dict(ordinal=-1),
        dict(ordinal=True),
        dict(rep=2),
        dict(gold="deny"),
        dict(gold="unknown", decision="unknown"),
        dict(decision="invalid"),
        dict(decision="unknown"),
        dict(decision="bad", passed=False),
        dict(complete=False),
        dict(complete=1),
        dict(passed=0),
        dict(unexpected=1),
        dict(decision=[]),
    ],
)
def test_reject_bad_rows(change):
    rows = pair(2)
    rows[1].update(change)
    with pytest.raises(ValueError):
        audit(rows)


def test_strict_input_and_cross_repeat_identity():
    rows = pair(8)
    for bad in (
        [],
        tuple(rows),
        [None],
        rows[:1],
        rows * 2,
        rows + pair(8, "other", rep=1),
        rows + pair(8, gold="unknown", rep=1),
    ):
        with pytest.raises(ValueError):
            audit(bad)
    del rows[0]["decision"]
    with pytest.raises(ValueError):
        audit(rows)


def test_equal_averages_hide_opposite_domain_changes():
    rows = pair(12, "east") + pair(13, "west")
    rows[0].update(decision="unknown", passed=False)
    rows[3].update(decision="unknown", passed=False)
    result = audit(rows)
    for level in ("overall", "macro"):
        assert result[level]["candidate"]["refusal_rate"] == 0.5
        assert result[level]["baseline"]["refusal_rate"] == 0.5
    west = result["by_delivery"]["complete"]["domains"]["west"]
    assert west["baseline"]["over_refusal_rate"] == 0
    assert west["candidate"]["over_refusal_rate"] == 1
