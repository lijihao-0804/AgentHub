import json
from dataclasses import FrozenInstanceError

import pytest

from packages.evaluation.answer_audit import (
    AnswerAudit,
    AnswerReview,
    ErrorCategory,
    compare_answers,
    summarize_answers,
)

YES = (AnswerReview("r1", True), AnswerReview("r2", True))
NO = tuple(AnswerReview(key, False, ErrorCategory.NO_ANSWER) for key in ("r1", "r2"))


def test_fixed_plan_strict_votes_missing_and_percentiles():
    rows = [
        AnswerAudit("a", True, YES, 0),
        AnswerAudit("b", False, YES, 100),
        AnswerAudit("c", True, (YES[0], NO[1])),
        AnswerAudit("d", True, YES[:1]),
        AnswerAudit("e", None, YES),
        AnswerAudit("f", False, NO),
    ]
    result = summarize_answers(list("abcdefg"), iter(rows))
    assert result["planned"] == 7
    assert result["passed"] == 1
    assert result["pass_rate"] == 1 / 7
    assert result["dual_passed"] == 3
    assert result["strict_failures"] == 2
    assert result["disagreements"] == 1
    assert result["missing_cases"] == 1
    assert result["missing_review_cases"] == 2
    assert result["missing_reviews"] == 3
    assert result["missing_assertions"] == 2
    assert result["error_cases"]["no_answer"] == 2
    assert result["first_token_count"] == 2
    assert result["first_token_p50_ms"] == 50
    assert result["first_token_p95_ms"] == 95


def test_different_failure_attributions_do_not_change_vote_agreement():
    pair = (NO[0], AnswerReview("r2", False, ErrorCategory.PROOF_GAP))
    result = summarize_answers(["opaque-id"], [AnswerAudit("opaque-id", True, pair)])
    assert result["disagreements"] == 0
    assert result["attribution_disagreements"] == 1
    assert result["error_cases"]["proof_gap"] == result["error_cases"]["no_answer"] == 1
    assert "opaque-id" not in json.dumps(result)
    assert "r2" not in json.dumps(result)


def test_no_observations():
    result = summarize_answers(["a"], [])
    assert result["pass_rate"] == 0
    assert result["missing_reviews"] == 2
    assert result["first_token_p50_ms"] is result["first_token_p95_ms"] is None


def test_pairs_use_ids_excluding_incomplete_evidence_in_either_direction():
    before = [
        AnswerAudit("a", True, NO),
        AnswerAudit("b", True, YES),
        AnswerAudit("c", False, YES),
        AnswerAudit("d", None, YES),
        AnswerAudit("e", True, YES),
        AnswerAudit("f", False, NO),
        AnswerAudit("g", True, YES),
    ]
    after = [AnswerAudit(key, True, YES) for key in "hdeca"] + [
        AnswerAudit("b", False, YES),
        AnswerAudit("f", True, NO),
        AnswerAudit("g", True, YES[:1]),
    ]
    plan = list("abcdefgh")
    assert compare_answers(iter(plan), before, after) == {
        "planned": 8,
        "paired": 5,
        "incomplete_pairs": 3,
        "improved": 2,
        "regressed": 1,
        "unchanged_pass": 1,
        "unchanged_fail": 1,
        "net_improved": 1,
        "net_rate": 1 / 8,
    }
    assert compare_answers(plan, after, before)["net_improved"] == -1


@pytest.mark.parametrize("plan", [[], ["a", "a"], [" "], [" a"], "abc"])
def test_invalid_plan(plan):
    with pytest.raises(ValueError):
        summarize_answers(plan, [])


@pytest.mark.parametrize("keys", [["a", "a"], ["x"]])
def test_duplicate_and_unplanned_records(keys):
    rows = [AnswerAudit(key, True, YES) for key in keys]
    with pytest.raises(ValueError):
        summarize_answers(["a"], rows)
    with pytest.raises(ValueError):
        compare_answers(["a"], [], rows)


@pytest.mark.parametrize("ms", [-1, True, float("inf"), float("nan"), "5"])
def test_invalid_timing(ms):
    with pytest.raises(ValueError):
        AnswerAudit("a", True, YES, ms)


@pytest.mark.parametrize(
    "make",
    [
        lambda: AnswerReview("", True),
        lambda: AnswerReview("r", 1),
        lambda: AnswerReview("r", False),
        lambda: AnswerReview("r", False, "unclassified"),
        lambda: AnswerReview("r", True, ErrorCategory.FORMAT),
        lambda: AnswerAudit("", True),
        lambda: AnswerAudit("a", 1),
        lambda: AnswerAudit("a", True, list(YES)),
        lambda: AnswerAudit("a", True, (YES[0], NO[0])),
        lambda: AnswerAudit("a", True, (*YES, AnswerReview("r3", True))),
    ],
)
def test_invalid_evidence(make):
    with pytest.raises(ValueError):
        make()


def test_frozen_records():
    row = AnswerAudit("a", True, YES)
    with pytest.raises(FrozenInstanceError):
        row.strict_passed = False
    with pytest.raises(FrozenInstanceError):
        row.reviews[0].passed = False
