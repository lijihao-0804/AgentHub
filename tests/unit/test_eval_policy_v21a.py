"""V2-1a: policy hash, effect classification, and model table presence."""

from __future__ import annotations

from packages.evaluation.policy import (
    EvaluationDispatchDecision,
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyRevocation,
    EvaluationExecutionPolicyVersion,
    EvaluationRunBinding,
    effect_class_for_revision,
    mode_allows_effect,
    policy_version_hash,
    read_only_allows_effect,
)

_BASE = {
    "mode": "READ_ONLY",
    "tool_rules": {},
    "allowed_resource_scopes": [],
    "allowed_connection_ids": [],
    "effect_allowlist": [],
    "network_policy_ref": None,
    "environment_profile_ref": None,
    "limits": {},
}


def test_policy_hash_stable_and_mode_sensitive() -> None:
    h1 = policy_version_hash(_BASE)
    assert h1 == policy_version_hash(dict(_BASE))
    assert len(h1) == 64
    changed = {**_BASE, "mode": "SANDBOX"}
    assert policy_version_hash(changed) != h1


def test_effect_class_is_conservative() -> None:
    assert effect_class_for_revision("READ") == "READ"
    assert effect_class_for_revision("WRITE") == "WRITE"
    assert effect_class_for_revision("DESTRUCTIVE") == "WRITE"
    assert effect_class_for_revision("EXTERNAL_SEND") == "WRITE"
    assert effect_class_for_revision(None) == "UNKNOWN"
    assert effect_class_for_revision("weird") == "UNKNOWN"


def test_mode_allows_effect() -> None:
    assert read_only_allows_effect("READ") is True
    assert read_only_allows_effect("WRITE") is False
    assert read_only_allows_effect("UNKNOWN") is False
    assert mode_allows_effect("READ_ONLY", "READ") is True
    assert mode_allows_effect("READ_ONLY", "WRITE") is False
    assert mode_allows_effect("SANDBOX", "WRITE") is True
    assert mode_allows_effect("SANDBOX", "UNKNOWN") is False


def test_tables_have_expected_columns() -> None:
    assert {
        "workspace_id",
        "name",
        "created_by",
        "created_at",
    }.issubset(EvaluationExecutionPolicy.__table__.columns.keys())
    assert {
        "policy_id",
        "revision",
        "mode",
        "status",
        "policy_hash",
    }.issubset(EvaluationExecutionPolicyVersion.__table__.columns.keys())
    assert {
        "policy_version_id",
        "revoked_by",
    }.issubset(EvaluationExecutionPolicyRevocation.__table__.columns.keys())
    assert {
        "experiment_run_id",
        "agent_run_id",
        "policy_version_id",
        "origin",
    }.issubset(EvaluationRunBinding.__table__.columns.keys())
    assert {
        "run_binding_id",
        "mode",
        "effect",
        "decision",
        "reason_code",
        "decision_hash",
    }.issubset(EvaluationDispatchDecision.__table__.columns.keys())
