"""Pure evidence verifier (V2-2): derive multi-dimensional provenance + level.

Rules (design §2): REAL_PROVIDER requires the AGENT inference path be real; a real JUDGE call
never upgrades the agent. Mock agent + real judge -> not REAL_PROVIDER. Missing required evidence
-> INCOMPLETE; hash mismatch -> CONFLICTED; only VERIFIED evidence maps to a claimed level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VERIFIER_VERSION = "evidence-verifier-v2"
_REAL_INFERENCE = {"REAL_REMOTE", "REAL_LOCAL"}
_SUCCESS_STATUSES = {"SUCCEEDED", "COMPLETED", "RECORDED", "OK", "VERIFIED"}
_FAILURE_STATUSES = {"FAILED", "ERROR", "DENIED", "CANCELLED", "CANCELED"}
_UNKNOWN_STATUSES = {"UNKNOWN", "UNKNOWN_OUTCOME", "INCONCLUSIVE"}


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
    trial_key: str | None = None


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


def _aggregate_origin(values: list[str | None], default: str) -> str:
    """Order-independent origin aggregation: one distinct value, else MIXED."""
    origins = {value for value in values if value}
    if not origins:
        return default
    if len(origins) == 1:
        return next(iter(origins))
    return "MIXED"


def _execution_status(facts: list[EvidenceFact]) -> str:
    """Resolve terminal execution status in chronological order.

    Retry recovery ([FAILED, SUCCEEDED]) resolves to SUCCEEDED, whereas a multi-step
    failure ([SUCCEEDED, FAILED]) resolves to FAILED rather than masking the final error.
    """
    terminal: str | None = None
    for fact in facts:
        status = (fact.status or "").upper()
        if status in _SUCCESS_STATUSES:
            terminal = "SUCCEEDED"
        elif status in _FAILURE_STATUSES:
            terminal = "FAILED"
        elif status in _UNKNOWN_STATUSES:
            terminal = "UNKNOWN"
    return terminal or "UNKNOWN"


def assess(facts: list[EvidenceFact], *, planned: int | None = None) -> AssessmentResult:
    model_facts = [
        f
        for f in facts
        if f.kind == "MODEL_ATTEMPT" and (f.actor_role or "AGENT").upper() != "JUDGE"
    ]
    agent_inference = _aggregate_origin([f.inference_origin for f in model_facts], "NONE")
    data_origin = _aggregate_origin(
        [f.data_origin for f in facts if f.kind == "DATA_PROVENANCE"], "UNKNOWN"
    )
    environment_origin = _aggregate_origin(
        [f.environment_origin for f in facts if f.kind == "ENVIRONMENT"], "UNKNOWN"
    )
    execution_origin = _aggregate_origin(
        [
            f.execution_origin
            for f in facts
            if f.kind in {"TOOL_DISPATCH", "TOOL_RESULT", "APPROVAL_FACT", "BUSINESS_ASSERTION"}
        ],
        "NONE",
    )
    execution_status = _execution_status(model_facts)
    dimensions = {
        "inference_origin": agent_inference,
        "data_origin": data_origin,
        "environment_origin": environment_origin,
        "execution_origin": execution_origin,
        "execution_status": execution_status,
    }

    if any(not f.payload_hash_ok for f in facts):
        integrity, missing, conflict = "CONFLICTED", None, "payload_hash_mismatch"
    elif not model_facts:
        integrity, missing, conflict = "INCOMPLETE", "model_attempt_missing", None
    elif execution_status == "FAILED":
        integrity, missing, conflict = "INCOMPLETE", "model_attempt_failed", None
    elif execution_status != "SUCCEEDED":
        integrity, missing, conflict = "INCOMPLETE", "model_attempt_status_unknown", None
    elif agent_inference in {"NONE", "UNKNOWN"}:
        integrity, missing, conflict = "INCOMPLETE", "agent_inference_unknown", None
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


def _role_of(fact: EvidenceFact) -> str:
    if fact.actor_role:
        return fact.actor_role.upper()
    if fact.kind == "MODEL_ATTEMPT":
        return "AGENT"
    return "UNKNOWN"


def assess_trials(
    facts: list[EvidenceFact], *, planned_trials: int | None = None
) -> AssessmentResult:
    """Aggregate evidence PER TRIAL with explicit AGENT/JUDGE/SIMULATOR roles.

    Coverage denominator is the number of planned applicable trials (never the record count).
    Mixed sources are tracked per trial; missing agent-model evidence or uncovered planned
    trials => INCOMPLETE; any hash conflict => CONFLICTED.
    """
    groups: dict[str, list[EvidenceFact]] = {}
    for fact in facts:
        key = fact.trial_key or "default"
        groups.setdefault(key, []).append(fact)

    per_trial: list[dict[str, Any]] = []
    any_conflict = False
    missing_agent = 0
    failed_trials = 0
    unknown_inference_trials = 0
    verified_trials = 0
    all_agent_inference: list[str | None] = []
    data_origins: list[str | None] = []
    environment_origins: list[str | None] = []
    execution_origins: list[str | None] = []
    roles_seen: set[str] = set()
    for trial_key, group in sorted(groups.items()):
        agent_facts = [f for f in group if f.kind == "MODEL_ATTEMPT" and _role_of(f) == "AGENT"]
        judge_facts = [f for f in group if _role_of(f) == "JUDGE"]
        simulator_facts = [f for f in group if _role_of(f) == "SIMULATOR"]
        conflict = any(not f.payload_hash_ok for f in group)
        has_agent = bool(agent_facts)
        roles_seen.update(_role_of(f) for f in group if _role_of(f) != "UNKNOWN")
        agent_inference = _aggregate_origin([f.inference_origin for f in agent_facts], "NONE")
        execution_status = _execution_status(agent_facts)
        all_agent_inference.extend(f.inference_origin for f in agent_facts)
        data_origins.extend(f.data_origin for f in group if f.kind == "DATA_PROVENANCE")
        environment_origins.extend(f.environment_origin for f in group if f.kind == "ENVIRONMENT")
        execution_origins.extend(
            f.execution_origin
            for f in group
            if f.kind in {"TOOL_DISPATCH", "TOOL_RESULT", "APPROVAL_FACT", "BUSINESS_ASSERTION"}
        )
        verified = (
            (not conflict)
            and has_agent
            and execution_status == "SUCCEEDED"
            and agent_inference not in {"NONE", "UNKNOWN"}
        )
        if conflict:
            any_conflict = True
        if not has_agent:
            missing_agent += 1
        elif execution_status == "FAILED":
            failed_trials += 1
        elif agent_inference in {"NONE", "UNKNOWN"}:
            unknown_inference_trials += 1
        if verified:
            verified_trials += 1
        per_trial.append(
            {
                "trial_key": trial_key,
                "agent_inference": agent_inference,
                "execution_status": execution_status,
                "has_agent_model": has_agent,
                "has_judge": bool(judge_facts),
                "has_simulator": bool(simulator_facts),
                "judge_inference": _aggregate_origin(
                    [f.inference_origin for f in judge_facts], "NONE"
                ),
                "conflict": conflict,
                "verified": verified,
                "record_count": len(group),
            }
        )

    observed_trials = len(groups)
    planned = planned_trials if planned_trials is not None else observed_trials
    agent_inference = _aggregate_origin(all_agent_inference, "NONE")
    dimensions: dict[str, Any] = {
        "inference_origin": agent_inference,
        "data_origin": _aggregate_origin(data_origins, "UNKNOWN"),
        "environment_origin": _aggregate_origin(environment_origins, "UNKNOWN"),
        "execution_origin": _aggregate_origin(execution_origins, "NONE"),
        "actor_roles": sorted(roles_seen),
        "per_trial": per_trial,
    }
    missing: str | None = None
    conflict_reason: str | None = None
    if any_conflict:
        integrity = "CONFLICTED"
        conflict_reason = "payload_hash_mismatch"
    elif observed_trials == 0:
        integrity = "INCOMPLETE"
        missing = "model_attempt_missing"
    elif missing_agent:
        integrity = "INCOMPLETE"
        missing = "agent_model_attempt_missing"
    elif failed_trials:
        integrity = "INCOMPLETE"
        missing = "agent_model_attempt_failed"
    elif unknown_inference_trials:
        integrity = "INCOMPLETE"
        missing = "agent_inference_unknown"
    elif observed_trials < planned:
        integrity = "INCOMPLETE"
        missing = "planned_trials_not_covered"
    elif verified_trials < planned:
        # Invariant: a run cannot be VERIFIED while any planned trial is unverified,
        # including trials whose execution status is UNKNOWN rather than FAILED.
        integrity = "INCOMPLETE"
        missing = "trials_not_verified"
    else:
        integrity = "VERIFIED"
    dimensions["evidence_integrity"] = integrity
    if conflict_reason:
        dimensions["conflict_reason"] = conflict_reason

    if integrity == "CONFLICTED":
        verified_level = "UNKNOWN"
    elif integrity != "VERIFIED":
        verified_level = "UNVERIFIED"
    elif dimensions["data_origin"] == "PRODUCTION_SAMPLE":
        verified_level = "PRODUCTION_SAMPLE"
    elif agent_inference in _REAL_INFERENCE:
        verified_level = "REAL_PROVIDER"
    elif dimensions["environment_origin"] in {"SIMULATED", "READ_ONLY_SNAPSHOT", "ISOLATED_REAL"}:
        verified_level = "CONTROLLED_SIMULATION"
    elif agent_inference == "MOCK":
        verified_level = "DETERMINISTIC_CONFORMANCE"
    else:
        verified_level = "UNVERIFIED"

    coverage = {
        "planned_trials": planned,
        "observed_trials": observed_trials,
        "verified_trials": verified_trials,
        "missing_agent_trials": missing_agent,
        "failed_trials": failed_trials,
        "unknown_inference_trials": unknown_inference_trials,
        "record_count": len(facts),
        "trials": per_trial,
    }
    return AssessmentResult(
        dimensions=dimensions,
        verified_level=verified_level,
        integrity=integrity,
        coverage=coverage,
        missing_reason=missing,
        conflict_reason=conflict_reason,
    )
