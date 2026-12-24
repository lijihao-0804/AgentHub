import json
from copy import deepcopy

import pytest

from packages.evaluation.calibration.panel_agreement import compare_panel

PASS, REJECT, INSUFFICIENT = "PASS", "REJECT", "INSUFFICIENT"


def _item(n, counts=(3, 0, 0)):
    return {
        "item_hash": f"{n:064x}",
        "family_hash": f"{n + 1000:064x}",
        "votes": dict(zip((PASS, REJECT, INSUFFICIENT), counts, strict=True)),
    }


def _predictions(plan, labels):
    return {item["item_hash"]: label for item, label in zip(plan, labels, strict=True)}


def test_full_denominator_and_paired_metrics_are_distinct():
    plan = [_item(n, votes) for n, votes in enumerate([(3, 0, 0), (0, 3, 0), (0, 0, 3)] * 3)]
    predictions = _predictions(
        plan[:8], [PASS, PASS, INSUFFICIENT, REJECT, INSUFFICIENT, REJECT, None, None]
    )
    original = deepcopy((plan, predictions))
    report = compare_panel(plan, predictions)
    assert report["diagnostic_only"] is True
    assert (plan, predictions) == original
    assert report == compare_panel(plan[::-1], predictions)
    encoded = json.dumps(report, allow_nan=False)
    for item in plan:
        assert item["item_hash"] not in encoded
        assert item["family_hash"] not in encoded
    s = report["overall"]
    assert s == report["high_consensus"]
    assert (s["items"], s["judged"], s["unjudged"], s["missing"]) == (9, 6, 2, 1)
    assert s["distribution_agreement"] == 2 / 9
    assert s["unjudged_rate"] == 2 / 9
    assert s["missing_rate"] == 1 / 9
    assert s["human_pairwise_agreement"] == 1
    m = s["majority"]
    assert (m["items"], m["paired"], m["coverage"]) == (9, 6, 6 / 9)
    assert m["support"] == {PASS: 3, REJECT: 3, INSUFFICIENT: 3}
    assert m["unjudged_by_label"] == {PASS: 1, REJECT: 1, INSUFFICIENT: 0}
    assert m["missing_by_label"] == {PASS: 0, REJECT: 0, INSUFFICIENT: 1}
    assert m["matrix"] == {
        PASS: {PASS: 1, REJECT: 1, INSUFFICIENT: 0},
        REJECT: {PASS: 1, REJECT: 0, INSUFFICIENT: 1},
        INSUFFICIENT: {PASS: 0, REJECT: 1, INSUFFICIENT: 1},
    }
    assert m["cohen_kappa"] == pytest.approx(0)
    assert m["agreement"] == m["macro_f1"] == 1 / 3
    assert m["false_pass"] == m["false_reject"] == m["insufficient_retained"] == 1
    assert m["false_pass_rate"] == m["false_reject_rate"] == 1 / 3
    assert m["insufficient_retention_rate"] == 1 / 3


def test_ties_plurality_and_consensus_threshold_with_unequal_panels():
    plan = [
        _item(1, (4, 1, 0)),  # exactly 80%
        _item(2, (2, 1, 1)),  # unique plurality, not over 50%
        _item(3, (1, 1, 1)),
        _item(4, (0, 2, 2)),
        _item(5, (1, 0, 0)),  # no human pair
    ]
    report = compare_panel(plan, _predictions(plan, [PASS, INSUFFICIENT, INSUFFICIENT, None, PASS]))
    high, low = report["high_consensus"], report["low_consensus"]
    assert high["items"] == 2
    assert high["human_pairwise_items"] == 1
    assert high["human_pairwise_agreement"] == 12 / 20
    assert high["majority"]["cohen_kappa"] is None
    assert high["majority"]["macro_f1"] == 1
    assert low["items"] == 3
    assert low["ties"] == 2
    assert low["unjudged"] == 1
    assert low["majority"]["items"] == low["majority"]["paired"] == 1
    assert low["majority"]["unjudged"] == 0
    assert low["majority"]["unjudged_rate"] == 0
    assert low["unjudged_rate"] == 1 / 3
    assert low["majority"]["matrix"][PASS][INSUFFICIENT] == 1
    assert low["majority"]["false_reject_rate"] == 0
    assert low["majority"]["false_pass_rate"] is None
    s = report["overall"]
    assert s["human_pairwise_items"] == 4
    assert s["human_pairwise_agreement"] == pytest.approx((12 / 20 + 2 / 12 + 0 + 4 / 12) / 4)
    assert s["distribution_agreement"] == pytest.approx((4 / 5 + 1 / 4 + 1 / 3 + 0 + 1) / 5)


def test_no_predictions_or_no_majority_do_not_create_labels():
    plan = [_item(1, (0, 0, 1)), _item(2, (0, 0, 1))]
    report = compare_panel(plan, {plan[0]["item_hash"]: None})
    s = report["overall"]
    assert s["human_pairwise_agreement"] is None
    assert s["distribution_agreement"] == s["coverage"] == 0
    m = s["majority"]
    assert m["missing"] == m["unjudged"] == 1
    assert m["missing_rate"] == m["unjudged_rate"] == 0.5
    assert m["insufficient_retention_rate"] == 0
    assert m["agreement"] is m["cohen_kappa"] is m["macro_f1"] is None
    assert report["low_consensus"]["distribution_agreement"] is None
    tie = _item(3, (1, 1, 0))
    s = compare_panel([tie], {tie["item_hash"]: REJECT})["overall"]
    assert s["distribution_agreement"] == 0.5
    assert s["majority"]["items"] == 0
    assert s["majority"]["coverage"] is None


def test_case_insensitive_digest_identity_and_duplicate_rejection():
    item = _item(15)
    key = item["item_hash"]
    assert compare_panel([item], {key.upper(): PASS})["overall"]["judged"] == 1
    with pytest.raises(ValueError):
        compare_panel([item], {key: PASS, key.upper(): PASS})
    for field in ("item_hash", "family_hash"):
        for value in (item[field], item[field].upper()):
            with pytest.raises(ValueError):
                compare_panel([item, _item(16) | {field: value}], {})


@pytest.mark.parametrize("bad", [None, True, 2, "a" * 63, "b" * 65, "g" * 64, "0" * 63 + "\n"])
def test_malformed_digests(bad):
    for field in ("item_hash", "family_hash"):
        with pytest.raises(ValueError):
            compare_panel([_item(0) | {field: bad}], {})
    with pytest.raises(ValueError):
        compare_panel([_item(0)], {bad: PASS})


@pytest.mark.parametrize(
    "votes",
    [
        None,
        [],
        {},
        {PASS: 1, REJECT: 0},
        {PASS: 1, REJECT: 0, INSUFFICIENT: 0, "UNKNOWN": 1},
        {PASS: 0, REJECT: 0, INSUFFICIENT: 0},
        {PASS: -1, REJECT: 2, INSUFFICIENT: 0},
        {PASS: True, REJECT: 1, INSUFFICIENT: 0},
        {PASS: 1, REJECT: 1.0, INSUFFICIENT: 0},
        {PASS: 1, REJECT: 1, INSUFFICIENT: "0"},
    ],
)
def test_invalid_vote_counts(votes):
    with pytest.raises(ValueError):
        compare_panel([_item(0) | {"votes": votes}], {})


@pytest.mark.parametrize("plan", [None, [], {}, "text", [None], [{}], [_item(0) | {"other": 1}]])
def test_invalid_plan(plan):
    with pytest.raises(ValueError):
        compare_panel(plan, {})


@pytest.mark.parametrize("bad", [True, 1, [], {}, "pass", "FAIL", "UNKNOWN", " PASS"])
def test_invalid_prediction(bad):
    with pytest.raises(ValueError):
        compare_panel([_item(0)], {"0" * 64: bad})


@pytest.mark.parametrize("predictions", [None, [], {"a" * 64: PASS}])
def test_invalid_prediction_envelope(predictions):
    with pytest.raises(ValueError) as exc:
        compare_panel([_item(0)], predictions)
    assert "a" * 64 not in str(exc.value)
