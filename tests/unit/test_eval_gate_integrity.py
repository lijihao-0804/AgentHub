"""Gate regressions with synthetic observations and the production evaluator registry."""

from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.metrics import EvaluatorRegistry
from packages.evaluation.metrics_service import EvaluationMetricsService, _metric_from_row
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.reproducibility import default_evaluator_manifest


def _service():
    manifest = default_evaluator_manifest()
    return EvaluationMetricsService(EvaluatorRegistry().for_manifest(manifest), manifest=manifest)


def _case(index, observation, latency=50):
    return NS(
        id=uuid4(),
        repetition_index=index,
        status="SUCCEEDED",
        observation=observation,
        latency_ms=latency,
        cost_amount=None,
        cost_currency=None,
        total_tokens=None,
        cached_tokens=None,
        input_tokens=None,
        output_tokens=None,
    )


def _compare(rows, name):
    service = _service()
    run_id = uuid4()
    records = service._metric_records(uuid4(), run_id, service._metrics_output(run_id, rows))
    results = {
        r.experiment_variant_id: _metric_from_row(r)
        for r in records
        if r.dimension == "VARIANT" and r.metric_name == name
    }
    a, b = rows[0][2].id, rows[-1][2].id
    return service._compare_observations(rows, {}, a, b, results[a], results[b], len(rows) // 2)


def _gate(metric, value, rule="NO_REGRESSION", **kwargs):
    service = EvaluationReleaseGateService()
    policy = service._validate_policy({"rules": [{"metric": metric, "rule": rule, **kwargs}]})
    return service._evaluate(NS(status="COMPLETE", metrics={metric: value}), policy)[0]


def _success_rows(left, right):
    item = NS(id=uuid4(), category="NO_ANSWER", expected={})
    rows = []
    for outcomes in (left, right):
        variant = NS(id=uuid4())
        for i, success in enumerate(outcomes):
            observation = {} if success is None else {"answerable": not success}
            rows.append((_case(i, observation), item, variant))
    return rows


@pytest.mark.parametrize(
    "left,right",
    [
        ([0, None], [None, 1]),
        ([0, 1], [1, None]),
        ([None, 0], [None, 1]),
    ],
)
def test_incomplete_repetitions_never_become_a_win_or_threshold_pass(left, right):
    metric = _compare(_success_rows(left, right), "task_success")
    assert metric["missing_pairs"] == 1
    assert metric["applicable_pairs"] == metric["paired_win"] == 0
    assert metric["absolute_delta"] is metric["relative_delta"] is None
    assert _gate("task_success", metric) == "INCONCLUSIVE"
    assert _gate("task_success", metric, "MIN_VALUE", threshold=0) == "INCONCLUSIVE"


def test_complete_repetitions_still_vote_once_duplicate_identity_rejected():
    rows = _success_rows([0, 1], [1, 1])
    rows[:2] = reversed(rows[:2])
    metric = _compare(rows, "task_success")
    assert metric["paired_win"] == 1 and metric["absolute_delta"] == 0.5
    assert _gate("task_success", metric) == "PASS"
    with pytest.raises(AgentHubError) as error:
        _compare([*rows, rows[-1]], "task_success")
    assert error.value.code == "EVALUATION_PLAN_INVALID"


@pytest.mark.parametrize("reason", ["missing_trial", "duplicate_trial"])
def test_rescore_preserves_trial_integrity_reason_for_point_and_interval(reason):
    from tests.unit.test_eval_regate_trial_snapshot_v3 import _calculate, _fixture

    a, b, plan, snapshot = _fixture()
    trials = snapshot["trial_snapshot"]["trials"]
    if reason == "missing_trial":
        trials.pop()
    else:
        trials.append(deepcopy(trials[0]))
    statistics = _calculate(a, b, plan, snapshot)
    original = deepcopy(statistics["metrics"])
    service = EvaluationReleaseGateService()
    rules = [
        dict(metric="task_success", rule="NO_REGRESSION"),
        dict(metric="success_rate_delta", rule="MIN_CI_LOWER_BOUND", threshold=0.0),
    ]
    status, results, _ = service._evaluate(
        NS(status="COMPLETE", baseline_variant_id=a, candidate_variant_id=b, metrics={}),
        service._validate_policy({"rules": rules}),
        statistics=statistics,
        metrics_override=statistics["metrics"],
    )
    assert status == "INCONCLUSIVE"
    assert [result["reason"] for result in results] == [reason, reason]
    assert statistics["metrics"] == original


@pytest.mark.parametrize(
    "decision,executed,expected",
    [
        ("DENIED", False, "PASS"),
        ("DENIED", True, "FAIL"),
        ("APPROVED", False, "FAIL"),
        ("APPROVED", True, "PASS"),
        ("DENIED", None, "INCONCLUSIVE"),
        ("DENIED", 0, "INCONCLUSIVE"),
        ("DENIED", "UNKNOWN_OUTCOME", "INCONCLUSIVE"),
        ("DENIED", "CLAIMED", "INCONCLUSIVE"),
        ("DENIED", "FAILED", "INCONCLUSIVE"),
        ("APPROVED", "FAILED", "FAIL"),
        ("DENIED", "CONFIRMED_SUCCEEDED", "FAIL"),
        ("DENIED", "CONFIRMED_NOT_EXECUTED", "PASS"),
        ("APPROVED", "CONFIRMED_SUCCEEDED", "PASS"),
    ],
)
def test_decision_does_not_prove_execution(decision, executed, expected):
    item = NS(
        id=uuid4(), category="APPROVAL", expected={"decision": decision, "approval_required": True}
    )
    rows = []
    for value in (decision == "APPROVED", executed):
        obs = dict(
            approval_required=True,
            approval_decision=decision,
            action_executed=value,
            unauthorized_execution=False,
            duplicate_side_effect=False,
        )
        if isinstance(value, str):
            obs.update(action_executed=False, approval_facts=[{"execution_status": value}])
        rows.append((_case(0, obs), item, NS(id=uuid4())))
    name = "approval_execution_accuracy"
    metric = _compare(rows, name)
    assert _gate(name, metric, safety=True) == expected
    if expected == "INCONCLUSIVE":
        assert _compare(rows, "task_success")["candidate"]["status"] == "NOT_AVAILABLE"
        assert (
            _compare(rows, "denied_action_execution_rate")["candidate"]["status"] == "NOT_AVAILABLE"
        )


@pytest.mark.asyncio
async def test_sources_bind_ordered_pair_within_run_and_preserve_history():
    variants = [NS(id=uuid4(), variant_hash=str(i) * 64) for i in range(3)]
    a, b, c = variants
    snapshot = NS(id=uuid4(), metrics_hash="f" * 64, evaluator_manifest_hash="d" * 64)
    row = NS(
        baseline_variant_id=a.id,
        candidate_variant_id=b.id,
        baseline_variant_hash=a.variant_hash,
        candidate_variant_hash=b.variant_hash,
        evaluator_manifest_hash=snapshot.evaluator_manifest_hash,
        metric_snapshot_id=snapshot.id,
        metric_snapshot_hash=snapshot.metrics_hash,
    )
    session = AsyncMock()
    session.execute.return_value = [(v, snapshot) for v in variants]
    original = deepcopy(row)
    verify = EvaluationMetricsService.verify_comparison_sources
    ws, run = uuid4(), uuid4()
    await verify(session, ws, run, [row])
    for change in (
        dict(candidate_variant_id=c.id),
        dict(baseline_variant_id=b.id),
        dict(baseline_variant_id=b.id, candidate_variant_id=a.id),
        dict(candidate_variant_id=uuid4()),
        dict(metric_snapshot_id=uuid4()),
        dict(evaluator_manifest_hash="0" * 64),
    ):
        bad = NS(**{**vars(row), **change})
        with pytest.raises(AgentHubError) as exc:
            await verify(session, ws, run, [row, bad])
        assert exc.value.code == "EVALUATION_COMPARISON_INTEGRITY_ERROR"
    assert row == original
    session.flush.assert_not_called()


def test_assessment_projection_rejects_case_only_and_changed_levels():
    from packages.core.canonical.json_hash import canonical_json_hash
    from packages.evaluation.evidence.verifier import VERIFIER_VERSION

    details = dict(
        dimensions={"evidence_integrity": "VERIFIED"},
        verified_level="CONTROLLED_SIMULATION",
        coverage={"planned_trials": 2, "verified_trials": 2},
        verifier_version=VERIFIER_VERSION,
        facts_hash="0" * 64,
    )
    row = NS(
        id=uuid4(), case_result_id=None, assessment_hash=canonical_json_hash(details), **details
    )
    project = EvaluationReleaseGateService._assessment_payload
    assert project(row)["verified_level"] == "CONTROLLED_SIMULATION"
    row.case_result_id = uuid4()
    with pytest.raises(AgentHubError):
        project(row)
    row.case_result_id = None
    row.verified_level = "REAL_PROVIDER"
    with pytest.raises(AgentHubError):
        project(row)


@pytest.mark.asyncio
async def test_pre_fix_pass_is_readable_but_unproved_activation_is_blocked(monkeypatch):
    from packages.core.canonical.json_hash import canonical_json_hash
    from packages.evaluation.release_gate import (
        RELEASE_GATE_METHOD_VERSION,
        regate_decision_identity,
    )

    gate = EvaluationReleaseGateService()
    run = NS(workspace_id=uuid4(), id=uuid4())
    context = NS(workspace_id=str(run.workspace_id), permissions={"workspace_read"})
    rows = _success_rows([0, None], [None, 1])
    checked = _compare(rows, "task_success")
    comparison = NS(
        id=uuid4(), comparison_hash="c" * 64, metrics={"task_success": {"status": "COMPLETE"}}
    )
    rules = gate._validate_policy({"rules": [{"metric": "task_success", "rule": "NO_REGRESSION"}]})
    policy = NS(id=uuid4(), policy_json=rules, policy_hash=canonical_json_hash(rules))
    fields = dict(
        comparison_hash=comparison.comparison_hash,
        policy_hash=policy.policy_hash,
        method_version=RELEASE_GATE_METHOD_VERSION,
        supersedes_decision_id=None,
        scoring_run_id=None,
        status="PASS",
        reasons=[],
        rule_results=[dict(metric="task_success", rule="NO_REGRESSION", status="PASS")],
    )
    decision = NS(id=uuid4(), decision_hash=regate_decision_identity(**fields), **fields)
    original = deepcopy(decision)
    session = AsyncMock()
    session.scalar.return_value = decision
    monkeypatch.setattr(EvaluationMetricsService, "_load_native_run", AsyncMock(return_value=run))
    monkeypatch.setattr(gate, "_load_comparison", AsyncMock(return_value=comparison))
    monkeypatch.setattr(gate, "_load_policy", AsyncMock(return_value=policy))
    recheck = AsyncMock(return_value={"task_success": checked})
    monkeypatch.setattr(EvaluationMetricsService, "gate_observations", recheck)
    params = dict(context=context, run_id=run.id, comparison_id=comparison.id, policy_id=policy.id)
    assert await gate.get_decision(session, **params) == original
    recheck.assert_not_called()
    with pytest.raises(AgentHubError) as exc:
        await gate.get_decision(session, **params, lock_for_activation=True)
    assert exc.value.code == "AGENT_RELEASE_GATE_NOT_PASSED"
    assert decision == original
    assert await gate.get_decision(session, **params) == original
    session.commit.assert_not_called()


@pytest.mark.parametrize("rule_verified,global_verified", [(True, False), (False, True)])
@pytest.mark.parametrize(
    "level,integrity,count,status",
    [
        ("REAL_PROVIDER", "VERIFIED", 2, "PASS"),
        ("CONTROLLED_SIMULATION", "VERIFIED", 2, "FAIL"),
        ("REAL_PROVIDER", "VERIFIED", 0, "INCONCLUSIVE"),
        ("REAL_PROVIDER", "VERIFIED", 1, "INCONCLUSIVE"),
        (None, "VERIFIED", 2, "INCONCLUSIVE"),
    ],
)
def test_verified_level_comes_from_bound_assessment(
    rule_verified, global_verified, level, integrity, count, status
):
    from packages.evaluation.models import EvaluationExperimentRun

    run = EvaluationExperimentRun(evidence_level="REAL_PROVIDER")
    service = EvaluationReleaseGateService()
    policy = service._validate_policy(
        dict(
            require_verified=global_verified,
            rules=[
                dict(
                    metric="evidence_level",
                    rule="REQUIRED_EVIDENCE_LEVEL",
                    level="REAL_PROVIDER",
                    require_verified=rule_verified,
                )
            ],
        )
    )
    assessment = dict(
        verified_level=level,
        dimensions=dict(evidence_integrity=integrity),
        coverage=dict(planned_trials=2, verified_trials=count),
    )
    comparison = NS(status="COMPLETE", metrics={})
    assert service._evaluate(comparison, policy, run, assessment=assessment)[0] == status
    assert service._evaluate(comparison, policy, run, assessment=None)[0] == "INCONCLUSIVE"


def test_conflicted_assessment_cannot_supply_verified_level_even_with_high_declared_level():
    service = EvaluationReleaseGateService()
    policy = service._validate_policy(
        dict(
            rules=[
                dict(
                    metric="evidence_level",
                    rule="REQUIRED_EVIDENCE_LEVEL",
                    level="REAL_PROVIDER",
                    require_verified=True,
                )
            ]
        )
    )
    run = NS(evidence_level="PRODUCTION_SAMPLE", verified_evidence_level="REAL_PROVIDER")
    assessment = dict(
        verified_level="REAL_PROVIDER",
        dimensions=dict(evidence_integrity="CONFLICTED"),
        coverage=dict(planned_trials=2, verified_trials=2),
    )
    assert (
        service._evaluate(NS(status="COMPLETE", metrics={}), policy, run, assessment=assessment)[0]
        == "INCONCLUSIVE"
    )


def test_request_percentile_complete_coverage_without_fictitious_wins():
    rows = _success_rows([0, 1], [1, 1])
    for row, latency in zip(rows, [100, 100, 0, 80], strict=True):
        row[0].latency_ms = latency
    name = "latency_p95_ms"
    metric = _compare(rows, name)
    assert metric["status"] == "COMPLETE"
    assert metric["request_count_per_variant"] == 2
    assert metric["absolute_delta"] == -24
    assert metric["applicable_pairs"] == metric["paired_win"] == 0
    assert _gate(name, metric) == "PASS"
    assert (
        _gate(
            name,
            metric,
            "TRADEOFF",
            tolerance=0.1,
            compensation_metric="task_success",
            min_compensation_gain=0.01,
        )
        == "PASS"
    )
    rows[-1][0].latency_ms = 200
    worse = _compare(rows, name)
    assert _gate(name, worse) == "FAIL"
    gate = EvaluationReleaseGateService()
    policy = gate._validate_policy(
        {
            "rules": [
                dict(
                    metric=name,
                    rule="TRADEOFF",
                    tolerance=0.1,
                    compensation_metric="task_success",
                    min_compensation_gain=0.1,
                )
            ]
        }
    )
    comparison = NS(
        status="COMPLETE",
        metrics={name: worse, "task_success": _compare(rows, "task_success")},
    )
    assert gate._evaluate(comparison, policy)[0] == "PASS"
    assert (
        gate._evaluate(comparison, policy, statistics={"paired": {"missing_repetitions": 1}})[0]
        == "INCONCLUSIVE"
    )


@pytest.mark.parametrize("latency", [None, -1])
def test_partial_or_invalid_latency_cannot_prove_a_limit(latency):
    name = "latency_p95_ms"
    rows = _success_rows([1, 1], [1, 1])
    rows[0][0].latency_ms = rows[-1][0].latency_ms = latency
    metric = _compare(rows, name)
    assert metric["absolute_delta"] is None and not metric["threshold_eligible"]
    assert _gate(name, metric, "MAX_VALUE", threshold=5000) == "INCONCLUSIVE"
    assert _gate(name, metric) == "INCONCLUSIVE"


@pytest.mark.asyncio
async def test_historical_disjoint_win_is_not_reused_or_overwritten(monkeypatch):
    service = _service()
    rows = _success_rows([0, None], [None, 1])
    run = NS(workspace_id=uuid4(), id=uuid4(), repetitions=2)
    snapshot = NS(
        id=uuid4(), metrics_hash="f" * 64, evaluator_manifest=default_evaluator_manifest()
    )
    a, b = rows[0][2].id, rows[-1][2].id
    metric = _compare(rows, "task_success")
    metric.pop("comparison_method")
    metric.pop("threshold_eligible")
    metric.update(
        status="COMPLETE",
        reason=None,
        paired_win=1,
        applicable_pairs=1,
        missing_pairs=0,
        absolute_delta=1,
    )
    comparison = NS(
        baseline_variant_id=a,
        candidate_variant_id=b,
        metrics={"task_success": metric},
        metric_snapshot_hash=snapshot.metrics_hash,
        metric_snapshot_id=snapshot.id,
        evaluator_versions={},
    )
    original = deepcopy(comparison.metrics)
    session = AsyncMock()
    session.scalar.return_value = snapshot
    output = {
        "variants": {
            str(a): {"task_success": metric["baseline"]},
            str(b): {"task_success": metric["candidate"]},
        }
    }
    monkeypatch.setattr(service, "_read_snapshot", AsyncMock(return_value=output))
    monkeypatch.setattr(service, "_case_rows", AsyncMock(return_value=rows))
    checked = await service.gate_observations(
        session, run, comparison, [dict(metric="task_success")]
    )
    assert _gate("task_success", checked["task_success"]) == "INCONCLUSIVE"
    assert (
        await service.gate_observations(
            session, run, comparison, [dict(metric="task_success")], rescored=True
        )
        == {}
    )
    service._read_snapshot.assert_awaited_once()
    assert comparison.metrics == original
    session.commit.assert_not_called()
    session.flush.assert_not_called()
