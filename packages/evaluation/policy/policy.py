"""Evaluation execution-policy hashing and fail-closed effect classification (V2-1a)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.policy.models import EvaluationExecutionMode

# Effect classes are DERIVED from the existing ToolRevision spec (effect/risk/approval) so we
# do not duplicate modelling. Only a write-like effect or an unknown/absent effect is unsafe.
_WRITE_EFFECTS = {"WRITE", "DESTRUCTIVE", "EXTERNAL_SEND"}


def policy_version_hash(payload: Mapping[str, Any]) -> str:
    """Stable hash over the immutable policy-version fields.

    Only fields that change dispatch semantics are included, in canonical order.
    """
    material = {
        "mode": payload.get("mode"),
        "tool_rules": payload.get("tool_rules") or {},
        "allowed_resource_scopes": payload.get("allowed_resource_scopes") or [],
        "allowed_connection_ids": payload.get("allowed_connection_ids") or [],
        "effect_allowlist": payload.get("effect_allowlist") or [],
        "network_policy_ref": payload.get("network_policy_ref"),
        "environment_profile_ref": payload.get("environment_profile_ref"),
        "limits": payload.get("limits") or {},
    }
    return canonical_json_hash(material)


def effect_class_for_revision(effect: str | None) -> str:
    """Map a ToolRevision effect to a conservative effect class."""
    value = (effect or "").upper()
    if value in _WRITE_EFFECTS:
        return "WRITE"
    if value == "READ":
        return "READ"
    return "UNKNOWN"


def read_only_allows_effect(effect_class: str) -> bool:
    """READ_ONLY allows only READ; everything else (WRITE/UNKNOWN) is denied."""
    return effect_class == "READ"


def mode_allows_effect(mode: str, effect_class: str) -> bool:
    if mode == EvaluationExecutionMode.READ_ONLY.value:
        return effect_class == "READ"
    if mode == EvaluationExecutionMode.SANDBOX.value:
        # Sandbox permits read+write inside assigned resources; UNKNOWN still denied.
        return effect_class in {"READ", "WRITE"}
    # MOCK/REPLAY/LIVE have their own adapters/grants; base decision denies writes here.
    return effect_class == "READ"
