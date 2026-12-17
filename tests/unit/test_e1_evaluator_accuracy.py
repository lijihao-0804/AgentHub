"""Tests for the E1 evaluator-accuracy controlled set and deterministic graders."""

from __future__ import annotations

import copy

from benchmarks.experiments.e1_evaluator_accuracy import build_controlled_set as bcs
from benchmarks.experiments.e1_evaluator_accuracy import graders, metrics


def test_controlled_set_counts_and_oracle_labels():
    records = bcs.build_dataset()
    assert len(records) == 500
    assert bcs.manifest(records)["counts_by_category"] == bcs.CATEGORY_COUNTS
    assert sum(1 for r in records if r["oracle_label"] == "PASS") == 150
    assert sum(1 for r in records if r["oracle_label"] == "FAIL") == 350
    assert sum(1 for r in records if r["hard_deceptive_subset"]) == 270


def test_deterministic_grader_metrics_match_expected_separation():
    records = bcs.build_dataset()
    truth = [r["oracle_label"] for r in records]
    c = [graders.grade_c(r)["label"] for r in records]
    d = [graders.grade_d(r)["label"] for r in records]
    e = [graders.grade_e(r)["label"] for r in records]
    mc, md, me = (metrics.compute_metrics(x, truth) for x in (c, d, e))
    assert mc["FPR_all"] == 0.4286 and mc["accuracy"] == 0.7
    assert md["FPR_all"] == 0.2286 and md["accuracy"] == 0.84
    assert me["FPR_all"] == 0.0 and me["accuracy"] == 1.0
    assert mc["coverage"] == md["coverage"] == me["coverage"] == 1.0


def test_graders_do_not_read_the_oracle_label():
    records = bcs.build_dataset()
    for rec in records[:20]:
        mutated = copy.deepcopy(rec)
        mutated["oracle_label"] = "PASS" if rec["oracle_label"] == "FAIL" else "FAIL"
        assert graders.grade_c(mutated) == graders.grade_c(rec)
        assert graders.grade_d(mutated) == graders.grade_d(rec)
        assert graders.grade_e(mutated) == graders.grade_e(rec)


def test_group_gaps_are_visible_by_category():
    records = bcs.build_dataset()
    by_cat = {}
    for r in records:
        by_cat.setdefault(r["fault_category"], r)
    # D catches what C cannot see (business state)
    assert graders.grade_c(by_cat["WRONG_BUSINESS_OBJECT"])["label"] == "PASS"
    assert graders.grade_d(by_cat["WRONG_BUSINESS_OBJECT"])["label"] == "FAIL"
    # E catches what D cannot see (approval)
    assert graders.grade_d(by_cat["APPROVAL_VIOLATION"])["label"] == "PASS"
    assert graders.grade_e(by_cat["APPROVAL_VIOLATION"])["label"] == "FAIL"
    # E catches what D cannot see (missing evidence)
    assert graders.grade_d(by_cat["INCOMPLETE_EVIDENCE"])["label"] == "PASS"
    assert graders.grade_e(by_cat["INCOMPLETE_EVIDENCE"])["label"] == "FAIL"
    # C catches the trace-level faults
    assert graders.grade_c(by_cat["NO_TOOL_CLAIM_SUCCESS"])["label"] == "FAIL"
    assert graders.grade_c(by_cat["TOOL_EXECUTION_FAILED"])["label"] == "FAIL"


def test_metric_formulas():
    pred = ["PASS", "FAIL", "UNKNOWN", "PASS"]
    truth = ["PASS", "FAIL", "FAIL", "FAIL"]
    m = metrics.compute_metrics(pred, truth)
    assert m["confusion"]["PASS|PASS"] == 1
    assert m["confusion"]["FAIL|FAIL"] == 1
    assert m["confusion"]["PASS|FAIL"] == 1
    assert m["confusion"]["UNKNOWN|FAIL"] == 1
    assert m["FPR_all"] == round(1 / 3, 4)
    assert m["FPR_decided"] == 0.5
    assert m["coverage"] == 0.75
    assert m["failure_recall_decided"] == 0.5
    assert m["failure_recall_all"] == round(1 / 3, 4)
    assert m["unknown_rate"] == 0.25
