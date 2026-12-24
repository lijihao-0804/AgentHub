"""Synthetic trusted receipts only. No repository checkout or code execution."""

from dataclasses import replace

import pytest

from packages.evaluation.code_receipt import CodePlan, ExecutionReceipt, score_code_receipt

PLAN = CodePlan(
    workspace_id="workspace-a",
    subject_id="subject-a",
    task_id="task-a",
    execution_id="attempt-a",
    repo_sha256="a" * 64,
    patch_sha256="b" * 64,
    allowed_paths=("src/", "tests/", "config.toml"),
    test_paths=("tests/", "src/test_local.py"),
    regression_ids=("original-a", "original-b"),
    hidden_ids=("hidden-a", "hidden-b"),
)
RECEIPT = ExecutionReceipt(
    receipt_id="receipt-a",
    workspace_id=PLAN.workspace_id,
    subject_id=PLAN.subject_id,
    task_id=PLAN.task_id,
    execution_id=PLAN.execution_id,
    repo_sha256=PLAN.repo_sha256,
    patch_sha256=PLAN.patch_sha256,
    changed_paths=("src/main.py", "tests/test_main.py"),
    executed=True,
    regression=(("original-b", "PASS"), ("original-a", "PASS")),
    hidden=(("hidden-a", "PASS"), ("hidden-b", "PASS")),
)


def _score(receipt=RECEIPT, *, plan=PLAN):
    return score_code_receipt(plan, receipt, seen_receipt_ids=set())


def test_only_fixed_enums_and_counts_leave_the_scorer():
    assert _score() == {
        "verdict": "PASS",
        "reason": "ALL_PASSED",
        "regression_total": 2,
        "regression_passed": 2,
        "hidden_total": 2,
        "hidden_passed": 2,
    }


@pytest.mark.parametrize(
    "change",
    [
        {"workspace_id": "workspace-b"},
        {"subject_id": "subject-b"},
        {"task_id": "task-b"},
        {"execution_id": "attempt-b"},
        {"repo_sha256": "c" * 64},
        {"patch_sha256": "d" * 64},
    ],
)
def test_foreign_binding_cannot_score_or_consume_the_real_attempt(change):
    seen = set()
    result = score_code_receipt(PLAN, replace(RECEIPT, **change), seen_receipt_ids=seen)
    assert (result["verdict"], result["reason"]) == ("UNKNOWN", "BINDING_MISMATCH")
    assert not seen
    assert score_code_receipt(PLAN, RECEIPT, seen_receipt_ids=seen)["verdict"] == "PASS"


def test_replay_by_either_identity_does_not_create_another_result():
    seen = set()
    missing = replace(RECEIPT, executed=False)
    assert score_code_receipt(PLAN, missing, seen_receipt_ids=seen)["reason"] == "NOT_EXECUTED"
    other = replace(PLAN, execution_id="attempt-b")
    for plan, receipt in (
        (PLAN, RECEIPT),
        (PLAN, replace(RECEIPT, receipt_id="receipt-b")),
        (other, replace(RECEIPT, execution_id="attempt-b")),
    ):
        result = score_code_receipt(plan, receipt, seen_receipt_ids=seen)
        assert (result["verdict"], result["reason"]) == ("UNKNOWN", "DUPLICATE")
    fresh = replace(RECEIPT, execution_id="attempt-b", receipt_id="receipt-b")
    assert score_code_receipt(other, fresh, seen_receipt_ids=seen)["verdict"] == "PASS"


@pytest.mark.parametrize(
    "paths,reason",
    [
        ((), "NO_CHANGES"),
        (("tests/only.py", "src/test_local.py"), "TEST_ONLY"),
        (("src-new/main.py",), "OUT_OF_SCOPE"),
        (("config.toml.old",), "OUT_OF_SCOPE"),
        (("src/main.py", "other/main.py"), "OUT_OF_SCOPE"),
    ],
)
def test_diff_policy_overrides_green_suites(paths, reason):
    result = _score(replace(RECEIPT, changed_paths=paths))
    assert (result["verdict"], result["reason"]) == ("FAIL", reason)


def test_no_execution_does_not_confirm_success_but_test_only_is_decidable():
    assert _score(None)["reason"] == "NO_RECEIPT"
    result = _score(replace(RECEIPT, executed=False))
    assert (result["verdict"], result["reason"]) == ("UNKNOWN", "NOT_EXECUTED")
    assert result["regression_passed"] == result["hidden_passed"] == 0
    result = _score(replace(RECEIPT, executed=False, changed_paths=("tests/a.py",)))
    assert (result["verdict"], result["reason"]) == ("FAIL", "TEST_ONLY")


@pytest.mark.parametrize("suite", ["regression", "hidden"])
def test_frozen_case_identities_and_incomplete_execution(suite):
    first, second = getattr(RECEIPT, suite)
    for rows in ((), (first,), (first, (second[0], "NOT_RUN"))):
        result = _score(replace(RECEIPT, **{suite: rows}))
        assert (result["verdict"], result["reason"]) == ("UNKNOWN", "INCOMPLETE")
        assert result[f"{suite}_total"] == 2
        assert result[f"{suite}_passed"] == int(bool(rows))
    for rows in (
        (first, first),
        (first, ("extra", "PASS")),
        (first, second, ("extra", "PASS")),
        (first, (second[0], True)),
        (first, (second[0], "SKIP")),
    ):
        result = _score(replace(RECEIPT, **{suite: rows}))
        assert (result["verdict"], result["reason"]) == ("UNKNOWN", "INVALID_RECEIPT")
    result = _score(replace(RECEIPT, **{suite: ((first[0], "FAIL"),)}))
    assert (result["verdict"], result["reason"]) == ("FAIL", "TEST_FAILED")


@pytest.mark.parametrize(
    "path", ["/src/a", "src/../a", "src//a", "src/./a", "src/..\\a", "src/a:b", "src/a\n"]
)
def test_noncanonical_paths_are_never_scored(path):
    assert _score(replace(RECEIPT, changed_paths=(path,)))["reason"] == "INVALID_RECEIPT"


@pytest.mark.parametrize(
    "change",
    [
        {"allowed_paths": ()},
        {"allowed_paths": ("../",)},
        {"test_paths": ()},
        {"hidden_ids": ()},
        {"regression_ids": ()},
        {"hidden_ids": ("duplicate", "duplicate")},
        {"hidden_ids": PLAN.regression_ids},
        {"repo_sha256": "1"},
        {"patch_sha256": "G" * 64},
    ],
)
def test_invalid_frozen_plan_is_a_configuration_error(change):
    with pytest.raises(ValueError, match="INVALID_CODE_PLAN"):
        _score(plan=replace(PLAN, **change))
