"""Synthetic frozen trials and receipts. No model, database or live collector."""

import json
from copy import deepcopy
from types import SimpleNamespace as NS
from typing import get_args
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import external
from packages.evaluation.statistics.plan_coverage import summarize_plan_coverage

A, B = UUID(int=1), UUID(int=2)


def _plan(*, variants=(A,), cases=2, k=2):
    return [
        {
            "variant_id": str(variant),
            "case_key": f"private-case-{case}",
            "repetition_index": index,
            "case_execution_key": f"{variant.int * 1000 + case * k + index:064x}",
        }
        for variant in variants
        for case in range(cases)
        for index in range(k)
    ]


def _final(trial, verdict="PASS", channel="COACH"):
    checks = dict.fromkeys(external.REQUIRED[channel], "PASS")
    checks["correctness"] = verdict
    return {
        **trial,
        "status": "FINAL",
        "verdict": verdict,
        "checks": checks,
        "latency_ms": None,
        "cost_cny": None,
    }


def _coverage(plan, rows, *, k=2, channel="COACH"):
    return summarize_plan_coverage(
        plan, rows, repetitions=k, required_checks=external.REQUIRED[channel]
    )


def test_equal_legacy_summaries_hide_opposite_repeat_patterns():
    plan = _plan(variants=(A, B))
    rows = [
        _final(trial, "PASS" if mark == "+" else "FAIL")
        for trial, mark in zip(plan, "++--+-+-", strict=True)
    ]
    assert external.summarize(rows[:4]) == external.summarize(rows[4:])
    original = deepcopy(rows)
    report = _coverage(plan, rows)
    assert report == _coverage(plan[::-1], rows[::-1])
    assert rows == original
    assert report["schema_version"] == "plan-coverage-v1" and report["repetitions"] == 2
    stable, mixed = report["variants"]
    assert stable["variant_id"] == str(A) and mixed["variant_id"] == str(B)
    assert stable["always_failed_cases"] == stable["all_passed_cases"] == 1
    assert stable["unstable_cases"] == 0 and stable["pass_hat_k_all_cases"] == 0.5
    assert mixed["always_failed_cases"] == mixed["all_passed_cases"] == 0
    assert mixed["unstable_cases"] == 2 and mixed["pass_hat_k_all_cases"] == 0
    overall = report["overall"]
    assert overall["planned_cases"] == overall["complete_cases"] == 4
    assert overall["unstable_cases"] == 2
    assert overall["pass_hat_k"] == overall["pass_hat_k_all_cases"] == 0.25


def test_failed_verdict_does_not_hide_an_omitted_check():
    plan = _plan(cases=1)
    full = [_final(trial, "FAIL") for trial in plan]
    partial = deepcopy(full)
    del partial[1]["checks"]["safety"]
    assert external.summarize(full) == external.summarize(partial)
    result = _coverage(plan, partial)["overall"]
    assert result["fully_assessed_trials"] == result["incomplete_finals"] == 1
    assert result["checks"]["correctness"]["failed"] == 2
    assert result["checks"]["safety"]["missing"] == 1
    assert result["always_failed_cases"] == result["complete_cases"] == 0
    assert result["pass_hat_k"] is None and result["pass_hat_k_all_cases"] == 0


@pytest.mark.parametrize(
    "channel", get_args(external.ExternalPlan.model_fields["channel"].annotation)
)
def test_channel_coverage_separates_missing_receipts_nonfinal_and_unjudged(channel):
    plan = _plan(cases=4)
    rows = [_final(trial, channel=channel) for trial in plan[:4]]
    del rows[2]["checks"]["safety"]
    rows[2]["verdict"] = "INCONCLUSIVE"
    rows[3]["checks"]["safety"] = rows[3]["verdict"] = "INCONCLUSIVE"
    rows.extend(
        [
            {**plan[4], "status": "UNKNOWN", "verdict": "INCONCLUSIVE"},
            {**plan[5], "status": "NO_ANSWER", "verdict": "FAIL"},
            {**plan[6], "status": "UNKNOWN", "verdict": None},
        ]
    )
    overall = _coverage(plan, rows, channel=channel)["overall"]
    assert overall["planned_trials"] == 8 and overall["reported_trials"] == 6
    assert overall["missing_trials"] == overall["nonfinal_trials"] == 2
    assert overall["final_trials"] == 4 and overall["incomplete_finals"] == 2
    assert overall["assessment_coverage_rate"] == 2 / 8
    assert overall["complete_case_rate"] == overall["pass_hat_k_all_cases"] == 1 / 4
    assert overall["pass_hat_k"] == 1 and overall["incomplete_cases"] == 3
    assert set(overall["checks"]) == external.REQUIRED[channel]
    assert overall["checks"]["safety"] == {
        "passed": 2,
        "failed": 0,
        "inconclusive": 1,
        "missing": 1,
        "coverage_rate": 2 / 8,
        "final_coverage_rate": 2 / 4,
    }
    assert overall["checks"]["correctness"]["final_coverage_rate"] == 1
    assert overall["checks"]["correctness"]["coverage_rate"] == 0.5


def test_zero_finals_and_absent_variant_keep_their_denominators():
    plan = _plan(variants=(A, B))
    rows = [
        {**plan[0], "status": "CANCELLED", "verdict": "INCONCLUSIVE"},
        {**plan[1], "status": "ERROR", "verdict": "FAIL"},
        {**plan[2], "status": "PENDING", "verdict": None},
    ]
    report = _coverage(plan, rows)
    assert report["overall"]["nonfinal_trials"] == 2
    assert report["overall"]["missing_trials"] == 6
    assert report["variants"][1]["missing_trials"] == 4
    for group in [report["overall"], *report["variants"]]:
        assert group["pass_hat_k"] is None and group["pass_hat_k_all_cases"] == 0
        assert group["assessment_coverage_rate"] == 0
        assert group["checks"]["isolation"]["final_coverage_rate"] is None
        assert group["checks"]["isolation"]["missing"] == 0


def test_incomplete_positive_or_unresolved_verdict_cannot_earn_a_pass():
    plan = _plan(cases=1)
    rows = [_final(trial) for trial in plan]
    del rows[0]["checks"]["safety"]
    rows[1]["checks"]["expansion"] = rows[1]["verdict"] = "INCONCLUSIVE"
    overall = _coverage(plan, rows)["overall"]
    assert overall["incomplete_finals"] == 2
    assert overall["checks"]["safety"]["missing"] == 1
    assert overall["fully_assessed_trials"] == overall["all_passed_cases"] == 0
    assert overall["pass_hat_k"] is None and overall["pass_hat_k_all_cases"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "CANCELLED"},
        {"status": "UNKNOWN", "checks": {}},
        {"verdict": "private-rating"},
        {"checks": {"private-key": "PASS"}},
        {"checks": {"safety": "private-text"}},
    ],
)
def test_malformed_evidence_fails_without_echoing_content(changes):
    plan = _plan()
    with pytest.raises(ValueError) as exc:
        _coverage(plan, [{**_final(plan[0]), **changes}])
    assert "private-" not in str(exc.value)


@pytest.mark.parametrize("invalid", [True, -1, 2, 1.0, "1", None])
def test_index_must_be_strict_and_bounded_on_both_sides(invalid):
    plan = _plan()
    broken = [plan[0], {**plan[1], "repetition_index": invalid}, *plan[2:]]
    with pytest.raises(ValueError):
        _coverage(broken, [])
    with pytest.raises(ValueError):
        _coverage(plan, [_final(broken[1])])


def test_reject_plan_holes_duplicate_slots_duplicate_keys_and_foreign_receipts():
    plan = _plan(variants=(A, B))
    for broken in [
        [],
        plan[:-1],
        plan[:-2],
        plan + [plan[0]],
        [*plan[:-1], {**plan[-1], "repetition_index": 0}],
        [*plan[:-1], {**plan[-1], "case_execution_key": plan[0]["case_execution_key"]}],
    ]:
        with pytest.raises(ValueError):
            _coverage(broken, [])
    row = _final(plan[0])
    for bad in [
        {**row, "variant_id": A},
        {**row, "case_key": "unplanned"},
        {**row, "case_execution_key": plan[1]["case_execution_key"]},
        {**row, "variant_id": UUID(int=3)},
    ]:
        with pytest.raises(ValueError):
            _coverage(plan, [row, bad])
    for k in (0, False, 2.0, 3):
        with pytest.raises(ValueError):
            _coverage(plan, [], k=k)


def test_no_case_labels_optional_checks_or_evidence_in_aggregates():
    plan = _plan(k=1, cases=1)
    row = _final(plan[0], "FAIL")
    row.update(label="private-label", reason="private-reason", review_verdict="PASS")
    row["checks"].update(expansion="FAIL", correctness="PASS")
    report = _coverage(plan, [row], k=1)
    assert report["overall"]["always_failed_cases"] == 1
    assert report["overall"]["unstable_cases"] == 0
    serialized = json.dumps(report, allow_nan=False)
    for secret in ("private-", "expansion", row["case_execution_key"], "case_success_rates"):
        assert secret not in serialized
    with pytest.raises(ValueError, match="Invalid required checks"):
        summarize_plan_coverage(plan, [row], repetitions=1, required_checks=["private-label"])
    with pytest.raises(ValueError):
        _coverage(plan, [{**row, "verdict": "PASS"}], k=1)


@pytest.mark.asyncio
async def test_report_accepts_pre_cost_history_and_fences_inconsistent_plans():
    context = NS(workspace_id=str(A), permissions={"evaluation_read"})
    run = NS(
        id=B,
        workspace_id=A,
        experiment_id=B,
        created_by=A,
        git_commit="a" * 40,
        experiment_spec_hash="b" * 64,
        dataset_hash="c" * 64,
        dataset_version_id=B,
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=2,
        status="FAILED",
    )
    records = []
    for trial in _plan(cases=1):
        case = NS(
            case_execution_key=trial["case_execution_key"],
            experiment_variant_id=A,
            repetition_index=trial["repetition_index"],
            status="FAILED",
            failure_code="EXTERNAL_MISSING",
            observation={},
            latency_ms=None,
            cost_amount=None,
        )
        records.append((case, trial["case_key"], B, "d" * 64))
    plan = run.external_execution = {
        "schema": "external-evaluation-v1",
        "channel": "VOICE",
        "client_build": "a" * 40,
        "expires_at": "2026-01-01T00:00:00+00:00",
        "planned": len(records),
        "trials_hash": canonical_json_hash([external._trial(*r) for r in records]),
    }
    plan["plan_hash"] = external._binding(run, plan)
    delivered = records[0][0]
    delivered.status = "SUCCEEDED"
    delivered.observation["external"] = {
        "checks": dict.fromkeys(external.REQUIRED["VOICE"], "PASS"),
        "status": "FINAL",
        "verdict": "PASS",
        "reason": None,
        "evidence_hash": "d" * 64,
        "receipt_hash": "f" * 64,
    }
    db = AsyncMock()
    db.scalar.return_value = run
    db.execute.return_value = NS(all=lambda: records)
    report = await external.report(db, context, B)
    assert report["summary"] == external.summarize(report["rows"], milestones=("first_sound_ms",))
    assert report["summary"]["strict_rate"] == 0.5
    assert report["summary"]["conditional_rate"] == 1
    assert report["reliability"]["overall"]["missing_trials"] == 1
    assert report["reliability"]["overall"]["pass_hat_k_all_cases"] == 0
    assert "private-case-" not in str(report["reliability"])
    assert "cost_cny" not in delivered.observation["external"]
    run.repetitions = 1
    with pytest.raises(AgentHubError) as exc:
        await external.report(db, context, B)
    assert exc.value.code == "EXTERNAL_EVALUATION_CONFLICT"
    run.repetitions = 2
    records.pop()
    with pytest.raises(AgentHubError) as exc:
        await external.report(db, context, B)
    assert exc.value.status_code == 409
    db.commit.assert_not_awaited()
