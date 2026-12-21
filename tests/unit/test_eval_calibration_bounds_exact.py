"""Exact binomial diagnostics and compatibility with pre-diagnostic reports."""

from math import comb, fsum
from types import SimpleNamespace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.admission import evaluate_admission
from packages.evaluation.calibration.reviews import measure, report_hash


def _metrics(n, errors):
    return measure(
        {i: "REJECT" for i in range(n)},
        {i: "PASS" if i < errors else "REJECT" for i in range(n)},
    )


@pytest.mark.parametrize(
    ("n", "errors", "expected", "evidence"),
    [
        (0, 0, None, "INSUFFICIENT_SAMPLE"),
        (1, 0, 0.95, "INSUFFICIENT_SAMPLE"),
        (58, 0, 0.05033933833042015, "INSUFFICIENT_SAMPLE"),
        (59, 0, 0.049507609888227, "WITHIN_LIMIT_IF_IID"),
        (2, 1, 0.95**0.5, "OBSERVED_RATE_ABOVE_LIMIT"),
        (500, 1, None, "WITHIN_LIMIT_IF_IID"),
        (500, 250, None, "OBSERVED_RATE_ABOVE_LIMIT"),
        (500, 499, 0.95 ** (1 / 500), "OBSERVED_RATE_ABOVE_LIMIT"),
        (500, 500, 1.0, "OBSERVED_RATE_ABOVE_LIMIT"),
    ],
)
def test_upper_tail(n, errors, expected, evidence):
    metrics = _metrics(n, errors)
    diag = metrics["error_pass_diagnostics"]
    assert diag["assumption"] == "IID_BERNOULLI_UNVERIFIED"
    assert diag["evidence"] == evidence
    assert diag["reference_limit"] == 0.05
    assert diag["reject_count"] == n
    assert diag["error_pass_count"] == errors
    upper = diag["upper_95"]
    if not n:
        assert upper is None and metrics["error_pass_rate"] is None
        return
    if expected is not None:
        assert upper == pytest.approx(expected, abs=1e-13)
    if errors < n:
        # Independent complementary tail check.
        tail = fsum(
            comb(n, i) * upper**i * (1 - upper) ** (n - i) for i in range(errors + 1, n + 1)
        )
        assert tail == pytest.approx(0.95, abs=1e-12)


def test_pre_diagnostics_identity_and_new_report_integrity():
    old = {"count": 2, "accuracy": 1.0, "cohen_kappa": 1.0, "macro_f1": 1.0, "error_pass_rate": 0.0}
    run = SimpleNamespace(
        workspace_id="w",
        id="r",
        rubric_version_id="v",
        judge_config={},
        dataset_hash="d",
        human_labels_version="h",
        method_version="blind-binary-v2",
        review_set={},
        metrics=old.copy(),
    )
    original = canonical_json_hash(
        {
            "workspace": "w",
            "run": "r",
            "rubric": "v",
            "judge": {},
            "dataset": "d",
            "labels": "h",
            "method": "blind-binary-v2",
            "reviews": {},
            "metrics": old,
        }
    )
    assert report_hash(run) == original
    labels = {"a": "PASS", "b": "REJECT"}
    run.metrics = measure(labels, labels)
    assert evaluate_admission(run.metrics) == evaluate_admission(old)
    current = report_hash(run)
    run.metrics["error_pass_diagnostics"]["reject_count"] = 99
    assert current != report_hash(run)
