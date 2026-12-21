"""Regression tests for Evaluation V2.0.2 bug fixes (Bugs 1-7)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.evidence.verifier import EvidenceFact, assess_trials
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.online.scoring import score_online_observation
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.scorers import structured_assertion


def test_schema_valid_returns_fail_on_validation_error_and_unknown_on_invalid_schema() -> None:
    valid_schema = {
        "type": "object",
        "required": ["status"],
        "properties": {"status": {"type": "string"}},
    }
    bad_schema = {"type": "not-a-json-schema-type"}

    results = structured_assertion(
        {"payload": {"status": 123}, "ok_payload": {"status": "OPEN"}},
        [
            {"id": "pass", "path": "ok_payload", "op": "SCHEMA_VALID", "value": valid_schema},
            {"id": "fail", "path": "payload", "op": "SCHEMA_VALID", "value": valid_schema},
            {"id": "unknown", "path": "ok_payload", "op": "SCHEMA_VALID", "value": bad_schema},
        ],
    )
    assert [r["status"] for r in results] == ["PASS", "FAIL", "UNKNOWN"]
    assert [r["ok"] for r in results] == [True, False, False]


def test_assess_trials_does_not_upgrade_mixed_data_or_environment_origin() -> None:
    facts = [
        EvidenceFact(
            kind="MODEL_ATTEMPT",
            actor_role="AGENT",
            inference_origin="MOCK",
            status="SUCCEEDED",
            trial_key="t1",
        ),
        EvidenceFact(
            kind="DATA_PROVENANCE",
            data_origin="PRODUCTION_SAMPLE",
            status="RECORDED",
            trial_key="t1",
        ),
        EvidenceFact(
            kind="ENVIRONMENT",
            environment_origin="SIMULATED",
            status="RECORDED",
            trial_key="t1",
        ),
        EvidenceFact(
            kind="MODEL_ATTEMPT",
            actor_role="AGENT",
            inference_origin="MOCK",
            status="SUCCEEDED",
            trial_key="t2",
        ),
        EvidenceFact(
            kind="DATA_PROVENANCE",
            data_origin="SYNTHETIC",
            status="RECORDED",
            trial_key="t2",
        ),
        EvidenceFact(
            kind="ENVIRONMENT",
            environment_origin="LIVE",
            status="RECORDED",
            trial_key="t2",
        ),
    ]
    result = assess_trials(facts, planned_trials=2)
    assert result.integrity == "VERIFIED"
    assert result.dimensions["data_origin"] == "MIXED"
    assert result.dimensions["environment_origin"] == "MIXED"
    assert result.verified_level == "DETERMINISTIC_CONFORMANCE"


def test_numeric_tolerance_handles_percent_unit_without_duplicating_symbol() -> None:
    item = SimpleNamespace(expected={"value": "50%", "unit": "%", "abs_tol": 0.01})
    result = evaluate_profile_case(
        item,
        {"numeric_value": "50%", "numeric_unit": "%"},
        {"scorers": [{"id": "n", "type": "NUMERIC_TOLERANCE", "role": "REQUIRED"}]},
    )
    assert result.task_success == "PASS"


def test_inline_exact_and_normalized_quality_scorers_preserve_weight() -> None:
    item = SimpleNamespace(expected={"answer": "Paris"})
    result = evaluate_profile_case(
        item,
        {"answer": "Paris."},
        {
            "scorers": [
                {"id": "req", "type": "NORMALIZED_MATCH", "role": "REQUIRED"},
                {"id": "q_exact", "type": "EXACT_MATCH", "role": "QUALITY", "weight": 0.4},
                {"id": "q_norm", "type": "NORMALIZED_MATCH", "role": "QUALITY", "weight": 0.6},
            ],
            "quality_threshold": 0.5,
        },
    )
    assert result.quality_score == pytest.approx(0.6)
    assert result.task_success == "PASS"


def test_online_scoring_marks_missing_observations_not_available() -> None:
    result = score_online_observation({}, ["safety_violation", "refusal", "latency"])
    assert result["safety_violation"]["status"] == "NOT_AVAILABLE"
    assert result["refusal"]["status"] == "NOT_AVAILABLE"
    assert result["latency"]["status"] == "NOT_AVAILABLE"


@pytest.mark.asyncio
async def test_execute_rescore_rejects_profile_hash_drift() -> None:
    from packages.core.canonical.json_hash import canonical_json_hash

    workspace_id = uuid4()
    source_run_id = uuid4()
    profile_id = uuid4()
    scoring_run = SimpleNamespace(
        id=uuid4(),
        workspace_id=workspace_id,
        source_experiment_run_id=source_run_id,
        state="PENDING",
        profile_version_id=profile_id,
        profile_hash="expected-hash",
        evidence_snapshot_hash=canonical_json_hash([]),
        method_version="profile-v1",
    )
    source_run = SimpleNamespace(
        id=source_run_id, experiment_id=uuid4(), profile_version_id=profile_id
    )
    experiment = SimpleNamespace(evaluator_manifest={})
    drifted_profile = SimpleNamespace(id=profile_id, profile_hash="tampered-hash")

    session = AsyncMock()
    session.scalar = AsyncMock(side_effect=[scoring_run, source_run, experiment, drifted_profile])
    session.scalars = AsyncMock(return_value=[])

    with pytest.raises(AgentHubError) as exc_info:
        await ScoringRunService(session).execute_rescore(
            workspace_id=workspace_id, scoring_run_id=scoring_run.id
        )
    assert exc_info.value.code == "EVALUATION_RESCORE_PROFILE_CHANGED"


@pytest.mark.asyncio
async def test_create_decision_queries_requested_method_version_not_hardcoded_v2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify create_decision looks up existing decision by the caller's method_version."""
    from packages.core.canonical.json_hash import canonical_json_hash
    from packages.evaluation import release_gate as rg

    monkeypatch.setattr(
        rg, "_KNOWN_GATE_METHOD_VERSIONS", frozenset({"release_gate_v2", "release_gate_v3"})
    )

    workspace_id = uuid4()
    run_id = uuid4()
    comparison_id = uuid4()
    policy_id = uuid4()
    policy_json = {"rules": []}
    policy_hash = canonical_json_hash(policy_json)
    comparison = SimpleNamespace(
        id=comparison_id,
        experiment_run_id=run_id,
        baseline_variant_id=uuid4(),
        candidate_variant_id=uuid4(),
        status="COMPARABLE",
        metrics={},
        comparison_hash=canonical_json_hash(
            {
                "experiment_run_id": str(run_id),
                "baseline_variant_id": "a",
                "candidate_variant_id": "b",
                "metrics": {},
            }
        ),
    )
    # Use mocked integrity checks to focus on the method-version queries.
    monkeypatch.setattr(rg, "verify_decision_plan", AsyncMock())
    policy = SimpleNamespace(id=policy_id, policy_json=policy_json, policy_hash=policy_hash)
    run = SimpleNamespace(id=run_id, purpose="RELEASE_GATE", split="HOLDOUT")
    context = SimpleNamespace(
        workspace_id=str(workspace_id),
        user_id=str(uuid4()),
        permissions=frozenset({"manage_release"}),
    )

    executed_sqls: list[str] = []

    async def fake_scalar(stmt):
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        executed_sqls.append(compiled)
        if len(executed_sqls) == 1:
            return run
        if len(executed_sqls) == 2:
            return comparison
        if len(executed_sqls) == 3:
            return policy
        return None

    session = AsyncMock()
    session.scalar = AsyncMock(side_effect=fake_scalar)
    session.add = lambda obj: None
    session.flush = AsyncMock()
    session.commit = AsyncMock()

    monkeypatch.setattr(
        rg.EvaluationReleaseGateService,
        "_verify_comparison",
        staticmethod(lambda comparison: None),
    )
    monkeypatch.setattr(
        rg.EvaluationReleaseGateService,
        "_verify_policy",
        staticmethod(lambda policy: None),
    )
    svc = EvaluationReleaseGateService()

    decision = await svc.create_decision(
        session,
        context=context,
        run_id=run_id,
        comparison_id=comparison_id,
        policy_id=policy_id,
        method_version="release_gate_v3",
        defer_commit=True,
    )
    assert decision.method_version == "release_gate_v3"
    decision_queries = [
        statement
        for statement in executed_sqls
        if "FROM evaluation_release_gate_decisions" in statement
    ]
    assert decision_queries
    assert any("release_gate_v3" in statement for statement in decision_queries)
    assert all("release_gate_v2" not in statement for statement in decision_queries)


def test_calibration_rejects_degenerate_all_pass_and_missing_error_pass_rate() -> None:
    from packages.evaluation.calibration.admission import evaluate_admission
    from packages.evaluation.calibration.metrics import cohen_kappa, error_pass_rate

    assert cohen_kappa(["PASS", "PASS", "PASS"], ["PASS", "PASS", "PASS"]) is None
    assert error_pass_rate(["PASS", "PASS"], ["PASS", "PASS"]) is None
    verdict = evaluate_admission({"cohen_kappa": 0.9, "macro_f1": 0.9, "error_pass_rate": None})
    assert verdict["status"] == "REJECTED"
    assert "missing_error_pass_rate" in verdict["reasons"]


def test_reducer_ignores_omitted_diagnostic_but_catches_missing_inline_quality() -> None:
    from packages.evaluation.scoring.reducer import (
        PASS,
        ScoreOutcome,
        reduce_profile_against_config,
    )

    profile_with_diagnostic = {
        "scorers": [
            {"id": "req", "role": "REQUIRED"},
            {"id": "judge", "role": "DIAGNOSTIC"},
        ]
    }
    res = reduce_profile_against_config(
        {"req": ScoreOutcome(1.0, PASS, "REQUIRED")}, profile_with_diagnostic
    )
    assert res.status == PASS

    profile_with_inline_quality = {
        "scorers": [
            {"id": "req", "role": "REQUIRED"},
            {"id": "q_inline", "role": "QUALITY", "weight": 0.5},
        ],
        "quality_threshold": 0.5,
    }
    res2 = reduce_profile_against_config(
        {"req": ScoreOutcome(1.0, PASS, "REQUIRED")},
        profile_with_inline_quality,
        quality_threshold=0.5,
    )
    assert res2.quality_score is None
    assert res2.status == "INCONCLUSIVE"
    assert "quality_missing:q_inline" in res2.reasons


@pytest.mark.asyncio
async def test_holdout_consume_rejects_non_positive_amount() -> None:
    from packages.evaluation.history.holdout_service import HoldoutBudgetService

    svc = HoldoutBudgetService(AsyncMock())
    for bad_amount in (0, -1, -5):
        with pytest.raises(AgentHubError) as exc_info:
            await svc.consume(
                workspace_id=uuid4(),
                dataset_version_id=uuid4(),
                release_cycle="rc-1",
                amount=bad_amount,
            )
        assert exc_info.value.code == "EVALUATION_HOLDOUT_AMOUNT_INVALID"
        assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_read_only_mode_enforces_sandbox_connection_and_scope_allowlists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.evaluation.policy import guard as guard_mod

    workspace_id = uuid4()
    agent_run_id = uuid4()
    policy_version_id = uuid4()
    binding_id = uuid4()

    async def fake_resolve(session, *, workspace_id, agent_run_id, client_claims=None):
        return {
            "run_binding_id": str(binding_id),
            "policy_version_id": str(policy_version_id),
            "policy_hash": "hash-1",
            "mode": "READ_ONLY",
            "lease_fence": 1,
        }

    version = SimpleNamespace(
        id=policy_version_id,
        mode="READ_ONLY",
        limits={},
        tool_rules={},
        effect_allowlist=[],
        allowed_connection_ids=["conn-allowed"],
        allowed_resource_scopes=["scope-allowed"],
    )
    session = AsyncMock()
    session.scalar = AsyncMock(side_effect=[version, None])
    session.add = lambda obj: None
    session.flush = AsyncMock()

    monkeypatch.setattr(guard_mod, "resolve_trusted_context", fake_resolve)
    decision = await guard_mod.EvaluationDispatchGuard(session).decide(
        workspace_id=workspace_id,
        agent_run_id=agent_run_id,
        effect="READ",
        tool_identity="query_external",
        resolved_destination={"connection_id": "conn-other", "scope": "scope-allowed"},
    )
    assert decision.decision == "DENY"
    assert decision.reason_code == "sandbox_connection_not_allowed"


def test_sandbox_blocks_ipv6_mapped_ipv4_and_online_policy_validates_bounds() -> None:
    from pydantic import ValidationError

    from apps.api.routes.evaluation import OnlinePolicyCreateRequest
    from packages.evaluation.policy.sandbox import is_forbidden_host

    assert is_forbidden_host("::ffff:127.0.0.1") is True
    assert is_forbidden_host("::ffff:169.254.169.254") is True

    with pytest.raises(ValidationError):
        OnlinePolicyCreateRequest(name="bad", sample_rate_bps=-1)
    with pytest.raises(ValidationError):
        OnlinePolicyCreateRequest(name="bad", sample_rate_bps=10001)
    with pytest.raises(ValidationError):
        OnlinePolicyCreateRequest(name="bad", status="INVALID")  # type: ignore[arg-type]


def test_assess_trials_terminal_execution_status_distinguishes_retry_vs_multistep_failure() -> None:
    retry_recovered = assess_trials(
        [
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="AGENT",
                inference_origin="REAL_REMOTE",
                status="FAILED",
                trial_key="t1",
            ),
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="AGENT",
                inference_origin="REAL_REMOTE",
                status="SUCCEEDED",
                trial_key="t1",
            ),
        ],
        planned_trials=1,
    )
    assert retry_recovered.integrity == "VERIFIED"

    multistep_failed = assess_trials(
        [
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="AGENT",
                inference_origin="REAL_REMOTE",
                status="SUCCEEDED",
                trial_key="t1",
            ),
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="AGENT",
                inference_origin="REAL_REMOTE",
                status="FAILED",
                trial_key="t1",
            ),
        ],
        planned_trials=1,
    )
    assert multistep_failed.integrity == "INCOMPLETE"
    assert multistep_failed.missing_reason == "agent_model_attempt_failed"
