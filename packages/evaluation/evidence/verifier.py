"""Pure evidence verifier (V2-2): derive multi-dimensional provenance + level.

Rules (design §2): REAL_PROVIDER requires the AGENT inference path be real; a real JUDGE call
never upgrades the agent. Mock agent + real judge -> not REAL_PROVIDER. Missing required evidence
-> INCOMPLETE; hash mismatch -> CONFLICTED; only VERIFIED evidence maps to a claimed level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VERIFIER_VERSION = "evidence-verifier-v1"
_REAL_INFERENCE = {"REAL_REMOTE", "REAL_LOCAL"}


@dataclass(frozen=True)
class EvidenceFact:
    kind: str
    source_service: str = ""
    actor_role: str | None = None
    inference_origin: str | None = None
    data_origin: str | None = None
    environment_origin: str | None = None
    execution_origin: str | None = None
    payload_hash_ok: bool = True
    status: str = "RECORDED"


@dataclass(frozen=True)
class AssessmentResult:
    dimensions: dict[str, Any]
    verified_level: str
    integrity: str
    coverage: dict[str, Any]
    missing_reason: str | None = None
    conflict_reason: str | None = None
    verifier_version: str = VERIFIER_VERSION
    evidence_hashes: list[str] = field(default_factory=list)


def _first(values: list[str | None], default: str) -> str:
    for value in values:
        if value:
            return value
    return default


def assess(facts: list[EvidenceFact], *, planned: int | None = None) -> AssessmentResult:
    agent_inference = _first(
        [
            f.inference_origin
            for f in facts
            if f.kind == "MODEL_ATTEMPT" and (f.actor_role or "AGENT").upper() != "JUDGE"
        ],
        "NONE",
    )
    data_origin = _first([f.data_origin for f in facts if f.kind == "DATA_PROVENANCE"], "UNKNOWN")
    environment_origin = _first(
        [f.environment_origin for f in facts if f.kind == "ENVIRONMENT"], "UNKNOWN"
    )
    execution_origin = _first(
        [
            f.execution_origin
            for f in facts
            if f.kind in {"TOOL_DISPATCH", "TOOL_RESULT", "APPROVAL_FACT", "BUSINESS_ASSERTION"}
        ],
        "NONE",
    )
    dimensions = {
        "inference_origin": agent_inference,
        "data_origin": data_origin,
        "environment_origin": environment_origin,
        "execution_origin": execution_origin,
    }

    if any(not f.payload_hash_ok for f in facts):
        integrity, missing, conflict = "CONFLICTED", None, "payload_hash_mismatch"
    elif not any(f.kind == "MODEL_ATTEMPT" for f in facts):
        integrity, missing, conflict = "INCOMPLETE", "model_attempt_missing", None
    else:
        integrity, missing, conflict = "VERIFIED", None, None
    dimensions["evidence_integrity"] = integrity
    if conflict:
        dimensions["conflict_reason"] = conflict

    if integrity == "CONFLICTED":
        verified_level = "UNKNOWN"
    elif integrity != "VERIFIED":
        verified_level = "UNVERIFIED"
    elif data_origin == "PRODUCTION_SAMPLE":
        verified_level = "PRODUCTION_SAMPLE"
    elif agent_inference in _REAL_INFERENCE:
        verified_level = "REAL_PROVIDER"
    elif environment_origin in {"SIMULATED", "READ_ONLY_SNAPSHOT", "ISOLATED_REAL"}:
        verified_level = "CONTROLLED_SIMULATION"
    elif agent_inference == "MOCK":
        verified_level = "DETERMINISTIC_CONFORMANCE"
    else:
        verified_level = "UNVERIFIED"

    observed = len(facts)
    verified = sum(1 for f in facts if f.status == "VERIFIED")
    coverage = {
        "planned": planned if planned is not None else observed,
        "observed": observed,
        "verified": verified,
    }
    return AssessmentResult(
        dimensions=dimensions,
        verified_level=verified_level,
        integrity=integrity,
        coverage=coverage,
        missing_reason=missing,
        conflict_reason=conflict,
    )
