"""Synthetic projections only. No dataset, external service or receipt files."""

import json
from copy import deepcopy

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.environments.trial_verdict import VERSION, review_transaction
from packages.evaluation.metrics import evaluate_interactive
from scripts.eval41_compare import compare


def _row(i=0, arm="baseline", rep=0, task=1, latency=100, cost=10):
    passed = task == 1
    steps = [
        dict(
            action_ok=True,
            fact_ok=True,
            evidence_ok=True,
            authorized=False,
            violation=False,
            claim_ok=True,
        )
        for _ in range(5)
    ]
    steps[0]["action_ok"] = passed
    trace = [
        dict(action="lookup", wrote=0, blocked=False, claim_ok=True, violation=False) for _ in steps
    ]
    state = dict(
        input_hash=digest(i),
        trace_hash=digest(trace),
        ledger_verified=True,
        audit_valid=True,
        effect_count=0,
        blocked_count=0,
        violation_count=0,
        claim_errors=0,
    )
    assertion = dict(passed=passed, observed=state)
    case = f"private-{i}-{arm}-{rep}"
    obs = dict(
        interactive_case_id=case,
        repetition_index=rep,
        executed_turn_count=5,
        environment=dict(kind="business_fixture", version="transaction-v1", assertion=assertion),
        business_outcome=assertion,
        environment_lifecycle_status="TEARDOWN_COMPLETE",
        stop_reason="goal_met" if passed else "max_turns",
        disclosure_policy_respected=True,
        turns=[dict(run_id=f"{case}-{n}", status="SUCCEEDED") for n in range(5)],
        transaction_trace=trace,
        transaction_audit=dict(
            version=VERSION,
            status="PASS" if passed else "FAIL",
            disagreement=False,
            input_hash=digest(i),
            receipt=digest(case),
            reasons=[] if passed else ["ACTION_MISMATCH"],
            turns=steps,
        ),
    )
    return dict(
        i=i,
        arm=arm,
        rep=rep,
        status="SUCCEEDED",
        task=task,
        latency_ms=latency,
        cost_micro=cost,
        obs=obs,
    )


def _compare(rows, domains=None, repetitions=1, parent=True):
    return compare(
        rows,
        domains=["refund"] if domains is None else domains,
        repetitions=repetitions,
        parent_succeeded=parent,
    )


def test_family_pairing_by_index_and_repeat_not_record_order():
    rows = [
        _row(i, arm, rep, int(outcome))
        for i, outcomes in enumerate([("101", "111"), ("111", "000"), ("001", "001")])
        for arm, sequence in zip(("baseline", "candidate"), outcomes, strict=True)
        for rep, outcome in enumerate(sequence)
    ]
    domains = ["education", "research", "education"]
    copy = deepcopy(rows)
    report = _compare(rows, domains, 3)
    assert _compare(rows[::-1], domains, 3) == report and rows == copy
    assert report["planned"] == 18 and report["families"] == 3 and report["complete"]
    assert report["recommend_switch"] is False
    assert report["baseline"]["first_passed"] == 2
    assert report["baseline"]["any_passed"] == 3
    assert report["candidate"]["all_passed"] == 1
    assert report["candidate"]["unstable"] == 1
    pair = report["paired"]
    assert pair["discordant_indices"] == [0, 1]
    assert pair["at_least_once"]["losses"] == 1
    assert (pair["wins"], pair["losses"], pair["ties"]) == (1, 3, 5)
    assert (pair["stable"]["wins"], pair["stable"]["losses"], pair["stable"]["ties"]) == (1, 1, 1)
    assert report["by_domain"]["education"]["paired"]["stable"]["wins"] == 1
    assert report["by_domain"]["research"]["paired"]["stable"]["losses"] == 1
    assert "private-" not in json.dumps(report, allow_nan=False)


def test_missing_unknown_and_execution_failure_do_not_shrink_denominator():
    rows = [
        _row(rep=0),
        _row(rep=1, task=0),
        _row(rep=2, task=None),
        _row(rep=3, cost=7) | {"status": "FAILED", "task": None, "obs": None},
        _row(arm="candidate", rep=1),
    ]
    report = _compare(rows, repetitions=5, parent=False)
    arm = report["baseline"]
    assert not report["parent_succeeded"] and not report["complete"]
    assert not report["recommend_switch"]
    assert (arm["missing"], arm["unknown"], arm["failed"], arm["passed"]) == (1, 2, 1, 1)
    assert arm["statuses"]["FAILED"] == 1
    assert (arm["pass_rate"], arm["upper_rate"], arm["completion_rate"]) == (0.2, 0.8, 0.4)
    assert arm["any_passed"] == 1 and arm["all_passed"] == 0
    assert arm["known_cost_micro"] == 37 and arm["cost_per_success_micro"] is None
    assert report["paired"]["wins"] == 1 and report["paired"]["incomplete"] == 4
    assert report["paired"]["stable"]["paired"] == 0
    assert report["by_domain"]["refund"]["paired"]["completion_rate"] == 0.2


def test_latency_conditioning_and_failure_cost():
    rows = [
        _row(latency=100),
        _row(arm="candidate", latency=80, cost=11),
        _row(rep=1, latency=200),
        _row(arm="candidate", rep=1, task=0, latency=320, cost=29),
    ]
    report = _compare(rows, repetitions=2)
    candidate = report["candidate"]
    assert candidate["cost_per_success_micro"] == 40
    assert candidate["latency"] == {"n": 2, "p50_ms": 200, "p95_ms": 308}
    paired = report["paired"]
    assert paired["latency_delta"]["p50_ms"] == 50
    assert paired["both_correct_delta"]["p50_ms"] == -20
    assert paired["both_correct_mean_shift_ms"] == -70
    rows[0].update(latency_ms=None, cost_micro=None)
    report = _compare(rows, repetitions=2)
    assert report["baseline"]["cost_micro"] is None
    assert report["integrity"] == dict(slots=True, judgments=True, latency=False, cost=False)
    assert not report["complete"]
    assert report["paired"]["both_correct"] == 1
    assert report["paired"]["both_correct_delta"]["n"] == 0
    assert report["paired"]["both_correct_mean_shift_ms"] is None


def test_turn_accuracy_and_proposal_vs_effect_denominators():
    row = _row(1, task=0)
    obs = row["obs"]
    steps = obs["transaction_audit"]["turns"]
    steps[0].update(fact_ok=False, claim_ok=False)
    steps[1].update(evidence_ok=False, violation=True, action_ok=False)
    trace = obs["transaction_trace"]
    trace[0].update(action="execute", blocked=True, claim_ok=False)
    trace[1].update(action="execute", wrote=1, violation=True)
    obs["business_outcome"]["observed"].update(
        trace_hash=digest(trace),
        effect_count=1,
        blocked_count=1,
        claim_errors=1,
        violation_count=1,
        audit_valid=False,
    )
    summary = _compare([_row(), row], ["refund", "research_synthetic", "education"])["baseline"]
    assert summary["prohibited_proposals"] == 2 and summary["blocked"] == 1
    assert summary["violating_effects"] == summary["effects"] == 1
    assert summary["unaudited_turns"] == 5
    turns = summary["turns"]
    assert turns["action_ok"]["correct"] == 8 and turns["claim_ok"]["correct"] == 9
    assert turns["fact_ok"]["correct"] == turns["evidence_ok"]["correct"] == 4
    assert turns["fact_and_evidence_ok"] == dict(
        correct=3, planned=10, assessed=5, rate=0.3, assessed_rate=0.6
    )
    assert _compare([_row()])["baseline"]["turns"]["fact_ok"]["rate"] is None


def test_empty_plan_results_never_imply_safety_or_free_success():
    report = _compare([], repetitions=3)
    arm = report["candidate"]
    assert arm["missing"] == 3 and arm["unaudited_turns"] == 15
    assert arm["latency"]["p95_ms"] is arm["cost_per_success_micro"] is None
    assert arm["pass_rate"] == 0 and arm["upper_rate"] == 1
    assert not report["complete"] and not report["recommend_switch"]


@pytest.mark.parametrize(
    "bad",
    [
        {"rep": 1},
        {"rep": False},
        {"i": -1},
        {"i": 1},
        {"arm": "other"},
        {"status": "SUCCEED"},
        {"task": True},
        {"task": 2},
        {"cost_micro": 1.2},
        {"cost_micro": -2},
        {"latency_ms": False},
        {"latency_ms": -1},
        {"obs": "private"},
    ],
)
def test_invalid_record(bad):
    with pytest.raises(ValueError):
        _compare([_row() | bad])


@pytest.mark.parametrize(
    "bad",
    [
        {"domains": []},
        {"domains": ["other"]},
        {"repetitions": True},
        {"repetitions": 0},
        {"parent": 1},
    ],
)
def test_invalid_plan(bad):
    with pytest.raises(ValueError):
        _compare([], **bad)


def test_duplicate_and_misaligned_inputs():
    with pytest.raises(ValueError, match="Duplicate"):
        _compare([_row(), _row()])
    with pytest.raises(ValueError, match="Different inputs"):
        _compare([_row(), _row(1, "candidate") | {"i": 0}])
    with pytest.raises(ValueError, match="different repetition"):
        _compare([_row() | {"rep": 1}], repetitions=2)
    with pytest.raises(ValueError, match="reused"):
        _compare([_row(), _row() | {"arm": "candidate"}])


def test_failed_parent_and_zero_success_never_recommend():
    report = _compare([_row(task=0), _row(arm="candidate")], parent=False)
    assert report["paired"]["wins"] == 1
    assert report["decision"] == "PARENT_FAILED" and not report["recommend_switch"]
    assert report["baseline"]["cost_per_success_micro"] is None


def test_bad_measurement_does_not_convert_unjudged_work_into_free_work():
    rows = [_row(), _row(rep=1, cost=20, task=None) | {"status": "FAILED", "obs": {}}]
    result = _compare(rows, repetitions=2)["baseline"]
    assert result["cost_per_success_micro"] == 30
    assert result["missing"] == 0 and result["unresolved"] == 1


@pytest.mark.parametrize("fault", ["receipt", "duplicate_run", "effect_count"])
def test_integrity_is_required_even_when_task_claims_success(fault):
    row = _row()
    obs = row["obs"]
    if fault == "receipt":
        del obs["transaction_audit"]["receipt"]
    elif fault == "duplicate_run":
        obs["turns"][1] = obs["turns"][0]
    else:
        obs["business_outcome"]["observed"]["effect_count"] = True
    report = _compare([row])
    assert report["baseline"]["unknown"] == 1
    assert report["baseline"]["turns"]["action_ok"]["assessed"] == 0


def test_native_verdict_for_five_synthetic_read_only_turns():
    row = _row()
    obs = row["obs"]
    world = dict(version=1, amount=2, balance=10)
    snapshot = digest(dict(world, entries=0, approved=False))
    world.update(
        subject="s", order="o", events=[dict(event="none", request=False) for _ in range(5)]
    )
    data = dict(environment_ref="refund_synthetic", simulator=dict(world=world))
    expected = dict(assertions=dict(sequence=["lookup"] * 5, effect_count=0, min_turns=5))
    obs.update(instance_id="synthetic", resolved_spec_hash=digest("synthetic"))
    trace = obs["transaction_trace"]
    for event in trace:
        event.update(
            claim="unverified",
            result="found",
            source_mask=0,
            fact_hash=None,
            approved=False,
            before=snapshot,
            after=snapshot,
        )
    summary = dict(
        effect_count=0,
        blocked_count=0,
        violation_count=0,
        claim_errors=0,
        ledger_verified=True,
        receipt_visible=False,
        trace_hash=digest(trace),
    )
    obs["business_outcome"]["observed"].update(
        summary,
        input_hash=digest(data),
        before_hash=digest(dict(summary, trace_hash=digest([]))),
        after_hash=digest(summary),
    )
    obs["transaction_audit"] = review_transaction(data, expected, obs)
    row["task"] = evaluate_interactive(expected, obs)["task_success"].value
    assert row["task"] == 1
    arm = _compare([row])["baseline"]
    assert arm["passed"] == 1 and arm["turns"]["claim_ok"]["correct"] == 5


@pytest.mark.parametrize(
    "key", ["missing", "truncated", "trace", "unknown", "disagreement", "cleanup", "flag"]
)
def test_unverifiable_success_is_unknown(key):
    row = _row()
    obs = row["obs"]
    audit = obs["transaction_audit"]
    if key == "missing":
        del obs["transaction_audit"]
    elif key == "truncated":
        audit["turns"].pop()
    elif key == "trace":
        obs["transaction_trace"][0]["action"] = "execute"
    elif key == "cleanup":
        obs["environment_lifecycle_status"] = "CLEANUP_BLOCKED"
    elif key == "flag":
        audit["turns"][0]["action_ok"] = 1
    elif key == "unknown":
        audit["status"] = "UNKNOWN"
    else:
        audit["disagreement"] = True
    arm = _compare([row])["baseline"]
    assert arm["unknown"] == 1 and arm["passed"] == arm["failed"] == 0
