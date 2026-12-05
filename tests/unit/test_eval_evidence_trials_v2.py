"""IC-07/08: evidence verifier aggregates per Trial with roles + planned trial coverage."""

from __future__ import annotations

from packages.evaluation.evidence.verifier import EvidenceFact, assess_trials


def _agent(trial: str, origin: str = "REAL_REMOTE") -> EvidenceFact:
    return EvidenceFact(
        kind="MODEL_ATTEMPT", actor_role="AGENT", inference_origin=origin, trial_key=trial
    )


def test_role_breakdown_per_trial() -> None:
    result = assess_trials(
        [
            _agent("t1"),
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="JUDGE",
                inference_origin="REAL_REMOTE",
                trial_key="t1",
            ),
            EvidenceFact(
                kind="ENVIRONMENT",
                actor_role="SIMULATOR",
                environment_origin="SIMULATED",
                trial_key="t1",
            ),
        ],
        planned_trials=1,
    )
    assert result.integrity == "VERIFIED"
    assert set(result.dimensions["actor_roles"]) == {"AGENT", "JUDGE", "SIMULATOR"}
    trial = result.coverage["trials"][0]
    assert trial["has_agent_model"] and trial["has_judge"] and trial["has_simulator"]


def test_missing_agent_model_in_one_trial_incomplete() -> None:
    result = assess_trials(
        [
            _agent("t1"),
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="JUDGE",
                inference_origin="REAL_REMOTE",
                trial_key="t2",
            ),
        ],
        planned_trials=2,
    )
    assert result.integrity == "INCOMPLETE"
    assert result.missing_reason == "agent_model_attempt_missing"
    assert result.coverage["missing_agent_trials"] == 1


def test_planned_trial_denominator_not_record_count() -> None:
    # 5 records but only 2 trials, planned 3 -> coverage insufficient by TRIALS not records.
    facts = [
        _agent("t1"),
        EvidenceFact(kind="DATA_PROVENANCE", data_origin="PRODUCTION_SAMPLE", trial_key="t1"),
        _agent("t2"),
        EvidenceFact(kind="TOOL_DISPATCH", execution_origin="SIMULATED", trial_key="t2"),
        EvidenceFact(kind="ENVIRONMENT", environment_origin="SIMULATED", trial_key="t2"),
    ]
    result = assess_trials(facts, planned_trials=3)
    assert result.coverage["record_count"] == 5
    assert result.coverage["planned_trials"] == 3
    assert result.coverage["observed_trials"] == 2
    assert result.integrity == "INCOMPLETE"
    assert result.missing_reason == "planned_trials_not_covered"


def test_conflict_in_any_trial_conflicted() -> None:
    result = assess_trials(
        [
            _agent("t1"),
            EvidenceFact(kind="TOOL_DISPATCH", payload_hash_ok=False, trial_key="t1"),
        ],
        planned_trials=1,
    )
    assert result.integrity == "CONFLICTED"
    assert result.verified_level == "UNKNOWN"


def test_mock_agent_real_judge_not_upgraded_per_trial() -> None:
    result = assess_trials(
        [
            _agent("t1", "MOCK"),
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="JUDGE",
                inference_origin="REAL_REMOTE",
                trial_key="t1",
            ),
        ],
        planned_trials=1,
    )
    assert result.verified_level != "REAL_PROVIDER"


def test_mixed_agent_origins_aggregate_to_mixed_order_independent() -> None:
    facts = [_agent("t1", "REAL_REMOTE"), _agent("t1", "MOCK")]
    first = assess_trials(facts, planned_trials=1)
    second = assess_trials(list(reversed(facts)), planned_trials=1)
    assert first.dimensions["inference_origin"] == "MIXED"
    assert second.dimensions["inference_origin"] == "MIXED"
    assert first.coverage["trials"][0]["agent_inference"] == "MIXED"


def test_unknown_inference_does_not_verify_trial() -> None:
    result = assess_trials(
        [EvidenceFact(kind="MODEL_ATTEMPT", actor_role="AGENT", trial_key="t1")],
        planned_trials=1,
    )
    assert result.integrity == "INCOMPLETE"
    assert result.missing_reason == "agent_inference_unknown"
    assert result.coverage["trials"][0]["verified"] is False


def test_failed_model_attempt_does_not_verify_trial() -> None:
    result = assess_trials(
        [
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="AGENT",
                inference_origin="REAL_REMOTE",
                status="FAILED",
                trial_key="t1",
            )
        ],
        planned_trials=1,
    )
    assert result.integrity == "INCOMPLETE"
    assert result.missing_reason == "agent_model_attempt_failed"
    assert result.coverage["failed_trials"] == 1


def test_run_level_mixed_origin_is_mixed() -> None:
    from packages.evaluation.evidence.verifier import assess

    result = assess(
        [
            EvidenceFact(kind="MODEL_ATTEMPT", actor_role="AGENT", inference_origin="REAL_REMOTE"),
            EvidenceFact(kind="MODEL_ATTEMPT", actor_role="AGENT", inference_origin="MOCK"),
        ]
    )
    assert result.dimensions["inference_origin"] == "MIXED"
