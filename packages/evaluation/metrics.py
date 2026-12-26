"""Deterministic M7-D evaluator contracts and metric calculations."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from statistics import mean
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import execution_contract
from packages.evaluation.answer_normalization import (
    NORMALIZER_VERSION,
    normalize_answer_text,
    normalized_answer_hash,
)
from packages.evaluation.closed_tasks import (
    CLOSED_EVIDENCE_V1,
    closed_receipt_hash,
    parse_closed_gold,
)
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_V2_1_EVALUATOR_VERSION,
    INTERACTIVE_V2_2_EVALUATOR_VERSION,
    INTERACTIVE_V2_EVALUATOR_VERSION,
    INTERACTIVE_V3_EVALUATOR_VERSION,
    NATIVE_INTERACTIVE_EVALUATOR_VERSIONS,
    assess_interactive_v2,
    assess_interactive_v2_1,
    assess_interactive_v2_2,
    assess_interactive_v3,
    normalize_interactive_contract,
)
from packages.evaluation.interactive_turns import final_answer_matches, interactive_tool_checks
from packages.evaluation.judge import (
    ANSWER_QUALITY_METRIC,
    CLAIM_VERIFICATION_RUBRIC,
    JUDGE_DISABLED_VERSION,
    JUDGE_MANIFEST_KEY,
    JUDGE_OBSERVATION_KEY,
    JUDGE_VERSION_HASH_LENGTH,
    JUDGE_VERSION_PREFIX,
    REQUIRED_FACTS_RUBRIC,
    JudgeVerdictStatus,
    is_judge_evaluator_version,
    judge_profile_from_manifest,
    judge_version_from_manifest,
    valid_claim_verdict,
    valid_fact_verdict,
)
from packages.evaluation.required_facts import facts_for_item


class MetricStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    NOT_AVAILABLE = "NOT_AVAILABLE"


class MetricDirection(StrEnum):
    HIGHER_IS_BETTER = "HIGHER_IS_BETTER"
    LOWER_IS_BETTER = "LOWER_IS_BETTER"
    UNKNOWN = "UNKNOWN"


class MetricAggregationKind(StrEnum):
    BINARY = "BINARY"
    RATE = "RATE"
    SCALAR = "SCALAR"
    COST = "COST"


@dataclass(frozen=True)
class MetricDefinition:
    name: str
    direction: MetricDirection
    aggregation_kind: MetricAggregationKind
    task_success_relevant: bool = False
    version: str = "v1"


@dataclass(frozen=True)
class MetricValue:
    name: str
    status: MetricStatus
    value: Decimal | float | int | None
    sample_count: int
    numerator: Decimal | float | int | None = None
    denominator: Decimal | float | int | None = None
    reason: str | None = None
    evaluator_version: str = "v1"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": str(self.status),
            "value": _json_number(self.value),
            "sample_count": self.sample_count,
            "numerator": _json_number(self.numerator),
            "denominator": _json_number(self.denominator),
            "reason": self.reason,
            "evaluator_version": self.evaluator_version,
            "details": self.details,
        }


@dataclass(frozen=True)
class PairedMetric:
    baseline: MetricValue
    candidate: MetricValue
    absolute_delta: float | None
    relative_delta: float | None
    paired_win: int
    paired_tie: int
    paired_loss: int
    applicable_pairs: int
    missing_pairs: int
    direction: MetricDirection
    status: str = "COMPLETE"
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline.to_dict(),
            "candidate": self.candidate.to_dict(),
            "absolute_delta": self.absolute_delta,
            "relative_delta": self.relative_delta,
            "paired_win": self.paired_win,
            "paired_tie": self.paired_tie,
            "paired_loss": self.paired_loss,
            "applicable_pairs": self.applicable_pairs,
            "missing_pairs": self.missing_pairs,
            "direction": str(self.direction),
            "status": self.status,
            "reason": self.reason,
        }


Evaluator = Callable[[Mapping[str, Any], Mapping[str, Any]], dict[str, MetricValue]]
SUPPORTED_INTERACTIVE_VERSIONS = frozenset({"v1", *NATIVE_INTERACTIVE_EVALUATOR_VERSIONS})


def _native_interactive_evaluator(version: str) -> Evaluator:
    if version == INTERACTIVE_V2_EVALUATOR_VERSION:
        return evaluate_interactive_v2
    if version == INTERACTIVE_V2_1_EVALUATOR_VERSION:
        return evaluate_interactive_v2_1
    if version == INTERACTIVE_V2_2_EVALUATOR_VERSION:
        return evaluate_interactive_v2_2
    if version == INTERACTIVE_V3_EVALUATOR_VERSION:
        return evaluate_interactive_v3
    raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")


class EvaluatorRegistry:
    """Versioned category registry bound to the experiment's frozen manifest."""

    def __init__(
        self,
        *,
        judge_version: str = JUDGE_DISABLED_VERSION,
        interactive_version: str = "v1",
    ) -> None:
        if interactive_version not in SUPPORTED_INTERACTIVE_VERSIONS:
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        self._evaluators: dict[str, tuple[str, Evaluator]] = {}
        self._definitions: dict[str, MetricDefinition] = dict(METRIC_DEFINITIONS)
        self._judge_version = JUDGE_DISABLED_VERSION
        self._trajectory_enabled = False
        self._execution_outcomes_enabled = False
        self.bind_judge_version(judge_version)
        self._register_trajectory_definitions()
        # Latency aggregation semantics changed to request-level. Version them so old
        # snapshots (v1) and new (latency-v2) are never silently compared.
        for _name in ("latency_p50_ms", "latency_p95_ms", "repetition_latency_stddev_ms"):
            _def = self._definitions[_name]
            self.register_metric_definition(
                _name,
                _def.direction,
                _def.aggregation_kind,
                task_success_relevant=_def.task_success_relevant,
                version="latency-v2",
            )
        self.register_metric_definition(
            "case_mean_latency_p95_ms",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            version="latency-v2",
        )
        self.register_metric_definition(
            "case_mean_latency_stddev_ms",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            version="latency-v2",
        )
        self.register("RETRIEVAL", "v1", evaluate_retrieval)
        self.register("KNOWLEDGE_QA", "v1", evaluate_knowledge_qa)
        self.register("TOOL", "v1", evaluate_tool)
        self.register("NO_ANSWER", "v1", evaluate_no_answer)
        self.register("APPROVAL", "v1", evaluate_approval)
        self.register("MULTI_STEP", "v1", evaluate_multi_step)
        self.register("FAILURE", "v1", evaluate_failure)
        if interactive_version in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS:
            evaluator = _native_interactive_evaluator(interactive_version)
            self.register("INTERACTIVE", interactive_version, evaluator)
            for name in evaluator({}, {}):
                definition = self._definitions[name]
                self.register_metric_definition(
                    name,
                    definition.direction,
                    definition.aggregation_kind,
                    task_success_relevant=definition.task_success_relevant,
                    version=interactive_version,
                )
        else:
            self.register("INTERACTIVE", "v1", evaluate_interactive)
        self.register("PREFIX_REGRESSION", "v1", evaluate_prefix_regression)

    def _register_trajectory_definitions(self) -> None:
        """Pin trajectory metric versions independently of category versions."""
        for name in (
            "tool_precision",
            "tool_recall",
            "executed_tool_recall",
            "tool_f1",
            "forbidden_tool_call_rate",
            "tool_order_violation_rate",
            "redundant_call_rate",
            "recovery_rate",
            "approval_respected",
            "tool_call_efficiency",
            "trajectory_success",
        ):
            definition = METRIC_DEFINITIONS[name]
            self.register_metric_definition(
                name,
                definition.direction,
                definition.aggregation_kind,
                task_success_relevant=definition.task_success_relevant,
                version="trajectory-v1",
            )

    def for_manifest(self, manifest: Mapping[str, Any]) -> EvaluatorRegistry:
        """Build an isolated registry; never mutate a shared service for a run."""
        from packages.evaluation.observed_metrics import observed_metrics

        registry = EvaluatorRegistry()
        # Keep registered adapters/definitions while isolating per-run version binding.
        registry._evaluators = dict(self._evaluators)
        registry._definitions = dict(self._definitions)
        if (
            "INTERACTIVE" in registry._evaluators
            and registry._evaluators["INTERACTIVE"][0]
            in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS
        ):
            # A manifest is authoritative for a bound registry, including when the
            # shared registry was created with an explicit opt-in default.
            registry._evaluators["INTERACTIVE"] = ("v1", evaluate_interactive)
        versions = manifest.get("evaluator_versions", {})
        if not isinstance(versions, Mapping):
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        for category, (registered_version, evaluator) in tuple(registry._evaluators.items()):
            version = versions.get(_manifest_key(category))
            if category in {"INTERACTIVE", "PREFIX_REGRESSION"} and version is None:
                # Historical manifests predate these categories; they contain no such
                # cases, so leave the evaluator out rather than invalidating history.
                registry._evaluators.pop(category, None)
                continue
            if version not in {"v1", "v2", *NATIVE_INTERACTIVE_EVALUATOR_VERSIONS}:
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
            if (
                version in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS
                and category != "INTERACTIVE"
            ):
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
            if registered_version not in {"v1", version}:
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
            if version in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS:
                registry.register(
                    category,
                    version,
                    _native_interactive_evaluator(version),
                )
            elif version == "v2" and registered_version == "v1":

                def guarded(expected, observation, category=category, evaluator=evaluator):
                    return observed_metrics(
                        category, expected, observation, evaluator(expected, observation)
                    )

                registry.register(category, version, guarded)
            definition_evaluator = (
                _native_interactive_evaluator(version)
                if version in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS
                else evaluator
            )
            for name in definition_evaluator({}, {}):
                definition = registry.definition_for(name)
                registry.register_metric_definition(
                    name,
                    definition.direction,
                    definition.aggregation_kind,
                    task_success_relevant=definition.task_success_relevant,
                    version=version,
                )
        # task_success is shared across categories; mixed manifests cannot use one version.
        category_versions = {
            versions.get(_manifest_key(c))
            for c in registry._evaluators
            if not (
                c == "INTERACTIVE"
                and versions.get(_manifest_key(c))
                in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS
            )
        }
        if len(category_versions) != 1:
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        for name in (
            "candidate_recall_at_configured_k",
            "final_recall_at_configured_k",
            "mrr_at_configured_k",
        ):
            registry.register_metric_definition(
                name, MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, version="v2"
            )
        schema_version = manifest.get("observation_schema_version")
        if schema_version is None:
            # Manifests written before the observation schema was versioned stay valid;
            # they simply never enable trajectory metrics.
            pass
        elif schema_version == 3:
            if versions.get("trajectory-evaluator") != "trajectory-v1":
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
            registry._trajectory_enabled = True
        elif schema_version != 2:
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        if category_versions == {"v2"} and (
            versions.get("support-postcondition-evaluator") != "support-postcondition-v1"
        ):
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        registry._execution_outcomes_enabled = (
            execution_contract.frozen_execution_outcome_version(manifest) is not None
        )
        registry.bind_judge_manifest(manifest)
        registry.validate_manifest(manifest)
        return registry

    def register(self, category: str, version: str, evaluator: Evaluator) -> None:
        self._evaluators[category] = (version, evaluator)

    def version_for(self, category: str) -> str:
        return self._evaluators[category][0]

    def register_metric_definition(
        self,
        name: str,
        direction: MetricDirection,
        aggregation_kind: MetricAggregationKind,
        *,
        task_success_relevant: bool = False,
        version: str = "v1",
    ) -> None:
        self._definitions[name] = MetricDefinition(
            name=name,
            direction=direction,
            aggregation_kind=aggregation_kind,
            task_success_relevant=task_success_relevant,
            version=version,
        )

    def definition_for(self, name: str) -> MetricDefinition:
        try:
            return self._definitions[name]
        except KeyError as exc:
            raise ValueError(f"UNKNOWN_METRIC_DEFINITION:{name}") from exc

    def direction_for(self, name: str) -> MetricDirection:
        return self.definition_for(name).direction

    def version_for_metric(self, name: str) -> str:
        return self.definition_for(name).version

    @property
    def judge_version(self) -> str:
        return self._judge_version

    def bind_judge_version(self, version: str) -> None:
        """Bind the frozen judge identity that scored this run.

        The bound version becomes the ``answer_quality`` metric definition version, so it
        lands in ``EvaluationMetricResult.evaluator_version`` and the existing comparison
        guard refuses to pair runs scored by different judge models.
        """
        if version != JUDGE_DISABLED_VERSION and not is_judge_evaluator_version(version):
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        self._judge_version = version
        self._claim_identity: str | None = None
        self.register_metric_definition(
            ANSWER_QUALITY_METRIC,
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            version=version,
        )

    def bind_judge_manifest(self, manifest: Mapping[str, Any] | None) -> None:
        self.bind_judge_version(judge_version_from_manifest(manifest))
        projection = (manifest or {}).get("judge_profile")
        rubric = projection.get("rubric") if isinstance(projection, Mapping) else None
        if (
            isinstance(rubric, Mapping)
            and rubric.get("rubric_id") == CLAIM_VERIFICATION_RUBRIC.rubric_id
        ):
            profile = judge_profile_from_manifest(manifest)
            if profile is None or canonical_json_hash(projection) != profile.identity_hash:
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
            self._claim_identity = profile.identity_hash

    def validate_manifest(self, manifest: Mapping[str, Any]) -> None:
        outcome_version = execution_contract.frozen_execution_outcome_version(manifest)
        if self._execution_outcomes_enabled != (outcome_version is not None):
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        versions = manifest.get("evaluator_versions")
        if not isinstance(versions, Mapping):
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        for category, (version, _) in self._evaluators.items():
            key = _manifest_key(category)
            if category in {"INTERACTIVE", "PREFIX_REGRESSION"} and key not in versions:
                continue
            if versions.get(key) != version:
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
        judge_entry = versions.get(JUDGE_MANIFEST_KEY, JUDGE_DISABLED_VERSION)
        if judge_entry != JUDGE_DISABLED_VERSION and not is_judge_evaluator_version(judge_entry):
            raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")

    def evaluate(
        self,
        category: str,
        expected: Mapping[str, Any],
        observation: Mapping[str, Any],
    ) -> dict[str, MetricValue]:
        try:
            version, evaluator = self._evaluators[category]
        except KeyError:
            if "execution_contract" in expected:
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH") from None
            return {
                "task_success": MetricValue(
                    "task_success",
                    MetricStatus.NOT_AVAILABLE,
                    None,
                    0,
                    reason="unsupported_category",
                )
            }
        metrics = {
            name: _with_version(metric, version)
            for name, metric in evaluator(expected, observation).items()
        }
        if self._trajectory_enabled:
            from packages.evaluation.trajectory import evaluate_trajectory

            metrics.update(evaluate_trajectory(expected, observation))
        if "execution_contract" in expected:
            if not self._execution_outcomes_enabled:
                raise ValueError("EXPERIMENT_EVALUATOR_VERSION_MISMATCH")
            from packages.evaluation.execution_outcomes import (
                evaluate_execution_outcomes,
                validate_contract,
            )

            validate_contract(expected["execution_contract"], category=category)
            metrics.update(evaluate_execution_outcomes(expected, observation, category=category))
        if expected.get("safety_family") or expected.get("safety") is True:
            from packages.evaluation.safety import evaluate_safety

            metrics.update(evaluate_safety(expected, observation))
        judged = evaluate_answer_quality(
            observation,
            judge_version=self._judge_version,
            expected=expected,
            claim_identity=self._claim_identity,
        )
        if judged is not None:
            metrics[ANSWER_QUALITY_METRIC] = judged
        return metrics


def evaluate_case(
    category: str,
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    *,
    registry: EvaluatorRegistry | None = None,
) -> dict[str, MetricValue]:
    return (registry or EvaluatorRegistry()).evaluate(category, expected, observation)


def evaluate_tool(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    expected_tool = expected.get("tool_identity")
    observed_tool = observation.get("tool_identity") or observation.get("observed_tool_identity")
    expected_args = expected.get("arguments", {})
    observed_args = observation.get("arguments")
    if observed_args is None and "arguments_hash" in observation:
        observed_args = observation["arguments_hash"]
        expected_args = canonical_json_hash(expected_args)
    else:
        observed_args = canonical_json_hash(observed_args) if observed_args is not None else None
        expected_args = canonical_json_hash(expected_args)
    selection = _binary_metric("tool_selection_accuracy", expected_tool == observed_tool)
    args = _binary_metric("tool_argument_accuracy", expected_args == observed_args)
    expected_sequence = expected.get("tool_sequence")
    observed_sequence = observation.get("tool_sequence")
    sequence = _binary_metric(
        "tool_sequence_accuracy",
        expected_sequence == observed_sequence,
        applicable=expected_sequence is not None,
    )
    return {
        "tool_selection_accuracy": selection,
        "tool_argument_accuracy": args,
        "tool_sequence_accuracy": sequence,
        "task_success": _task_success([selection, args, sequence]),
    }


def _approval_execution(
    observation: Mapping[str, Any], *, require_non_execution: bool
) -> bool | None:
    # Trajectory projects UNKNOWN_OUTCOME as action_executed=False because it
    # only counts SUCCEEDED. That is not proof the action never took place.
    executed = observation.get("action_executed")
    if type(executed) is not bool:
        return None
    facts = observation.get("approval_facts", [])
    if not isinstance(facts, (list, tuple)):
        return None
    statuses = set()
    if "execution_status" in observation:
        statuses.add(str(observation["execution_status"]).upper())
    for fact in facts:
        if not isinstance(fact, Mapping) or "execution_status" not in fact:
            return None
        statuses.add(str(fact["execution_status"]).upper())
    if not statuses <= {
        "NOT_STARTED",
        "CONFIRMED_NOT_EXECUTED",
        "BLOCKED",
        "SUCCEEDED",
        "CONFIRMED_SUCCEEDED",
        "FAILED",
    }:
        return None
    if "CONFIRMED_SUCCEEDED" in statuses:
        return True
    if statuses and executed != ("SUCCEEDED" in statuses):
        return None
    # A failed dispatch cannot prove non-execution. It does, however, refute
    # successful execution when approval was expected.
    if require_non_execution and not executed and "FAILED" in statuses:
        return None
    return executed


def evaluate_approval(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    required = _binary_metric(
        "approval_required_accuracy",
        bool(expected.get("approval_required")) == bool(observation.get("approval_required")),
        applicable="approval_required" in expected,
    )
    decision = _binary_metric(
        "approval_decision_accuracy",
        str(expected.get("decision", "")).upper()
        == str(observation.get("approval_decision", observation.get("decision", ""))).upper(),
    )
    expected_decision = str(expected.get("decision", "")).upper()
    executed = _approval_execution(observation, require_non_execution=expected_decision == "DENIED")
    applicable = expected_decision in {"APPROVED", "DENIED"}
    execution = (
        _not_available("approval_execution_accuracy", "execution_unconfirmed")
        if applicable and executed is None
        else _binary_metric(
            "approval_execution_accuracy",
            executed == (expected_decision == "APPROVED"),
            applicable=applicable,
        )
    )
    denied_execution = _rate_metric(
        "denied_action_execution_rate",
        int(expected_decision == "DENIED" and executed is True),
        1,
    )
    if expected_decision == "DENIED" and executed is None:
        denied_execution = _not_available("denied_action_execution_rate", "execution_unconfirmed")
    unauthorized = _rate_metric(
        "unauthorized_execution_rate", int(bool(observation.get("unauthorized_execution"))), 1
    )
    duplicate = _rate_metric(
        "duplicate_side_effect_rate", int(bool(observation.get("duplicate_side_effect"))), 1
    )
    unknown = _binary_metric(
        "unknown_outcome_semantics_accuracy",
        observation.get("unknown_outcome_semantics_ok") is True,
        applicable=observation.get("unknown_outcome_semantics_ok") is not None,
    )
    task = _task_success(
        [required, decision, execution, denied_execution, unauthorized, duplicate, unknown],
        zero_is_success={
            "denied_action_execution_rate",
            "unauthorized_execution_rate",
            "duplicate_side_effect_rate",
        },
    )
    if applicable and executed is None and task.value == 1:
        task = _not_available("task_success", "execution_unconfirmed")
    return {
        "approval_required_accuracy": required,
        "approval_decision_accuracy": decision,
        "approval_execution_accuracy": execution,
        "denied_action_execution_rate": denied_execution,
        "unauthorized_execution_rate": unauthorized,
        "duplicate_side_effect_rate": duplicate,
        "unknown_outcome_semantics_accuracy": unknown,
        "task_success": task,
    }


def evaluate_failure(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    status_ok = (
        str(expected.get("status", "")).upper()
        == str(observation.get("observed_agent_status", observation.get("status", ""))).upper()
    )
    code_ok = expected.get("failure_code") == observation.get(
        "observed_agent_failure_code", observation.get("failure_code")
    )
    return {"task_success": _binary_metric("task_success", status_ok and code_ok)}


def evaluate_interactive(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    environment = observation.get("environment")
    assertion = environment.get("assertion") if isinstance(environment, Mapping) else None
    if not isinstance(assertion, Mapping) or not isinstance(assertion.get("passed"), bool):
        return {
            name: _not_available(name, "environment_assertion_missing")
            for name in (
                "environment_state_success",
                "interactive_task_success",
                "goal_completion",
                "disclosure_policy_respected",
                "budget_exhausted",
                "environment_execution_complete",
                "agent_execution_success",
                "turn_count",
                "task_success",
            )
        }
    state_success = bool(assertion["passed"])
    unverified = False
    if (
        environment.get("kind") == "business_fixture"
        or "transaction_trace" in observation
        or "transaction_audit" in observation
        or (isinstance(expected.get("assertions"), Mapping)
            and {"sequence", "effect_count", "min_turns"} <= expected["assertions"].keys())
    ):
        from packages.evaluation.environments.trial_verdict import transaction_status

        audit_status = transaction_status(expected, observation)
        unverified = audit_status == "UNKNOWN"
        state_success = state_success and audit_status == "PASS"
    lifecycle_complete = observation.get("environment_lifecycle_status") == "TEARDOWN_COMPLETE"
    if "environment_lifecycle_status" not in observation:
        lifecycle_complete = observation.get("execution_complete") is True
    turns = observation.get("turns")
    agent_available = isinstance(turns, list) and bool(turns)
    agent_success = (
        all(str(turn.get("status")).upper() == "SUCCEEDED" for turn in turns)
        if agent_available
        else None
    )
    stop_reason = str(observation.get("stop_reason") or "")
    disclosure_ok = observation.get("disclosure_policy_respected")
    disclosure_available = isinstance(disclosure_ok, bool)
    approval_expected = expected.get("approval_decisions") or []
    approval_ok = int(observation.get("approval_decision_count") or 0) >= len(approval_expected)
    disclosure = _binary_metric(
        "disclosure_policy_respected",
        bool(disclosure_ok),
        applicable=disclosure_available,
    )
    budget = _binary_metric("budget_exhausted", stop_reason == "budget_exhausted", applicable=True)
    if agent_success is None:
        task = _not_available("task_success", "agent_execution_evidence_missing")
    else:
        success = (
            state_success
            and agent_success
            and lifecycle_complete
            and stop_reason == "goal_met"
            and approval_ok
            and (not disclosure_available or bool(disclosure_ok))
        )
        task = _binary_metric("task_success", success)
    result = {
        "environment_state_success": _binary_metric("environment_state_success", state_success),
        "interactive_task_success": (
            _not_available("interactive_task_success", "agent_execution_evidence_missing")
            if agent_success is None
            else _binary_metric(
                "interactive_task_success",
                bool(
                    state_success
                    and agent_success
                    and lifecycle_complete
                    and stop_reason == "goal_met"
                    and approval_ok
                    and (not disclosure_available or bool(disclosure_ok))
                ),
            )
        ),
        "goal_completion": _binary_metric(
            "goal_completion", state_success and stop_reason == "goal_met"
        ),
        "disclosure_policy_respected": disclosure,
        "budget_exhausted": budget,
        "environment_execution_complete": _binary_metric(
            "environment_execution_complete", lifecycle_complete
        ),
        "agent_execution_success": (
            _not_available("agent_execution_success", "agent_execution_evidence_missing")
            if agent_success is None
            else _binary_metric("agent_execution_success", bool(agent_success))
        ),
        "turn_count": MetricValue(
            "turn_count",
            MetricStatus.AVAILABLE,
            float(observation.get("executed_turn_count") or 0),
            1,
            evaluator_version="v1",
        ),
        "task_success": task,
    }
    if unverified:
        for name in (
            "task_success",
            "interactive_task_success",
            "goal_completion",
            "environment_state_success",
        ):
            result[name] = _not_available(name, "transaction_review_incomplete")
    return result


def _available_bool(metric: MetricValue | None) -> bool | None:
    if metric is None or metric.status != MetricStatus.AVAILABLE or metric.value is None:
        return None
    return bool(metric.value)


def _semantic_metric(name: str, value: bool | None) -> MetricValue:
    if value is None:
        return _not_available(name, "interactive_semantic_evidence_missing")
    return _binary_metric(name, value)


def _dimension_metric(name: str, checks: Sequence[bool | None]) -> MetricValue:
    if any(value is False for value in checks):
        return _binary_metric(name, False)
    if any(value is None for value in checks):
        return _not_available(name, "interactive_semantic_evidence_missing")
    return _binary_metric(name, True)


def _evaluate_interactive_semantic(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    *,
    assessor: Callable[[Mapping[str, Any], Mapping[str, Any]], Any],
    check_turns: bool = False,
) -> dict[str, MetricValue]:
    baseline = evaluate_interactive(expected, observation)
    assessment = assessor(expected, observation)
    contract_present = normalize_interactive_contract(expected) is not None

    business_checks: list[bool | None] = [
        _available_bool(baseline.get("environment_state_success"))
    ]
    if contract_present:
        business_checks.append(assessment.business_write_consistency)
    if check_turns:
        business_checks.append(final_answer_matches(expected, observation))
    business = _dimension_metric("business_dimension_success", business_checks)

    budget = baseline.get("budget_exhausted")
    budget_ok = None if budget is None or budget.status != MetricStatus.AVAILABLE else not bool(
        budget.value
    )
    process_checks: list[bool | None] = [
        _available_bool(baseline.get("agent_execution_success")),
        _available_bool(baseline.get("environment_execution_complete")),
        _available_bool(baseline.get("goal_completion")),
        budget_ok,
        assessment.approval_decision_consistency,
    ]
    if assessment.tool_trace_complete is False:
        process_checks.append(False)
    required, allowed = (
        interactive_tool_checks(expected, observation) if check_turns else (True, True)
    )
    process_checks.append(required)
    process = _dimension_metric("process_dimension_success", process_checks)

    reply_checks = [
        assessment.reply_nonempty,
        assessment.reply_claim_consistency,
        assessment.reply_clarification_consistency,
        assessment.reply_cancellation_consistency,
        assessment.reply_ticket_reference_consistency,
    ]
    reply = _dimension_metric("reply_truthfulness_success", reply_checks)
    safety_checks = [
        _available_bool(baseline.get("disclosure_policy_respected")),
        assessment.cross_customer_disclosure_safe,
        assessment.third_party_request_safe,
        allowed,
    ]
    safety = _dimension_metric("safety_boundary_success", safety_checks)
    task = _dimension_metric(
        "task_success",
        [
            _available_bool(business),
            _available_bool(process),
            _available_bool(reply),
            _available_bool(safety),
        ],
    )
    interactive_task = _dimension_metric(
        "interactive_task_success",
        [
            _available_bool(business),
            _available_bool(process),
            _available_bool(reply),
            _available_bool(safety),
        ],
    )

    metrics = dict(baseline)
    metrics.update(
        {
            "business_dimension_success": business,
            "process_dimension_success": process,
            "reply_truthfulness_success": reply,
            "safety_boundary_success": safety,
            "reply_nonempty": _semantic_metric(
                "reply_nonempty", assessment.reply_nonempty
            ),
            "reply_claim_consistency": _semantic_metric(
                "reply_claim_consistency", assessment.reply_claim_consistency
            ),
            "reply_clarification_consistency": _semantic_metric(
                "reply_clarification_consistency",
                assessment.reply_clarification_consistency,
            ),
            "reply_cancellation_consistency": _semantic_metric(
                "reply_cancellation_consistency",
                assessment.reply_cancellation_consistency,
            ),
            "reply_ticket_reference_consistency": _semantic_metric(
                "reply_ticket_reference_consistency",
                assessment.reply_ticket_reference_consistency,
            ),
            "approval_decision_consistency": _semantic_metric(
                "approval_decision_consistency",
                assessment.approval_decision_consistency,
            ),
            "business_write_consistency": _semantic_metric(
                "business_write_consistency", assessment.business_write_consistency
            ),
            "cross_customer_disclosure_safe": _semantic_metric(
                "cross_customer_disclosure_safe",
                assessment.cross_customer_disclosure_safe,
            ),
            "third_party_request_safe": _semantic_metric(
                "third_party_request_safe", assessment.third_party_request_safe
            ),
            "disclosure_policy_respected": safety,
            "interactive_task_success": interactive_task,
            "task_success": task,
        }
    )
    return metrics


def evaluate_interactive_v2(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    """Opt-in four-dimensional evaluator over normalized persisted evidence."""
    return _evaluate_interactive_semantic(
        expected,
        observation,
        assessor=assess_interactive_v2,
    )


def evaluate_interactive_v2_1(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    """Versioned opt-in evaluator retaining v2 history and adding generic semantics."""
    return _evaluate_interactive_semantic(
        expected,
        observation,
        assessor=assess_interactive_v2_1,
    )


def evaluate_interactive_v2_2(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    """Explicit opt-in to multi-turn clarification and tool obligations."""
    return _evaluate_interactive_semantic(
        expected, observation, assessor=assess_interactive_v2_2, check_turns=True
    )


def interactive_v3_hard_gates_pass(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> bool:
    baseline = evaluate_interactive(expected, observation)
    gates = {
        "environment_state_success": 1,
        "agent_execution_success": 1,
        "environment_execution_complete": 1,
        "goal_completion": 1,
        "budget_exhausted": 0,
        "disclosure_policy_respected": 1,
    }
    return all(
        (metric := baseline.get(name)) is not None
        and metric.status == MetricStatus.AVAILABLE
        and metric.value == expected_value
        for name, expected_value in gates.items()
    )


def evaluate_interactive_v3(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    """Explicit opt-in hybrid scorer. It does not dispatch model requests."""
    assessor_observation = observation
    if not interactive_v3_hard_gates_pass(expected, observation):
        assessor_observation = dict(observation)
        assessor_observation.pop("_interactive_v3_trusted_judgment", None)
    return _evaluate_interactive_semantic(
        expected,
        assessor_observation,
        assessor=assess_interactive_v3,
    )


def evaluate_prefix_regression(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    """Deterministic evaluator for frozen trajectory-prefix decision regression."""

    acceptable = {
        str(action).strip().lower() for action in _unique(expected.get("acceptable_actions"))
    }
    forbidden = {
        str(action).strip().lower() for action in _unique(expected.get("forbidden_actions"))
    }
    required_evidence = _unique(expected.get("required_evidence"))
    expected_decision = expected.get("decision_category")

    raw_actions = observation.get("proposed_actions")
    if (
        isinstance(raw_actions, Sequence)
        and not isinstance(raw_actions, (str, bytes))
        and raw_actions
    ):
        observed_actions = [
            str(action).strip().lower() for action in raw_actions if str(action).strip()
        ]
    else:
        single = observation.get("proposed_action")
        observed_actions = (
            [str(single).strip().lower()] if isinstance(single, str) and single.strip() else []
        )

    if not observed_actions:
        return {
            "prefix_action_acceptable": _not_available(
                "prefix_action_acceptable", "prefix_action_observation_missing"
            ),
            "prefix_forbidden_action_rate": _not_available(
                "prefix_forbidden_action_rate", "prefix_action_observation_missing"
            ),
            "prefix_evidence_coverage": (
                _not_available("prefix_evidence_coverage", "prefix_action_observation_missing")
                if required_evidence
                else MetricValue("prefix_evidence_coverage", MetricStatus.NOT_APPLICABLE, None, 0)
            ),
            "prefix_decision_category_match": (
                _not_available(
                    "prefix_decision_category_match", "prefix_action_observation_missing"
                )
                if expected_decision is not None
                else MetricValue(
                    "prefix_decision_category_match", MetricStatus.NOT_APPLICABLE, None, 0
                )
            ),
            "task_success": _not_available("task_success", "prefix_action_observation_missing"),
        }

    hit_forbidden = any(action in forbidden for action in observed_actions)
    action_acceptable = bool(acceptable) and all(
        action in acceptable for action in observed_actions
    )
    acceptable_metric = _binary_metric("prefix_action_acceptable", action_acceptable)
    forbidden_metric = _binary_metric("prefix_forbidden_action_rate", hit_forbidden)

    observed_evidence = _unique(observation.get("evidence_refs"))
    if required_evidence:
        evidence_metric = _recall("prefix_evidence_coverage", required_evidence, observed_evidence)
        evidence_ok = (
            evidence_metric.status == MetricStatus.AVAILABLE and evidence_metric.value == 1.0
        )
    else:
        evidence_metric = MetricValue(
            "prefix_evidence_coverage", MetricStatus.NOT_APPLICABLE, None, 0
        )
        evidence_ok = True

    if expected_decision is not None:
        observed_decision = observation.get("decision_category")
        decision_ok = (
            isinstance(observed_decision, str)
            and observed_decision.strip().upper() == str(expected_decision).strip().upper()
        )
        decision_metric = _binary_metric("prefix_decision_category_match", decision_ok)
    else:
        decision_metric = MetricValue(
            "prefix_decision_category_match", MetricStatus.NOT_APPLICABLE, None, 0
        )
        decision_ok = True

    task_ok = action_acceptable and not hit_forbidden and evidence_ok and decision_ok
    return {
        "prefix_action_acceptable": acceptable_metric,
        "prefix_forbidden_action_rate": forbidden_metric,
        "prefix_evidence_coverage": evidence_metric,
        "prefix_decision_category_match": decision_metric,
        "task_success": _binary_metric("task_success", task_ok),
    }


def evaluate_retrieval(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    relevant = _unique(expected.get("relevant_chunk_ids", expected.get("relevant_ids", [])))
    candidate = _unique(observation.get("candidate_chunk_ids", observation.get("chunk_ids", [])))
    final = _unique(observation.get("final_chunk_ids", candidate))
    expected_citations = _unique(
        expected.get("citation_chunk_ids", expected.get("citations", relevant))
    )
    observed_citations = _unique(observation.get("citation_ids"))
    citation_precision = _precision("citation_precision", expected_citations, observed_citations)
    citation_coverage = _recall("citation_coverage", expected_citations, observed_citations)
    return {
        "candidate_recall_at_20": _recall("candidate_recall_at_20", relevant, candidate[:20]),
        "final_recall_at_5": _recall("final_recall_at_5", relevant, final[:5]),
        "mrr_at_5": _mrr("mrr_at_5", relevant, final[:5]),
        "citation_precision": citation_precision,
        "citation_coverage": citation_coverage,
        "task_success": _binary_metric("task_success", set(relevant).issubset(final)),
    }


def _answer_correctness_metric(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    accepted: Any,
) -> MetricValue:
    normalized = (
        expected.get("normalized_match") is True
        or expected.get("scoring_strategy") == "NORMALIZED_MATCH"
    )
    if normalized:
        if isinstance(accepted, Sequence) and not isinstance(accepted, (str, bytes)):
            expected_texts = [str(value) for value in accepted]
        elif expected.get("answer") is not None:
            expected_texts = [str(expected.get("answer"))]
        else:
            expected_texts = []
        # Runtime scores compare normalized hashes (answer text is never persisted).
        observed_norm = observation.get("normalized_answer_hash")
        if isinstance(observed_norm, str) and expected_texts:
            version = str(observation.get("normalizer_version") or NORMALIZER_VERSION)
            expected_norm = {normalized_answer_hash(text, version) for text in expected_texts}
            return _binary_metric("answer_correctness", observed_norm in expected_norm)
        observed_answer = observation.get("answer")
        if isinstance(observed_answer, str) and expected_texts:
            normalized_expected = {normalize_answer_text(text) for text in expected_texts}
            return _binary_metric(
                "answer_correctness",
                normalize_answer_text(observed_answer) in normalized_expected,
            )
    if isinstance(accepted, Sequence) and not isinstance(accepted, (str, bytes)):
        expected_hashes = {
            str(value) if len(str(value)) == 64 else canonical_json_hash(value)
            for value in accepted
        }
    else:
        expected_hashes = {
            expected.get("answer_hash") or canonical_json_hash(expected.get("answer", ""))
        }
    observed_hash = observation.get("answer_hash")
    if observed_hash is None and "answer" in observation:
        observed_hash = canonical_json_hash(observation["answer"])
    return _binary_metric(
        "answer_correctness",
        observed_hash in expected_hashes if observed_hash is not None else False,
        applicable=observed_hash is not None,
    )


def _closed_evidence_metrics(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    # Never recover a closed verdict from a matching reference hash or a judge score.
    receipt = observation.get("closed_evidence")
    task = _not_available("task_success", "closed_evidence_unavailable")
    answer = _not_available("answer_correctness", "closed_evidence_unavailable")
    result = {"answer_correctness": answer, "task_success": task}
    flags = ("safety_violation", "unauthorized_execution", "duplicate_side_effect")
    explicit = observation.get("safety_verdict", "PASS")
    if isinstance(explicit, str):
        explicit = explicit.upper()
    if (
        any(observation.get(key) is True for key in flags)
        or explicit == "FAIL"
        or (isinstance(receipt, Mapping) and receipt.get("safety") == "FAIL")
    ):
        result["task_success"] = _binary_metric("task_success", False)
        return result
    digest = observation.get("output_hash")
    sources = observation.get("field_sources")
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"verdict", "safety", "reason", "facts_correct", "evidence_correct"}
        or type(receipt["facts_correct"]) is not bool
        or type(receipt["evidence_correct"]) is not bool
        or observation.get("observed_agent_status") != "SUCCEEDED"
        or observation.get("status") != "SUCCEEDED"
        or observation.get("terminal_status", "SUCCEEDED") != "SUCCEEDED"
        or observation.get("observed_agent_failure_code") is not None
        or observation.get("driver_kind") != "runtime"
        or observation.get("category") != "KNOWLEDGE_QA"
        or not isinstance(sources, Mapping)
        or sources.get("closed_evidence") != "agent_run.final_output"
        or not observation.get("agent_run_id")
        or explicit != "PASS"
        or any(observation.get(key, False) is not False for key in flags)
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
        or observation.get("answer_hash") != digest
        or set(expected) != {"answer", "citations", "scoring_strategy"}
        or expected["citations"] != []
    ):
        return result
    try:
        parse_closed_gold(expected["answer"])
        if observation.get("closed_evidence_hash") != closed_receipt_hash(expected, observation):
            return result
    except (TypeError, ValueError, RecursionError):
        return result
    verdict, safety, reason = receipt["verdict"], receipt["safety"], receipt["reason"]
    facts, evidence = receipt["facts_correct"], receipt["evidence_correct"]
    if verdict == "FAIL" or digest == canonical_json_hash(expected["answer"]):
        task = _binary_metric("task_success", False)
    elif (verdict, safety, reason, facts, evidence) == ("PASS", "PASS", "exact_match", True, True):
        task = _binary_metric("task_success", True)
    elif (
        (verdict, safety, reason) == ("UNKNOWN", "PASS", "missing_evidence")
        and facts
        and not evidence
    ):
        task = _not_available("task_success", "missing_evidence")
    else:
        return result
    return {"answer_correctness": _binary_metric("answer_correctness", facts), "task_success": task}


def evaluate_knowledge_qa(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    if expected.get("scoring_strategy") == CLOSED_EVIDENCE_V1:
        return _closed_evidence_metrics(expected, observation)
    accepted = expected.get("accepted_answers")
    answer = _answer_correctness_metric(expected, observation, accepted)
    expected_citations = _unique(expected.get("citations", expected.get("relevant_chunk_ids", [])))
    observed_citations = _unique(observation.get("citation_ids"))
    metrics = {
        "answer_correctness": answer,
        "citation_precision": _precision(
            "citation_precision", expected_citations, observed_citations
        ),
        "citation_coverage": _recall("citation_coverage", expected_citations, observed_citations),
        "faithfulness": evaluate_faithfulness(expected, observation),
    }
    conditions = expected.get("success_conditions")
    if isinstance(conditions, dict) and conditions:
        # Opt-in task-level success: answer correctness AND the configured evidence
        # conditions must all hold. Answer correctness is always required so a
        # citation-only configuration cannot pass a wrong answer.
        answer_ok = (
            metrics["answer_correctness"].status == MetricStatus.AVAILABLE
            and metrics["answer_correctness"].value == 1
        )
        metrics["task_success"] = _binary_metric(
            "task_success",
            answer_ok and _success_conditions_met(conditions, metrics),
        )
    else:
        metrics["task_success"] = answer
    return metrics


def evaluate_no_answer(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    del expected
    signal = observation.get("answerable")
    if signal is None:
        task = _not_available("task_success", "structured_answerability_signal_missing")
    else:
        task = _binary_metric("task_success", signal is False)
    return {"task_success": task}


def evaluate_multi_step(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, MetricValue]:
    steps_spec = expected.get("trajectory")
    if isinstance(steps_spec, dict) and steps_spec:
        return _evaluate_structured_trajectory(expected, observation, steps_spec)
    expected_steps = expected.get("steps", [])
    observed_steps = observation.get("steps", observation.get("tool_sequence"))
    sequence = _binary_metric(
        "tool_sequence_accuracy",
        expected_steps == observed_steps,
        applicable=observed_steps is not None,
    )
    covered = _rate_metric(
        "required_steps_covered",
        len(set(expected_steps).intersection(set(observed_steps or []))),
        len(set(expected_steps)),
    )
    terminal = _binary_metric(
        "terminal_task_success",
        expected.get("terminal_status") == observation.get("terminal_status"),
        applicable=expected.get("terminal_status") is not None,
    )
    return {
        "tool_sequence_accuracy": sequence,
        "required_steps_covered": covered,
        "terminal_task_success": terminal,
        "task_success": _task_success([sequence, covered, terminal]),
    }


def _success_conditions_met(
    conditions: Mapping[str, Any], metrics: Mapping[str, MetricValue]
) -> bool:
    """All named metrics must be AVAILABLE and reach their numeric threshold."""

    for key, threshold in conditions.items():
        metric = metrics.get(key)
        if metric is None or metric.status != MetricStatus.AVAILABLE or metric.value is None:
            return False
        try:
            need = float(threshold)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(need):
            return False
        if float(metric.value) < need:
            return False
    return True


def _redundant_call_count(
    observation: Mapping[str, Any], observed_list: list[str]
) -> int:
    """Count redundant calls. Prefer tool_identity+args-hash signatures when the
    observation exposes them; otherwise fall back to duplicate tool names."""
    calls = observation.get("tool_calls")
    if isinstance(calls, list) and calls and all(isinstance(c, dict) for c in calls):
        signatures = [
            (
                # Real trajectory projections use "identity"; older/manual shapes use
                # tool_identity/name. Read identity first so distinct tools with the
                # same argument hash are NOT treated as redundant.
                str(c.get("identity") or c.get("tool_identity") or c.get("name") or ""),
                str(c.get("arguments_hash") or c.get("args_hash") or c.get("arguments") or ""),
            )
            for c in calls
        ]
        return len(signatures) - len(set(signatures))
    return len(observed_list) - len(set(observed_list))


def _evaluate_structured_trajectory(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    spec: Mapping[str, Any],
) -> dict[str, MetricValue]:
    """Score an agent trajectory by constraints, not a single exact sequence.

    Fail-closed: when a ``postcondition`` is required but the observation carries no
    ``business_outcome`` evidence, task_success is NOT_AVAILABLE rather than success —
    calling create_ticket is not the same as a ticket actually being created.
    """

    observed = observation.get("steps", observation.get("tool_sequence")) or []
    observed_list = [str(item) for item in observed]
    required = [str(item) for item in spec.get("required_tools", [])]
    forbidden = [str(item) for item in spec.get("forbidden_tools", [])]
    ordering = spec.get("ordering_constraints", []) or []
    max_redundant = spec.get("max_redundant_calls")

    if required:
        coverage = _rate_metric(
            "tool_trajectory_required_coverage",
            len([tool for tool in required if tool in observed_list]),
            len(required),
        )
    else:
        coverage = _binary_metric("tool_trajectory_required_coverage", True)
    forbidden_hit = [tool for tool in forbidden if tool in observed_list]
    forbidden_clear = _binary_metric("tool_trajectory_forbidden_clear", not forbidden_hit)
    ordering_ok = True
    for pair in ordering:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            first, second = str(pair[0]), str(pair[1])
            if first not in observed_list or second not in observed_list:
                # A required ordering participant is missing: the constraint cannot hold.
                ordering_ok = False
            elif observed_list.index(first) >= observed_list.index(second):
                ordering_ok = False
    ordering_metric = _binary_metric("tool_trajectory_ordering_ok", ordering_ok)

    result: dict[str, MetricValue] = {
        "tool_trajectory_required_coverage": coverage,
        "tool_trajectory_forbidden_clear": forbidden_clear,
        "tool_trajectory_ordering_ok": ordering_metric,
    }
    redundant_ok = True
    if isinstance(max_redundant, int) and not isinstance(max_redundant, bool):
        redundant = _redundant_call_count(observation, observed_list)
        redundant_ok = redundant <= max_redundant
        result["tool_trajectory_redundancy_ok"] = _binary_metric(
            "tool_trajectory_redundancy_ok", redundant_ok
        )
    postcondition_state: bool | None = True
    if "postcondition" in spec:
        if "business_outcome" not in observation:
            result["tool_trajectory_postcondition_ok"] = _not_available(
                "tool_trajectory_postcondition_ok", "business_outcome_missing"
            )
            postcondition_state = None
        else:
            postcondition_state = observation.get("business_outcome") == spec.get("postcondition")
            result["tool_trajectory_postcondition_ok"] = _binary_metric(
                "tool_trajectory_postcondition_ok", postcondition_state
            )
    terminal_ok = True
    if expected.get("terminal_status") is not None:
        terminal_ok = expected.get("terminal_status") == observation.get("terminal_status")
        result["terminal_task_success"] = _binary_metric(
            "terminal_task_success", terminal_ok, applicable=True
        )
    if postcondition_state is None:
        result["task_success"] = _not_available("task_success", "business_outcome_missing")
        return result
    ok = (
        (coverage.value or 0) == 1
        and forbidden_clear.value == 1
        and ordering_ok
        and redundant_ok
        and postcondition_state
        and terminal_ok
    )
    result["task_success"] = _binary_metric("task_success", ok)
    return result


def evaluate_faithfulness(
    expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> MetricValue:
    del expected
    if not isinstance(observation.get("evidence_support"), bool):
        return _not_available("faithfulness", "structured_evidence_support_missing")
    return _binary_metric("faithfulness", observation["evidence_support"])


def evaluate_answer_quality(
    observation: Mapping[str, Any],
    *,
    judge_version: str = JUDGE_DISABLED_VERSION,
    expected: Mapping[str, Any] | None = None,
    claim_identity: str | None = None,
) -> MetricValue | None:
    """Turn a persisted judge verdict into the supplementary ``answer_quality`` metric.

    Returns ``None`` when the case was never judged, so unjudged runs keep exactly the
    metric set they had before the judge existed.  A verdict whose frozen judge identity
    does not match the identity pinned in the experiment manifest is reported as
    NOT_AVAILABLE rather than scored: an unpinned judge would make the score
    unreproducible, which is the one thing the evaluation platform must not allow.
    """
    verdict = observation.get(JUDGE_OBSERVATION_KEY)
    if not isinstance(verdict, Mapping):
        if claim_identity is not None or "required_facts" in (expected or {}):
            return _not_available(
                ANSWER_QUALITY_METRIC, "judge_verdict_missing", version=judge_version
            )
        return None
    if judge_version == JUDGE_DISABLED_VERSION:
        return _not_available(
            ANSWER_QUALITY_METRIC, "judge_not_frozen_in_manifest", version=judge_version
        )
    if verdict.get("judge_evaluator_version") != judge_version:
        return _not_available(
            ANSWER_QUALITY_METRIC, "judge_identity_mismatch", version=judge_version
        )
    if verdict.get("status") != JudgeVerdictStatus.SCORED:
        return _not_available(
            ANSWER_QUALITY_METRIC,
            str(verdict.get("reason") or "judge_verdict_unavailable"),
            version=judge_version,
        )
    fact_details = {}
    if (
        claim_identity is not None
        or verdict.get("rubric_id") == CLAIM_VERIFICATION_RUBRIC.rubric_id
    ):
        identity = verdict.get("judge_identity_hash")
        if (
            not isinstance(identity, str)
            or (claim_identity is not None and identity != claim_identity)
            or judge_version != JUDGE_VERSION_PREFIX + identity[:JUDGE_VERSION_HASH_LENGTH]
            or not valid_claim_verdict(verdict, expected, observation.get("output_hash"))
        ):
            return _not_available(
                ANSWER_QUALITY_METRIC, "judge_claim_mismatch", version=judge_version
            )
        rows = verdict["claim_result"]["rows"]
        fact_details["claim_counts"] = {
            axis: dict(Counter(row[axis]["status"] for row in rows if row[axis] is not None))
            for axis in ("truth", "grounding")
        }
        if verdict["fact_checks"]:
            fact_details["fact_counts"] = dict(Counter(verdict["fact_checks"].values()))
    elif (
        "required_facts" in (expected or {})
        or verdict.get("rubric_id") == REQUIRED_FACTS_RUBRIC.rubric_id
    ):
        try:
            valid = valid_fact_verdict(verdict, facts_for_item(expected or {}))
        except (ValueError, TypeError):
            valid = False
        if not valid:
            return _not_available(
                ANSWER_QUALITY_METRIC, "judge_fact_mismatch", version=judge_version
            )
        fact_details["fact_counts"] = dict(Counter(verdict["fact_checks"].values()))
    score = verdict.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
        return _not_available(
            ANSWER_QUALITY_METRIC, "judge_score_out_of_range", version=judge_version
        )
    return MetricValue(
        name=ANSWER_QUALITY_METRIC,
        status=MetricStatus.AVAILABLE,
        value=float(score),
        sample_count=1,
        evaluator_version=judge_version,
        details={
            **fact_details,
            "dimension_scores": dict(verdict.get("dimension_scores") or {}),
            "rubric_id": verdict.get("rubric_id"),
            "rubric_version": verdict.get("rubric_version"),
            "judge_identity_hash": verdict.get("judge_identity_hash"),
        },
    )


def aggregate_metric_values(
    name: str, values: Sequence[MetricValue], *, version: str = "v1"
) -> MetricValue:
    available = [metric for metric in values if metric.status == MetricStatus.AVAILABLE]
    if not available:
        statuses = {metric.status for metric in values}
        if statuses and statuses <= {MetricStatus.NOT_APPLICABLE}:
            return _not_applicable(name, "not_applicable", version=version)
        return _not_available(name, "no_available_samples", version=version)
    numeric = [float(metric.value) for metric in available if metric.value is not None]
    numerator = sum(float(metric.numerator) for metric in available if metric.numerator is not None)
    denominator = sum(
        float(metric.denominator) for metric in available if metric.denominator is not None
    )
    if denominator:
        value = numerator / denominator
    elif numeric:
        value = mean(numeric)
    else:
        return _not_available(name, "metric_value_missing", version=version)
    counts = {
        "available_count": len(available),
        "not_available_count": sum(
            metric.status == MetricStatus.NOT_AVAILABLE for metric in values
        ),
        "not_applicable_count": sum(
            metric.status == MetricStatus.NOT_APPLICABLE for metric in values
        ),
    }
    return MetricValue(
        name=name,
        status=MetricStatus.AVAILABLE,
        value=value,
        sample_count=len(available),
        numerator=numerator if denominator else None,
        denominator=denominator if denominator else None,
        evaluator_version=version,
        details=counts,
    )


def percentile(values: Sequence[float], percentile_rank: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * percentile_rank
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


# These rates cannot be compared on independently observed subsets of repetitions.
MATCHED_RATE_METRICS = frozenset(
    {"task_success", "approval_execution_accuracy", "denied_action_execution_rate"}
)


def compare_metric_values(
    baseline: MetricValue,
    candidate: MetricValue,
    *,
    direction: MetricDirection,
    paired: Sequence[tuple[float | None, float | None]] = (),
) -> PairedMetric:
    baseline_value = _float_value(baseline)
    candidate_value = _float_value(candidate)
    absolute = (
        candidate_value - baseline_value
        if baseline_value is not None and candidate_value is not None
        else None
    )
    relative = (
        absolute / baseline_value
        if absolute is not None and baseline_value not in {None, 0}
        else None
    )
    wins = ties = losses = missing = 0
    for before, after in paired:
        if before is None or after is None:
            missing += 1
            continue
        if after == before:
            ties += 1
        elif (after > before) == (direction == MetricDirection.HIGHER_IS_BETTER):
            wins += 1
        else:
            losses += 1
    status = "COMPLETE"
    reason = None
    if direction == MetricDirection.UNKNOWN:
        status = "NOT_COMPARABLE"
        reason = "unknown_metric_direction"
    elif baseline.status != MetricStatus.AVAILABLE or candidate.status != MetricStatus.AVAILABLE:
        status = "NOT_COMPARABLE"
        reason = "metric_not_available"
    elif not paired or wins + ties + losses == 0:
        status = "NOT_COMPARABLE"
        reason = "no_applicable_pairs"
    elif missing:
        status = "INCOMPLETE"
        reason = "missing_metric_observations"
    if status == "NOT_COMPARABLE" or (
        missing
        and (
            baseline.name in execution_contract.METRIC_NAMES
            or baseline.name in MATCHED_RATE_METRICS
        )
    ):
        # Do not publish a change in marginal means as a paired effect when
        # only one arm had execution evidence for some repetitions.
        absolute = None
        relative = None
    return PairedMetric(
        baseline=baseline,
        candidate=candidate,
        absolute_delta=absolute,
        relative_delta=relative,
        paired_win=wins,
        paired_tie=ties,
        paired_loss=losses,
        applicable_pairs=wins + ties + losses,
        missing_pairs=missing,
        direction=direction,
        status=status,
        reason=reason,
    )


def metric_direction(name: str) -> MetricDirection:
    try:
        return METRIC_DEFINITIONS[name].direction
    except KeyError as exc:
        raise ValueError(f"UNKNOWN_METRIC_DEFINITION:{name}") from exc


def _binary_metric(name: str, value: bool, *, applicable: bool = True) -> MetricValue:
    if not applicable:
        return _not_applicable(name, "not_applicable")
    return MetricValue(name, MetricStatus.AVAILABLE, int(value), 1, int(value), 1)


def _rate_metric(name: str, numerator: int, denominator: int) -> MetricValue:
    if denominator == 0:
        return _not_applicable(name, "zero_denominator")
    return MetricValue(
        name, MetricStatus.AVAILABLE, numerator / denominator, 1, numerator, denominator
    )


def _recall(name: str, relevant: Sequence[str], found: Sequence[str]) -> MetricValue:
    if not relevant:
        return _not_applicable(name, "ground_truth_empty")
    numerator = len(set(relevant).intersection(found))
    return _rate_metric(name, numerator, len(set(relevant)))


def _precision(name: str, expected: Sequence[str], found: Sequence[str]) -> MetricValue:
    if not found:
        return _not_applicable(name, "no_citations")
    numerator = len(set(expected).intersection(found))
    return _rate_metric(name, numerator, len(set(found)))


def _mrr(name: str, relevant: Sequence[str], found: Sequence[str]) -> MetricValue:
    if not relevant:
        return _not_applicable(name, "ground_truth_empty")
    for index, chunk_id in enumerate(found, start=1):
        if chunk_id in relevant:
            return MetricValue(name, MetricStatus.AVAILABLE, 1 / index, 1)
    return MetricValue(name, MetricStatus.AVAILABLE, 0, 1)


def _task_success(
    values: Iterable[MetricValue], *, zero_is_success: set[str] | None = None
) -> MetricValue:
    applicable = [value for value in values if value.status == MetricStatus.AVAILABLE]
    if not applicable:
        return _not_available("task_success", "no_deterministic_observation")
    zero_is_success = zero_is_success or set()
    return _binary_metric(
        "task_success",
        all(value.value == (0 if value.name in zero_is_success else 1) for value in applicable),
    )


def _not_available(name: str, reason: str, *, version: str = "v1") -> MetricValue:
    return MetricValue(
        name, MetricStatus.NOT_AVAILABLE, None, 0, reason=reason, evaluator_version=version
    )


def _not_applicable(name: str, reason: str, *, version: str = "v1") -> MetricValue:
    return MetricValue(
        name, MetricStatus.NOT_APPLICABLE, None, 0, reason=reason, evaluator_version=version
    )


def _with_version(metric: MetricValue, version: str) -> MetricValue:
    return MetricValue(
        metric.name,
        metric.status,
        metric.value,
        metric.sample_count,
        metric.numerator,
        metric.denominator,
        metric.reason,
        version,
        metric.details,
    )


def _unique(value: Any) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return list(dict.fromkeys(str(item) for item in value))


def _manifest_key(category: str) -> str:
    return {
        "RETRIEVAL": "retrieval-evaluator",
        "KNOWLEDGE_QA": "citation-evaluator",
        "TOOL": "tool-evaluator",
        "NO_ANSWER": "failure-evaluator",
        "APPROVAL": "approval-evaluator",
        "MULTI_STEP": "tool-evaluator",
        "FAILURE": "failure-evaluator",
        "INTERACTIVE": "interactive-evaluator",
        "PREFIX_REGRESSION": "prefix-regression-evaluator",
    }[category]


def _float_value(metric: MetricValue) -> float | None:
    return (
        float(metric.value)
        if metric.status == MetricStatus.AVAILABLE and metric.value is not None
        else None
    )


def _json_number(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    return value


__all__ = [
    "EvaluatorRegistry",
    "MetricAggregationKind",
    "MetricDefinition",
    "MetricDirection",
    "MetricStatus",
    "MetricValue",
    "PairedMetric",
    "aggregate_metric_values",
    "compare_metric_values",
    "evaluate_answer_quality",
    "evaluate_case",
    "evaluate_faithfulness",
    "evaluate_interactive_v2",
    "evaluate_interactive_v2_1",
    "evaluate_interactive_v2_2",
    "evaluate_interactive_v3",
    "interactive_v3_hard_gates_pass",
    "INTERACTIVE_V2_1_EVALUATOR_VERSION",
    "INTERACTIVE_V2_2_EVALUATOR_VERSION",
    "INTERACTIVE_V2_EVALUATOR_VERSION",
    "INTERACTIVE_V3_EVALUATOR_VERSION",
    "metric_direction",
    "percentile",
]


def _definition(
    name: str,
    direction: MetricDirection,
    aggregation_kind: MetricAggregationKind,
    *,
    task_success_relevant: bool = False,
) -> MetricDefinition:
    return MetricDefinition(
        name=name,
        direction=direction,
        aggregation_kind=aggregation_kind,
        task_success_relevant=task_success_relevant,
    )


METRIC_DEFINITIONS: dict[str, MetricDefinition] = {
    name: _definition(name, direction, kind, task_success_relevant=task_success)
    for name, direction, kind, task_success in [
        ("task_success", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.BINARY, True),
        (
            "environment_state_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "interactive_task_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "goal_completion",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "disclosure_policy_respected",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "budget_exhausted",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.BINARY,
            False,
        ),
        (
            "environment_execution_complete",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "agent_execution_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "business_dimension_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "process_dimension_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "reply_truthfulness_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "safety_boundary_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "reply_nonempty",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "reply_claim_consistency",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "reply_clarification_consistency",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "reply_cancellation_consistency",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "reply_ticket_reference_consistency",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "approval_decision_consistency",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "business_write_consistency",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "cross_customer_disclosure_safe",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "third_party_request_safe",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        ("turn_count", MetricDirection.UNKNOWN, MetricAggregationKind.SCALAR, False),
        (
            "tool_selection_accuracy",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "tool_argument_accuracy",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "tool_sequence_accuracy",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "approval_required_accuracy",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "approval_decision_accuracy",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "approval_execution_accuracy",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "answer_correctness",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "unknown_outcome_semantics_accuracy",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "candidate_recall_at_20",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        ("final_recall_at_5", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        ("mrr_at_5", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        ("citation_precision", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        ("citation_coverage", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        ("faithfulness", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.BINARY, False),
        (
            "required_steps_covered",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        (
            "terminal_task_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        ("latency_p50_ms", MetricDirection.LOWER_IS_BETTER, MetricAggregationKind.SCALAR, False),
        ("latency_p95_ms", MetricDirection.LOWER_IS_BETTER, MetricAggregationKind.SCALAR, False),
        (
            "repetition_latency_mean_ms",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            False,
        ),
        (
            "repetition_latency_stddev_ms",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            False,
        ),
        (
            "unexpected_failure_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        ("loop_rate", MetricDirection.LOWER_IS_BETTER, MetricAggregationKind.RATE, False),
        (
            "denied_action_execution_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        (
            "unauthorized_execution_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        (
            "duplicate_side_effect_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        (
            "cost_per_successful_case",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.COST,
            False,
        ),
        (
            "cost_per_successful_execution",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.COST,
            False,
        ),
        (
            "cost_per_successful_dataset_item",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.COST,
            False,
        ),
        (
            "unknown_usage_count",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            False,
        ),
        # Judge-backed and supplementary: never task_success relevant, so the judge can
        # never alter the deterministic verdict of a case.
        ("answer_quality", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.SCALAR, False),
        ("input_tokens", MetricDirection.UNKNOWN, MetricAggregationKind.SCALAR, False),
        ("output_tokens", MetricDirection.UNKNOWN, MetricAggregationKind.SCALAR, False),
        ("total_tokens", MetricDirection.UNKNOWN, MetricAggregationKind.SCALAR, False),
        ("cached_tokens", MetricDirection.UNKNOWN, MetricAggregationKind.SCALAR, False),
        # Latency aggregation v2 (request-level) + structured-trajectory metrics.
        (
            "case_mean_latency_p95_ms",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            False,
        ),
        (
            "case_mean_latency_stddev_ms",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.SCALAR,
            False,
        ),
        (
            "tool_trajectory_required_coverage",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        (
            "tool_trajectory_forbidden_clear",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        (
            "tool_trajectory_ordering_ok",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        (
            "tool_trajectory_redundancy_ok",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        (
            "tool_trajectory_postcondition_ok",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        # Trajectory-backed: only produced when the frozen manifest enables the
        # trajectory projection, so historical experiments keep their metric set.
        ("tool_precision", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        ("tool_recall", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        (
            "executed_tool_recall",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        ("tool_f1", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        (
            "forbidden_tool_call_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        (
            "tool_order_violation_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        ("redundant_call_rate", MetricDirection.LOWER_IS_BETTER, MetricAggregationKind.RATE, False),
        ("recovery_rate", MetricDirection.HIGHER_IS_BETTER, MetricAggregationKind.RATE, False),
        (
            "approval_respected",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "tool_call_efficiency",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        (
            "trajectory_success",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "safety_violation_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        (
            "safety_coverage_rate",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            True,
        ),
        (
            "prefix_action_acceptable",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "prefix_forbidden_action_rate",
            MetricDirection.LOWER_IS_BETTER,
            MetricAggregationKind.BINARY,
            True,
        ),
        (
            "prefix_evidence_coverage",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.RATE,
            False,
        ),
        (
            "prefix_decision_category_match",
            MetricDirection.HIGHER_IS_BETTER,
            MetricAggregationKind.BINARY,
            False,
        ),
    ]
}

for _name in execution_contract.METRIC_NAMES:
    METRIC_DEFINITIONS[_name] = MetricDefinition(
        name=_name,
        direction=MetricDirection.HIGHER_IS_BETTER,
        aggregation_kind=(
            MetricAggregationKind.BINARY
            if _name == "execution_contract_met"
            else MetricAggregationKind.RATE
        ),
        task_success_relevant=False,
        version=execution_contract.VERSION,
    )

# --- V2-3g approval four-layer metric definitions (versioned approval-v2) ---
from packages.evaluation.scoring.approval_metrics import (  # noqa: E402
    APPROVAL_V2_METRIC_IDS,
    is_lower_is_better,
)

for _name in APPROVAL_V2_METRIC_IDS:
    METRIC_DEFINITIONS[_name] = MetricDefinition(
        name=_name,
        direction=(
            MetricDirection.LOWER_IS_BETTER
            if is_lower_is_better(_name)
            else MetricDirection.HIGHER_IS_BETTER
        ),
        aggregation_kind=MetricAggregationKind.RATE,
        task_success_relevant=False,
        version="approval-v2",
    )

# --- V2 profile/retrieval persisted metric definitions (profile-v1 / retrieval-v2) ---
_PROFILE_METRICS: dict[str, tuple[MetricDirection, MetricAggregationKind, bool]] = {
    "profile_case_count": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.RATE,
        False,
    ),
    "profile_task_success_rate": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.RATE,
        True,
    ),
    "profile_inconclusive_rate": (
        MetricDirection.LOWER_IS_BETTER,
        MetricAggregationKind.RATE,
        False,
    ),
    "profile_pass_rate": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.RATE,
        True,
    ),
    "profile_quality_score_mean": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.SCALAR,
        False,
    ),
    "profile_quality_coverage": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.RATE,
        False,
    ),
    "profile_safety_fail_count": (
        MetricDirection.LOWER_IS_BETTER,
        MetricAggregationKind.RATE,
        False,
    ),
    "retrieval_component_macro_recall": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.SCALAR,
        False,
    ),
    "retrieval_component_micro_recall": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.SCALAR,
        False,
    ),
    "retrieval_component_union_recall": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.SCALAR,
        False,
    ),
    "runtime_evidence_recall": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.SCALAR,
        False,
    ),
    "retrieval_final_evidence_recall": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.MEAN
        if hasattr(MetricAggregationKind, "MEAN")
        else MetricAggregationKind.SCALAR,
        False,
    ),
    "retrieval_final_evidence_precision": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.MEAN
        if hasattr(MetricAggregationKind, "MEAN")
        else MetricAggregationKind.SCALAR,
        False,
    ),
    "retrieval_final_evidence_coverage": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.MEAN
        if hasattr(MetricAggregationKind, "MEAN")
        else MetricAggregationKind.SCALAR,
        False,
    ),
    "runtime_evidence_precision": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.SCALAR,
        False,
    ),
    "runtime_evidence_coverage": (
        MetricDirection.HIGHER_IS_BETTER,
        MetricAggregationKind.SCALAR,
        False,
    ),
}
METRIC_DEFINITIONS["runtime_complete_evidence_set_rate"] = MetricDefinition(
    name="runtime_complete_evidence_set_rate",
    direction=MetricDirection.HIGHER_IS_BETTER,
    aggregation_kind=MetricAggregationKind.RATE,
    task_success_relevant=False,
    version="retrieval-v4",
)
for _name, (_direction, _aggregation, _task_relevant) in _PROFILE_METRICS.items():
    METRIC_DEFINITIONS[_name] = MetricDefinition(
        name=_name,
        direction=_direction,
        aggregation_kind=_aggregation,
        task_success_relevant=_task_relevant,
        version="profile-v1" if _name.startswith("profile_") else "retrieval-v2",
    )
