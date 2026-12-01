"""Hybrid failure attribution (Rule pre-filter + LLM semantic attribution) (E4).

Implements Chapter 7's two-stage failure attribution workflow:
1. Run deterministic rule taxonomy (``taxonomy.classify_failure``) first at zero
   model cost to catch structural failures (missing/forbidden tools, order
   violations, loop guard, budget exhaustion, approval bypass).
2. For silent failures (tools succeeded but final acceptance failed, or only
   generic ``ANSWER_MISMATCH`` was emitted), invoke a gateway-backed semantic
   attributor to locate the earliest deviating step and separate direct error,
   root-cause hypothesis, and downstream symptoms.
3. Feed attributed outcomes directly into ``evolution.build_evolution_proposals``
   to produce four-layer minimal-diff proposals and prefix-regression seeds.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.evolution import (
    EvolutionProposal,
    EvolutionTargetLayer,
    TrajectoryOutcome,
    attribute_failure_layer,
    build_evolution_proposals,
)
from packages.evaluation.model_config import (
    EvaluationTaskKind,
    EvaluationTaskPolicy,
    apply_task_policy,
    resolve_task_policy,
)
from packages.evaluation.taxonomy import classify_failure
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    CapabilityRequirements,
    ModelGateway,
    ModelMessage,
    ModelRequest,
    ResolvedModelExecutionPlan,
)

SEMANTIC_FAILURE_CATEGORIES = frozenset(
    {
        "REQUIREMENT_AMBIGUITY",
        "PROCESS_VIOLATION",
        "TOOL_CALL_ERROR",
        "VERIFICATION_DISTORTION",
        "INCOMPLETE_MODIFICATION",
        "USER_FEEDBACK_ERROR",
        "COMPATIBILITY_REGRESSION",
        "EXECUTION_ANOMALY",
        "PREMATURE_STOP",
        "RETRIEVAL_MISS",
        "EVIDENCE_MISSING",
        "POLICY_MISAPPLICATION",
    }
)


@dataclass(frozen=True, slots=True)
class FailureAttributionRecord:
    case_key: str
    passed: bool
    source: str  # "RULE" | "SEMANTIC_MODEL" | "NONE"
    error_category: str | None
    first_error_step_index: int | None
    target_layer: EvolutionTargetLayer | None
    direct_error: str | None = None
    root_cause_hypothesis: str | None = None
    downstream_symptoms: tuple[str, ...] = ()
    evidence_sufficient: bool | None = None
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_key": self.case_key,
            "passed": self.passed,
            "source": self.source,
            "error_category": self.error_category,
            "first_error_step_index": self.first_error_step_index,
            "target_layer": self.target_layer.value if self.target_layer else None,
            "direct_error": self.direct_error,
            "root_cause_hypothesis": self.root_cause_hypothesis,
            "downstream_symptoms": list(self.downstream_symptoms),
            "evidence_sufficient": self.evidence_sufficient,
            "confidence": self.confidence,
        }


class HybridFailureAttributor:
    """Rule-first, LLM-second failure attribution for failed evaluation cases."""

    def __init__(
        self,
        *,
        gateway: ModelGateway | None = None,
        context: WorkspaceExecutionContext | None = None,
        model_plan: ResolvedModelExecutionPlan | None = None,
        task_policy: EvaluationTaskPolicy | None = None,
    ) -> None:
        self.gateway = gateway
        self.context = context
        self.model_plan = model_plan
        self.task_policy = task_policy or resolve_task_policy(
            EvaluationTaskKind.FAILURE_ATTRIBUTION
        )

    async def attribute_case(
        self,
        *,
        case_key: str,
        expected: Mapping[str, Any],
        observation: Mapping[str, Any],
        task_success: bool | None,
    ) -> FailureAttributionRecord:
        if task_success is True:
            return FailureAttributionRecord(
                case_key=case_key,
                passed=True,
                source="NONE",
                error_category=None,
                first_error_step_index=None,
                target_layer=None,
            )

        rule_labels = classify_failure(expected, observation, task_success=task_success)
        structural = [lbl for lbl in rule_labels if lbl.get("code") != "ANSWER_MISMATCH"]
        if structural:
            primary = structural[0]
            code = str(primary["code"])
            outcome = TrajectoryOutcome(
                case_id=case_key,
                passed=False,
                failure_category=code,
                tool_error_code=code if "TOOL" in code or "BUDGET" in code else None,
            )
            return FailureAttributionRecord(
                case_key=case_key,
                passed=False,
                source="RULE",
                error_category=code,
                first_error_step_index=_optional_int(primary.get("step_index")),
                target_layer=attribute_failure_layer(outcome),
                direct_error=str(primary.get("description") or code),
                root_cause_hypothesis=f"Deterministic rule matched {code}.",
                confidence=1.0,
            )

        # Silent failure: tools looked fine, but task failed. Use semantic model if configured.
        if self.gateway is not None and self.context is not None and self.model_plan is not None:
            return await self._semantic_attribute(
                case_key=case_key,
                expected=expected,
                observation=observation,
            )

        fallback_code = str(rule_labels[0]["code"]) if rule_labels else "SILENT_FAILURE"
        outcome = TrajectoryOutcome(
            case_id=case_key,
            passed=False,
            failure_category=fallback_code,
        )
        return FailureAttributionRecord(
            case_key=case_key,
            passed=False,
            source="RULE",
            error_category=fallback_code,
            first_error_step_index=_optional_int(observation.get("first_error_step_index")),
            target_layer=attribute_failure_layer(outcome),
            direct_error="Task failed without a deterministic structural rule match.",
            confidence=0.5,
        )

    async def _semantic_attribute(
        self,
        *,
        case_key: str,
        expected: Mapping[str, Any],
        observation: Mapping[str, Any],
    ) -> FailureAttributionRecord:
        assert self.gateway is not None
        assert self.context is not None
        assert self.model_plan is not None

        system_prompt = (
            "You are a trajectory failure attributor. Given a failed agent case's expected "
            "criteria and redacted trajectory observation, locate the EARLIEST deviating step "
            "and separate direct_error, root_cause_hypothesis, and downstream_symptoms.\n"
            f"Choose error_category from: {sorted(SEMANTIC_FAILURE_CATEGORIES)}.\n"
            "Return ONLY a JSON object with keys: error_category, first_error_step_index "
            "(int or null), evidence_sufficient (bool or null), direct_error (string), "
            "root_cause_hypothesis (string), downstream_symptoms (list of strings), "
            "confidence (float 0..1)."
        )
        user_payload = {
            "case_key": case_key,
            "expected": dict(expected),
            "observation": {
                k: v
                for k, v in observation.items()
                if k not in {"raw_prompt", "system_prompt", "api_key", "token"}
            },
        }
        effective_plan, request_mode = apply_task_policy(self.model_plan, self.task_policy)
        req_messages = (
            ModelMessage(role="system", content=system_prompt),
            ModelMessage(
                role="user",
                content=json.dumps(user_payload, ensure_ascii=False, sort_keys=True),
            ),
        )
        response = None
        try:
            response = await self.gateway.generate_resolved(
                self.context,
                effective_plan,
                ModelRequest(
                    messages=req_messages,
                    required_capabilities=CapabilityRequirements(),
                    request_mode=request_mode,
                ),
            )
        except Exception:  # noqa: BLE001 - retry once in NON_THINKING if reasoning starved output
            if request_mode != AliyunDeepSeekRequestMode.NON_THINKING:
                try:
                    response = await self.gateway.generate_resolved(
                        self.context,
                        effective_plan,
                        ModelRequest(
                            messages=req_messages,
                            required_capabilities=CapabilityRequirements(),
                            request_mode=AliyunDeepSeekRequestMode.NON_THINKING,
                        ),
                    )
                except Exception:  # noqa: BLE001
                    response = None
        if response is None:
            return FailureAttributionRecord(
                case_key=case_key,
                passed=False,
                source="RULE",
                error_category="SEMANTIC_ATTRIBUTION_UNAVAILABLE",
                first_error_step_index=_optional_int(observation.get("first_error_step_index")),
                target_layer=EvolutionTargetLayer.MODEL_CAPABILITY,
                direct_error="Semantic attributor call failed after fallback.",
                confidence=0.0,
            )
        parsed = _parse_json(response.content or "")
        category = str(parsed.get("error_category") or "SILENT_FAILURE").upper()
        evidence_sufficient = (
            parsed["evidence_sufficient"]
            if isinstance(parsed.get("evidence_sufficient"), bool)
            else None
        )
        outcome = TrajectoryOutcome(
            case_id=case_key,
            passed=False,
            failure_category=category,
            evidence_sufficient=evidence_sufficient,
        )
        symptoms = parsed.get("downstream_symptoms")
        symptom_tuple = (
            tuple(str(item) for item in symptoms if isinstance(item, str))
            if isinstance(symptoms, Sequence) and not isinstance(symptoms, (str, bytes))
            else ()
        )
        raw_conf = parsed.get("confidence")
        confidence = (
            max(0.0, min(1.0, float(raw_conf)))
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool)
            else 0.7
        )
        return FailureAttributionRecord(
            case_key=case_key,
            passed=False,
            source="SEMANTIC_MODEL",
            error_category=category,
            first_error_step_index=_optional_int(parsed.get("first_error_step_index")),
            target_layer=attribute_failure_layer(outcome),
            direct_error=str(parsed.get("direct_error") or "") or None,
            root_cause_hypothesis=str(parsed.get("root_cause_hypothesis") or "") or None,
            downstream_symptoms=symptom_tuple,
            evidence_sufficient=evidence_sufficient,
            confidence=confidence,
        )


def build_evolution_report(
    records: Sequence[FailureAttributionRecord],
    *,
    rejected_signatures: frozenset[str] = frozenset(),
    min_cluster_size: int = 1,
) -> dict[str, Any]:
    """Aggregate attribution records into four-layer evolution proposals."""

    outcomes = [
        TrajectoryOutcome(
            case_id=rec.case_key,
            passed=rec.passed,
            failure_category=rec.error_category,
            evidence_sufficient=rec.evidence_sufficient,
        )
        for rec in records
    ]
    proposals: tuple[EvolutionProposal, ...] = build_evolution_proposals(
        outcomes,
        rejected_signatures=rejected_signatures,
        min_cluster_size=min_cluster_size,
    )
    return {
        "total_cases": len(records),
        "failed_cases": sum(1 for rec in records if not rec.passed),
        "rule_attributed_count": sum(1 for rec in records if rec.source == "RULE"),
        "semantic_attributed_count": sum(1 for rec in records if rec.source == "SEMANTIC_MODEL"),
        "attributions": [rec.to_dict() for rec in records if not rec.passed],
        "proposals": [
            {
                "signature": p.signature,
                "target_layer": p.target_layer.value,
                "cluster_key": p.cluster_key,
                "failure_count": p.failure_count,
                "supporting_failure_ids": list(p.supporting_failure_ids),
                "regression_guard_ids": list(p.regression_guard_ids),
                "minimal_diff_hint": p.minimal_diff_hint,
            }
            for p in proposals
        ],
    }


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _parse_json(raw: str) -> dict[str, Any]:
    cleaned = raw.strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            loaded = json.loads(cleaned[start : end + 1])
            if isinstance(loaded, dict):
                return loaded
        except json.JSONDecodeError:
            pass
    return {}


__all__ = [
    "SEMANTIC_FAILURE_CATEGORIES",
    "FailureAttributionRecord",
    "HybridFailureAttributor",
    "build_evolution_report",
]
