"""Scorer implementation and profile identity freeze regression tests."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.case_profile import (
    evaluate_profile_case,
    profile_result_contract,
)
from packages.evaluation.scoring.contracts import (
    PER_TRIAL_SCORE_SCHEMA_VERSION,
    trial_result_projection,
    trial_snapshot_projection,
)
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.registry import (
    LEGACY_PROFILE_HASH_SCHEMA_VERSION,
    PROFILE_HASH_SCHEMA_VERSION,
    legacy_profile_config_hash,
    profile_config_hash,
    validate_scorer_spec,
)


def _config(version: str = "v1") -> dict:
    return {
        "scorers": [
            {
                "id": "correct",
                "type": "EXACT_MATCH",
                "version": version,
                "role": "REQUIRED",
            }
        ],
        "quality_weights": {},
    }


def _profile_version(*, config: dict, evidence_requirements: dict | None = None):
    evidence_requirements = evidence_requirements or {}
    return SimpleNamespace(
        id=uuid4(),
        status="PUBLISHED",
        scorers=config["scorers"],
        quality_weights=config.get("quality_weights", {}),
        quality_threshold=config.get("quality_threshold"),
        missing_policy=config.get(
            "missing_policy", "REQUIRED_UNKNOWN_IS_INCONCLUSIVE"
        ),
        aggregation=config.get("aggregation", "HARD_AND_WEIGHTED_SOFT"),
        evidence_requirements=evidence_requirements,
        profile_hash=profile_config_hash(config, evidence_requirements),
    )


def test_profile_hash_freezes_evidence_and_scorer_identity() -> None:
    first = profile_config_hash(_config(), {"required_kinds": ["MODEL_ATTEMPT"]})
    second = profile_config_hash(_config(), {"required_kinds": ["TOOL_DISPATCH"]})

    assert first != second
    spec = validate_scorer_spec(_config()["scorers"][0])
    assert spec["implementation"] == "exact-match-v1"
    assert spec["version"] == "v1"


def test_unknown_scorer_version_is_rejected() -> None:
    with pytest.raises(AgentHubError) as raised:
        validate_scorer_spec({**_config("v999")["scorers"][0]})

    assert raised.value.code == "EVALUATION_SCORER_VERSION_UNSUPPORTED"


def test_case_scoring_dispatches_by_type_and_version() -> None:
    item = SimpleNamespace(expected={"answer": "Paris"}, category="KNOWLEDGE_QA")
    observation = {"answer": "Paris"}
    result = evaluate_profile_case(item, observation, _config())
    assert result.task_success == "PASS"
    assert result.outcomes["correct"].scorer_implementation == "exact-match-v1"

    with pytest.raises(AgentHubError) as raised:
        evaluate_profile_case(item, observation, _config("v999"))
    assert raised.value.code == "EVALUATION_SCORER_VERSION_UNSUPPORTED"


def test_verified_identity_reports_hash_schema_and_scorer_impl() -> None:
    version = _profile_version(config=_config())
    identity = verify_profile_identity(version)

    assert identity.hash_schema_version == PROFILE_HASH_SCHEMA_VERSION
    assert identity.scorers[0].implementation == "exact-match-v1"
    assert identity.evidence_requirements_hash


def test_historical_hash_is_readable_without_identity_rewrite() -> None:
    config = _config()
    version = SimpleNamespace(
        id=uuid4(),
        status="PUBLISHED",
        scorers=config["scorers"],
        quality_weights={},
        quality_threshold=None,
        missing_policy="REQUIRED_UNKNOWN_IS_INCONCLUSIVE",
        aggregation="HARD_AND_WEIGHTED_SOFT",
        evidence_requirements={},
        profile_hash=legacy_profile_config_hash(config),
    )

    identity = verify_profile_identity(version)

    assert identity.hash_schema_version == LEGACY_PROFILE_HASH_SCHEMA_VERSION
    assert identity.profile_hash == version.profile_hash
    assert identity.scorers[0].implementation == "exact-match-v1"


def test_per_trial_contract_is_flat_for_regate() -> None:
    item = SimpleNamespace(expected={"answer": "Paris"}, category="KNOWLEDGE_QA")
    result = evaluate_profile_case(item, {"answer": "Paris"}, _config())
    score = profile_result_contract(result)
    assert score["schema_version"] == PER_TRIAL_SCORE_SCHEMA_VERSION

    trial = trial_result_projection(
        case_result_id=str(uuid4()),
        dataset_item_id=str(uuid4()),
        variant_id=str(uuid4()),
        case_key="case-1",
        category="KNOWLEDGE_QA",
        repetition_index=0,
        execution_status="SUCCEEDED",
        execution_failure_code=None,
        score_result=result,
    )
    snapshot = trial_snapshot_projection([trial])

    assert trial["variant_id"]
    assert trial["task_success"] == "PASS"
    assert trial["safety_verdict"] == "NOT_APPLICABLE"
    assert snapshot == {"schema_version": 1, "trials": [trial]}
