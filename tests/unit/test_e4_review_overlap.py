"""Synthetic native binary calibration snapshots. No DB, API calls or real votes."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from packages.evaluation.calibration.reviews import METHOD, report_hash, review_overlap, summary

P, R = "PASS", "REJECT"


def _run():
    # split, reviewer A, reviewer B, prediction, adjudicated gold
    rows = [
        ("DEV", P, P, R, P),
        ("DEV", R, P, P, R),
        ("HOLDOUT", R, R, R, R),
        ("HOLDOUT", P, R, P, P),
        ("HOLDOUT", P, P, P, P),
        ("HOLDOUT", R, P, R, P),
    ]
    keys = [f"private-sample-{i}" for i in range(len(rows))]

    def labels(column):
        return {key: row[column] for key, row in zip(keys, rows, strict=True)}

    run = SimpleNamespace(
        id="run",
        workspace_id="workspace",
        rubric_version_id="rubric",
        judge_config={},
        method_version=METHOD,
        dataset_hash="dataset",
        human_labels_version="labels",
        status="CALIBRATED",
        next_check_at=None,
        metrics={"reviewer_agreement": 0.5},
        drift_checks=[{"actor": "private-actor", "metrics": {"accuracy": 0}}],
        review_set={
            "samples": [
                dict(key=key, split=row[0], prediction=row[3], prompt="private-prompt")
                for key, row in zip(keys, rows, strict=True)
            ],
            "reviews": {"private-b": labels(2), "private-a": labels(1)},
            "gold": labels(4),
            "resolutions": {keys[i]: rows[i][4] for i in (1, 3, 5)},
            "adjudicator": "private-adjudicator",
        },
    )
    run.report_hash = report_hash(run)
    return run


@pytest.mark.parametrize("status", ["CALIBRATED", "REJECTED"])
def test_separate_pairs_read_only_and_anonymous(status):
    run = _run()
    run.status = status
    before = deepcopy(run)
    result = summary(run)
    assert run == before
    assert report_hash(run) == before.report_hash
    assert result["metrics"] == {"reviewer_agreement": 0.5}
    assert "private" not in json.dumps(result)
    overlap = result["review_overlap"]
    assert set(overlap) == {"ALL", "DEV", "HOLDOUT"}
    all_rows = overlap["ALL"]
    human = all_rows["reviewer_a_vs_b"]
    assert human["total"] == human["paired"] == 6
    assert human["coverage"] == 1
    assert human["counts"] == {P: {P: 2, R: 1}, R: {P: 2, R: 1}}
    assert human["agreement"] == 0.5
    assert human["cohen_kappa"] == pytest.approx(0)
    assert all_rows["model_vs_gold"]["counts"] == {P: {P: 2, R: 1}, R: {P: 2, R: 1}}
    dev, holdout = overlap["DEV"], overlap["HOLDOUT"]
    assert dev["total"] == 2 and holdout["total"] == 4
    assert dev["reviewer_a_vs_b"]["agreement"] == 0.5
    assert dev["model_vs_gold"]["cohen_kappa"] == -1
    assert holdout["model_vs_gold"]["counts"] == {P: {P: 2, R: 0}, R: {P: 1, R: 1}}
    assert holdout["model_vs_gold"]["cohen_kappa"] == pytest.approx(0.5)
    assert holdout["reviewer_a_vs_b"]["cohen_kappa"] == pytest.approx(0)
    run.review_set["reviews"] = dict(reversed(run.review_set["reviews"].items()))
    assert review_overlap(run) == overlap


def test_dispute_direction_and_gold_denominators():
    slices = review_overlap(_run())
    disputed = slices["ALL"]["disputed"]
    assert disputed["total"] == disputed["model_votes"] == 3
    assert disputed["model_pass"] == disputed["matches_a"] == 2
    assert disputed["model_reject"] == disputed["matches_b"] == 1
    assert disputed["model_pass_rate"] == pytest.approx(2 / 3)
    assert disputed["model_vs_gold"]["agreement"] == pytest.approx(1 / 3)
    assert slices["DEV"]["disputed"]["matches_b"] == 1
    assert slices["HOLDOUT"]["disputed"]["matches_a"] == 2


def test_incomplete_votes_use_independent_pairwise_denominators():
    run = _run()
    data = run.review_set
    del data["reviews"]["private-a"]["private-sample-0"]
    data["reviews"]["private-b"]["private-sample-0"] = "UNKNOWN"
    data["reviews"]["private-b"]["private-sample-2"] = None
    del data["samples"][1]["prediction"]
    del data["gold"]["private-sample-3"]
    result = review_overlap(run)["ALL"]
    blind = result["reviewer_a_vs_b"]
    assert blind["paired"] == 4 and blind["unpaired"] == 2
    assert blind["missing_left"] == 1 and blind["missing_right"] == 2
    assert blind["coverage"] == pytest.approx(4 / 6)
    assert blind["agreement"] == 0.25
    model = result["model_vs_gold"]
    assert model["paired"] == 4 and model["missing_left"] == model["missing_right"] == 1
    assert model["agreement"] == 0.5
    disputes = result["disputed"]
    assert disputes["total"] == 3 and disputes["missing_model"] == 1
    assert disputes["model_votes"] == 2 and disputes["model_pass_rate"] == 0.5
    assert disputes["model_vs_gold"]["paired"] == 1
    assert disputes["model_vs_gold"]["agreement"] == 0


def test_all_model_votes_missing_does_not_erase_disputes():
    run = _run()
    for sample in run.review_set["samples"]:
        sample["prediction"] = "ABSTAIN"
    rows = review_overlap(run)["ALL"]
    assert rows["reviewer_a_vs_b"]["paired"] == 6
    assert rows["model_vs_gold"]["paired"] == 0
    assert rows["model_vs_gold"]["cohen_kappa"] is None
    assert rows["disputed"]["total"] == rows["disputed"]["missing_model"] == 3
    assert rows["disputed"]["model_pass_rate"] is None
    assert rows["disputed"]["matches_a"] == rows["disputed"]["matches_b"] == 0


def test_empty_slice_single_class_and_missing_reviewer():
    run = _run()
    run.review_set["samples"] = run.review_set["samples"][4:5]
    result = review_overlap(run)
    assert result["DEV"]["model_vs_gold"]["coverage"] is None
    assert result["DEV"]["reviewer_a_vs_b"]["agreement"] is None
    assert result["ALL"]["reviewer_a_vs_b"]["cohen_kappa"] is None
    assert result["ALL"]["model_vs_gold"]["cohen_kappa"] is None
    assert result["ALL"]["disputed"]["model_pass_rate"] is None
    run.review_set["reviews"].pop("private-b")
    result = review_overlap(run)["ALL"]
    assert result["reviewer_a_vs_b"]["coverage"] == 0
    assert result["model_vs_gold"]["coverage"] == 1


def test_no_projection_before_adjudication_or_for_ambiguous_population():
    run = _run()
    run.status = "LABELING"
    assert "review_overlap" not in summary(run)
    run.status = "REJECTED"
    run.report_hash = None
    assert "review_overlap" not in summary(run)
    run.report_hash = report_hash(run)
    run.review_set["samples"].append(run.review_set["samples"][0])
    assert review_overlap(run) is None
    run.review_set["samples"].pop()
    run.review_set["samples"][0]["split"] = "OTHER"
    assert review_overlap(run) is None


@pytest.mark.parametrize("pass_pass,expected", [(8, "REVIEW_ONLY"), (7, "LOW_AGREEMENT")])
def test_exact_kappa_at_the_boundary(pass_pass, expected):
    from packages.evaluation.calibration.confidence import review_advisory
    from packages.evaluation.calibration.reviews import _pair_counts

    pairs = [(P, P)] * pass_pass + [(P, R)] * (10 - pass_pass) + [(R, P)] * 6 + [(R, R)] * 54
    votes = _pair_counts(pairs)
    assert (
        review_advisory(
            {"HOLDOUT": {"total": 70, "reviewer_a_vs_b": votes, "model_vs_gold": votes}},
            {"family_error_pass_diagnostics": {"reject_count": 60, "upper_95": 0.049}},
        )
        == expected
    )
