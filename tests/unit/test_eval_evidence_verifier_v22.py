"""V2-2 unit: evidence verifier dimensional derivation."""

from __future__ import annotations

from packages.evaluation.evidence.verifier import EvidenceFact, assess, assess_trials


def test_real_model_in_simulated_env_is_real_provider() -> None:
    result = assess(
        [
            EvidenceFact(kind="MODEL_ATTEMPT", actor_role="AGENT", inference_origin="REAL_REMOTE"),
            EvidenceFact(kind="ENVIRONMENT", environment_origin="SIMULATED"),
            EvidenceFact(kind="TOOL_DISPATCH", execution_origin="SIMULATED_EXECUTION"),
        ]
    )
    assert result.dimensions["inference_origin"] == "REAL_REMOTE"
    assert result.integrity == "VERIFIED"
    assert result.verified_level == "REAL_PROVIDER"


def test_mock_agent_with_real_judge_is_not_real_provider() -> None:
    result = assess(
        [
            EvidenceFact(kind="MODEL_ATTEMPT", actor_role="AGENT", inference_origin="MOCK"),
            EvidenceFact(kind="MODEL_ATTEMPT", actor_role="JUDGE", inference_origin="REAL_REMOTE"),
        ]
    )
    assert result.dimensions["inference_origin"] == "MOCK"
    assert result.verified_level != "REAL_PROVIDER"


def test_missing_model_attempt_is_incomplete() -> None:
    result = assess([EvidenceFact(kind="ENVIRONMENT", environment_origin="SIMULATED")])
    assert result.integrity == "INCOMPLETE"
    assert result.missing_reason == "model_attempt_missing"
    assert result.verified_level == "UNVERIFIED"


def test_hash_mismatch_is_conflicted() -> None:
    result = assess(
        [
            EvidenceFact(kind="MODEL_ATTEMPT", actor_role="AGENT", inference_origin="REAL_REMOTE"),
            EvidenceFact(kind="TOOL_DISPATCH", payload_hash_ok=False),
        ]
    )
    assert result.integrity == "CONFLICTED"
    assert result.verified_level == "UNKNOWN"
    assert result.conflict_reason == "payload_hash_mismatch"


def test_production_sample_level() -> None:
    result = assess(
        [
            EvidenceFact(kind="MODEL_ATTEMPT", actor_role="AGENT", inference_origin="REAL_LOCAL"),
            EvidenceFact(kind="DATA_PROVENANCE", data_origin="PRODUCTION_SAMPLE"),
        ]
    )
    assert result.verified_level == "PRODUCTION_SAMPLE"


def test_unverified_trial_keeps_run_incomplete_even_when_observed() -> None:
    result = assess_trials(
        [
            EvidenceFact(
                kind="MODEL_ATTEMPT",
                actor_role="AGENT",
                inference_origin="REAL_REMOTE",
                status="UNKNOWN",
                trial_key="trial-1",
            )
        ],
        planned_trials=1,
    )
    assert result.dimensions["per_trial"][0]["verified"] is False
    assert result.integrity == "INCOMPLETE"
    assert result.missing_reason == "trials_not_verified"


def test_later_unknown_model_result_cannot_reuse_an_earlier_success() -> None:
    facts = [
        EvidenceFact(
            kind="MODEL_ATTEMPT",
            actor_role="AGENT",
            inference_origin="REAL_REMOTE",
            status=status,
            trial_key="trial-1",
        )
        for status in ("SUCCEEDED", "UNKNOWN_OUTCOME")
    ]
    assert assess(facts).integrity == "INCOMPLETE"
    assert assess_trials(facts, planned_trials=1).integrity == "INCOMPLETE"
