"""Immutable, explicit release-gate policy and decision evaluation."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from packages.control_plane.rbac import EVALUATION_READ, MANAGE_RELEASE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.metrics import MATCHED_RATE_METRICS, EvaluatorRegistry, MetricDirection
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentComparison,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    EvaluationReleaseGateDecision,
    EvaluationReleaseGatePolicy,
)
from packages.evaluation.release_integrity import scoring_manifest_matches, verify_decision_plan

_RULES = frozenset(
    {
        "NO_REGRESSION",
        "MAX_ABSOLUTE_REGRESSION",
        "MAX_RELATIVE_REGRESSION",
        "MIN_VALUE",
        "MAX_VALUE",
        "TRADEOFF",
        "REQUIRED_EVIDENCE_LEVEL",
        "MIN_PASS_HAT_K",
        "MIN_CI_LOWER_BOUND",
        "NON_INFERIORITY",
    }
)
_BASE_RULE_KEYS = frozenset({"metric", "rule", "required", "safety"})
_TOLERANCE_RULES = frozenset({"MAX_ABSOLUTE_REGRESSION", "MAX_RELATIVE_REGRESSION", "TRADEOFF"})
_EVIDENCE_LEVEL_RANK = {
    "DETERMINISTIC_CONFORMANCE": 0,
    "CONTROLLED_SIMULATION": 1,
    "REAL_PROVIDER": 2,
    "PRODUCTION_SAMPLE": 3,
}
_EVIDENCE_LEVEL_METRIC = "evidence_level"
_PASS_HAT_K_METRIC = "pass_hat_k"
_SAFE_PASS_HAT_K_METRIC = "safe_pass_hat_k"
_PAIRED_METRIC = "success_rate_delta"
_MIN_PAIRED_CASES = 10
_MIN_COMPLETE_CASE_RATE = 0.5
_METRIC_MISMATCHES = frozenset({"currency_mismatch", "evaluator_version_mismatch"})
# Versioned so historical decisions computed under earlier gate semantics are never
# silently reinterpreted by newer logic.
RELEASE_GATE_METHOD_VERSION = "release_gate_v3"
_TRANSITIONAL_GATE_METHOD_VERSION = "release_gate_v2"
_KNOWN_GATE_METHOD_VERSIONS = frozenset(
    {_TRANSITIONAL_GATE_METHOD_VERSION, RELEASE_GATE_METHOD_VERSION}
)


def _constant_case_bounds(paired: Mapping[str, Any], delta: float) -> tuple[float, float] | None:
    """Conservative two-sided 95% bounds for a complete constant success delta.

    For independent case deltas X in [-1,1], P(min X >= d) is at most
    ((1 + mean)/(1 + d))**n by Markov on X+1 and independence. Invert
    this and the symmetric maximum bound at 0.025 per tail. Count cases,
    never repetitions. A constant empirical delta is not a point guarantee.
    """
    cases = paired.get("cases")
    if (
        paired.get("method_version") != "matched_repetitions_v1"
        or paired["interval"].get("method") != "paired_bootstrap"
        or type(paired.get("missing_repetitions")) is not int
        or paired.get("missing_repetitions") != 0
        or type(paired.get("planned_repetitions")) is not int
        or paired.get("missing_pairs")
        or not isinstance(cases, list)
        or len(cases) != paired["pair_count"]
        or not -1 <= delta <= 1
    ):
        return None
    seen = set()
    planned = 0
    for case in cases:
        if not isinstance(case, Mapping):
            return None
        key = case.get("case_key")
        count = case.get("planned_repetitions")
        if (
            not isinstance(key, str)
            or not key
            or key in seen
            or type(count) is not int
            or count <= 0
            or type(case.get("matched_repetitions")) is not int
            or case["matched_repetitions"] != count
            or type(case.get("baseline_missing")) is not int
            or type(case.get("candidate_missing")) is not int
            or case.get("baseline_missing") != 0
            or case.get("candidate_missing") != 0
            or _number(case.get("delta")) != delta
        ):
            return None
        seen.add(key)
        planned += count
    if planned != paired.get("planned_repetitions"):
        return None
    weight = 0.025 ** (1 / len(cases))
    return (1 + delta) * weight - 1, 1 - (1 - delta) * weight


def _decision_hash_payload(
    *,
    comparison_hash: str,
    policy_hash: str,
    status: str,
    rule_results: list[dict[str, Any]],
    reasons: list[str],
    method_version: str | None,
) -> str:
    """Integrity hash over a gate decision.

    New decisions include ``method_version`` so the version marker is tamper-evident.
    Historical rows (``method_version is None``) keep the legacy hash formula so their
    signatures still verify without recomputing old gate semantics.
    """
    payload: dict[str, Any] = {
        "comparison_hash": comparison_hash,
        "policy_hash": policy_hash,
        "status": status,
        "rule_results": rule_results,
        "reasons": reasons,
    }
    if method_version is not None:
        payload["method_version"] = method_version
    return canonical_json_hash(payload)


def validate_gate_method_version(method_version: str | None) -> str:
    if method_version is None or method_version not in _KNOWN_GATE_METHOD_VERSIONS:
        raise AgentHubError(
            "RELEASE_GATE_DECISION_INTEGRITY_ERROR",
            "The release gate decision method version is unknown.",
            409,
        )
    return method_version


def validate_current_gate_method_version(method_version: str | None) -> str:
    method_version = validate_gate_method_version(method_version)
    if method_version != RELEASE_GATE_METHOD_VERSION:
        raise AgentHubError(
            "RELEASE_GATE_METHOD_NOT_CURRENT",
            "Only the current release gate method can create a decision.",
            409,
        )
    return method_version


def regate_decision_identity(
    *,
    comparison_hash: str,
    policy_hash: str,
    status: str,
    rule_results: list[dict[str, Any]],
    reasons: list[str],
    method_version: str,
    supersedes_decision_id: Any,
    evidence_assessment_id: Any = None,
    evidence_assessment_hash: str | None = None,
    scoring_run_id: Any = None,
) -> str:
    """Deterministic identity for a REGATE decision (idempotent for identical inputs+method)."""
    validate_gate_method_version(method_version)
    payload = {
        "comparison_hash": comparison_hash,
        "policy_hash": policy_hash,
        "status": status,
        "rule_results": rule_results,
        "reasons": reasons,
        "method_version": method_version,
        "supersedes_decision_id": str(supersedes_decision_id) if supersedes_decision_id else None,
        "evidence_assessment_hash": evidence_assessment_hash,
        "scoring_run_id": str(scoring_run_id) if scoring_run_id else None,
    }
    if method_version == RELEASE_GATE_METHOD_VERSION:
        payload["evidence_assessment_id"] = (
            str(evidence_assessment_id) if evidence_assessment_id else None
        )
    return canonical_json_hash(payload)


def _verify_decision_hash(decision: Any) -> None:
    """Verify a gate decision's integrity hash, tolerating the FIX-14 transitional shape.

    Persisted shapes include:
    - NULL method_version  -> legacy formula (no method_version in hash);
    - ``release_gate_v2`` written before FIX-20 (method_version stored but hashed with the
      legacy formula) -> accept only if the legacy formula matches (transitional);
    - ``release_gate_v2`` current -> hash includes method_version.
    - ``release_gate_v3`` -> lineage identity includes evidence and scoring identities.
    Unknown versions are rejected. A non-matching hash is never masked beyond the single
    known transitional case, so real corruption still fails.
    """
    method_version = getattr(decision, "method_version", None)
    if method_version is not None and method_version not in _KNOWN_GATE_METHOD_VERSIONS:
        raise AgentHubError(
            "RELEASE_GATE_DECISION_INTEGRITY_ERROR",
            "The release gate decision method version is unknown.",
            409,
        )
    supersedes_id = getattr(decision, "supersedes_decision_id", None)
    if method_version == RELEASE_GATE_METHOD_VERSION:
        expected_current = regate_decision_identity(
            comparison_hash=decision.comparison_hash,
            policy_hash=decision.policy_hash,
            status=decision.status,
            rule_results=decision.rule_results,
            reasons=decision.reasons,
            method_version=method_version,
            supersedes_decision_id=supersedes_id,
            evidence_assessment_id=getattr(decision, "evidence_assessment_id", None),
            evidence_assessment_hash=getattr(decision, "evidence_assessment_hash", None),
            scoring_run_id=getattr(decision, "scoring_run_id", None),
        )
        if expected_current == decision.decision_hash:
            return
        raise AgentHubError(
            "RELEASE_GATE_DECISION_INTEGRITY_ERROR",
            "The release gate decision integrity check failed.",
            409,
        )
    if supersedes_id is not None:
        expected_regate = regate_decision_identity(
            comparison_hash=decision.comparison_hash,
            policy_hash=decision.policy_hash,
            status=decision.status,
            rule_results=decision.rule_results,
            reasons=decision.reasons,
            method_version=method_version,
            supersedes_decision_id=supersedes_id,
            evidence_assessment_hash=getattr(decision, "evidence_assessment_hash", None),
            scoring_run_id=getattr(decision, "scoring_run_id", None),
        )
        if expected_regate != decision.decision_hash:
            raise AgentHubError(
                "RELEASE_GATE_DECISION_INTEGRITY_ERROR",
                "The release gate decision integrity check failed.",
                409,
            )
        return
    current = _decision_hash_payload(
        comparison_hash=decision.comparison_hash,
        policy_hash=decision.policy_hash,
        status=decision.status,
        rule_results=decision.rule_results,
        reasons=decision.reasons,
        method_version=method_version,
    )
    if current == decision.decision_hash:
        return
    if method_version == _TRANSITIONAL_GATE_METHOD_VERSION:
        # Pre-FIX-20 rows stored the version but were hashed with the legacy formula.
        transitional = _decision_hash_payload(
            comparison_hash=decision.comparison_hash,
            policy_hash=decision.policy_hash,
            status=decision.status,
            rule_results=decision.rule_results,
            reasons=decision.reasons,
            method_version=None,
        )
        if transitional == decision.decision_hash:
            return
    raise AgentHubError(
        "RELEASE_GATE_DECISION_INTEGRITY_ERROR",
        "The release gate decision integrity check failed.",
        409,
    )


class EvaluationReleaseGateService:
    def __init__(self, registry: EvaluatorRegistry | None = None) -> None:
        self.registry = registry or EvaluatorRegistry()

    async def create_policy(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        name: str,
        description: str | None,
        policy_json: Mapping[str, Any],
    ) -> EvaluationReleaseGatePolicy:
        self._require_mutation(context)
        workspace_id = self._workspace_id(context)
        normalized = self._validate_policy(policy_json)
        policy_hash = canonical_json_hash(normalized)
        existing = await session.scalar(
            select(EvaluationReleaseGatePolicy).where(
                EvaluationReleaseGatePolicy.workspace_id == workspace_id,
                EvaluationReleaseGatePolicy.name == name,
            )
        )
        if existing is not None:
            self._verify_policy(existing)
            if existing.policy_hash != policy_hash:
                raise AgentHubError(
                    "RELEASE_GATE_POLICY_CONFLICT",
                    "A policy with this name already exists.",
                    409,
                ) from None
            return existing
        policy = EvaluationReleaseGatePolicy(
            workspace_id=workspace_id,
            name=name,
            description=description,
            policy_json=normalized,
            policy_hash=policy_hash,
            created_by=self._user_id(context),
        )
        session.add(policy)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            existing = await session.scalar(
                select(EvaluationReleaseGatePolicy).where(
                    EvaluationReleaseGatePolicy.workspace_id == workspace_id,
                    EvaluationReleaseGatePolicy.name == name,
                )
            )
            if existing is None:
                raise
            self._verify_policy(existing)
            if existing.policy_hash != policy_hash:
                raise AgentHubError(
                    "RELEASE_GATE_POLICY_CONFLICT",
                    "A policy with this name already exists.",
                    409,
                ) from None
            return existing
        return policy

    async def list_policies(
        self, session: AsyncSession, *, context: WorkspaceExecutionContext
    ) -> list[EvaluationReleaseGatePolicy]:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        policies = list(
            await session.scalars(
                select(EvaluationReleaseGatePolicy)
                .where(EvaluationReleaseGatePolicy.workspace_id == workspace_id)
                .order_by(EvaluationReleaseGatePolicy.created_at, EvaluationReleaseGatePolicy.id)
            )
        )
        for policy in policies:
            self._verify_policy(policy)
        return policies

    async def get_policy(
        self, session: AsyncSession, *, context: WorkspaceExecutionContext, policy_id: UUID
    ) -> EvaluationReleaseGatePolicy:
        self._require_read(context)
        policy = await self._load_policy(session, self._workspace_id(context), policy_id)
        self._verify_policy(policy)
        return policy

    async def create_decision(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        comparison_id: UUID,
        policy_id: UUID,
        metrics_override: Mapping[str, Any] | None = None,
        statistics_override: Mapping[str, Any] | None = None,
        supersedes_decision_id: UUID | None = None,
        evidence_assessment_id: UUID | None = None,
        evidence_assessment_hash: str | None = None,
        scoring_run_id: UUID | None = None,
        method_version: str = RELEASE_GATE_METHOD_VERSION,
        defer_commit: bool = False,
    ) -> EvaluationReleaseGateDecision:
        validate_current_gate_method_version(method_version)
        self._require_mutation(context)
        workspace_id = self._workspace_id(context)
        run = await EvaluationMetricsService._load_native_run(session, workspace_id, run_id)
        comparison = await self._load_comparison(
            session,
            workspace_id,
            run_id,
            comparison_id,
            lock_for_write=True,
        )
        policy = await self._load_policy(session, workspace_id, policy_id)
        self._verify_policy(policy)
        if run.purpose != "RELEASE_GATE" or run.split != "HOLDOUT":
            raise AgentHubError(
                "RELEASE_GATE_REQUIRES_HOLDOUT",
                "Release gates require a HOLDOUT RELEASE_GATE run.",
                422,
            )
        if supersedes_decision_id is None:
            initial = await session.scalar(
                select(EvaluationReleaseGateDecision)
                .where(
                    EvaluationReleaseGateDecision.workspace_id == workspace_id,
                    EvaluationReleaseGateDecision.comparison_id == comparison_id,
                    EvaluationReleaseGateDecision.policy_id == policy_id,
                    EvaluationReleaseGateDecision.method_version == method_version,
                    EvaluationReleaseGateDecision.supersedes_decision_id.is_(None),
                )
                .order_by(
                    EvaluationReleaseGateDecision.created_at,
                    EvaluationReleaseGateDecision.id,
                )
                .limit(1)
            )
            if initial is not None:
                self._verify_decision(initial, comparison, policy)
                if not defer_commit:
                    await session.commit()
                return initial
            current_head = await session.scalar(
                self._head_decision_statement(
                    workspace_id,
                    comparison_id,
                    policy_id,
                    current_method_only=True,
                )
            )
            if current_head is not None:
                self._verify_decision(current_head, comparison, policy)
                if not defer_commit:
                    await session.commit()
                return current_head
        else:
            predecessor = await session.scalar(
                select(EvaluationReleaseGateDecision).where(
                    EvaluationReleaseGateDecision.workspace_id == workspace_id,
                    EvaluationReleaseGateDecision.comparison_id == comparison_id,
                    EvaluationReleaseGateDecision.id == supersedes_decision_id,
                )
            )
            if predecessor is None:
                raise AgentHubError(
                    "EVALUATION_PRIOR_DECISION_NOT_FOUND",
                    "The prior decision was not found.",
                    404,
                )

        await verify_decision_plan(session, run, comparison)
        from packages.evaluation.scoring.service import recheck_strict_run

        await recheck_strict_run(session, run, scoring_run_id=scoring_run_id)
        statistics: Mapping[str, Any] | None = None
        rule_names = {rule["rule"] for rule in policy.policy_json["rules"]}
        # Point thresholds also carry advisory matched evidence. Never substitute
        # original execution scores for missing historical rescore evidence.
        if statistics_override is not None:
            statistics = statistics_override
        elif scoring_run_id is not None:
            from packages.evaluation.history.models import EvaluationScoringRun

            loaded_scoring = await session.scalar(
                select(EvaluationScoringRun).where(
                    EvaluationScoringRun.workspace_id == workspace_id,
                    EvaluationScoringRun.id == scoring_run_id,
                    EvaluationScoringRun.source_experiment_run_id == run_id,
                )
            )
            if loaded_scoring is not None and loaded_scoring.state == "COMPLETED":
                statistics = await self._scoring_snapshot_statistics(
                    session,
                    workspace_id=workspace_id,
                    run=run,
                    comparison=comparison,
                    scoring_run=loaded_scoring,
                )
        else:
            try:
                from packages.evaluation.statistics_service import (
                    EvaluationStatisticsService,
                )

                statistics_service = EvaluationStatisticsService(self.registry)
                statistics = await statistics_service.compute(
                    session,
                    context=context,
                    run_id=run_id,
                    pair=(comparison.baseline_variant_id, comparison.candidate_variant_id)
                    if rule_names & {"MIN_CI_LOWER_BOUND", "NON_INFERIORITY"}
                    else None,
                )
            except AgentHubError as exc:
                if exc.code == "EVALUATION_EXPERIMENT_INTEGRITY_ERROR":
                    raise
                # A broken execution plan also invalidates cached point comparisons.
                statistics = (
                    {"trial_integrity_error": exc.code}
                    if exc.code
                    in {
                        "EVALUATION_CASE_SET_INTEGRITY_ERROR",
                        "EVALUATION_METRICS_RUN_NOT_TERMINAL",
                        "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                    }
                    else None
                )
        if scoring_run_id is not None and statistics is not None:
            from packages.evaluation.statistics_service import _family_reports

            experiment = await session.scalar(
                select(EvaluationExperiment).where(
                    EvaluationExperiment.workspace_id == workspace_id,
                    EvaluationExperiment.id == run.experiment_id,
                )
            )
            if experiment is not None:
                from packages.evaluation.scoring.identity import verify_run_manifest

                verify_run_manifest(run, experiment)
                variants = await session.scalars(
                    select(EvaluationExperimentVariant).where(
                        EvaluationExperimentVariant.workspace_id == workspace_id,
                        EvaluationExperimentVariant.experiment_id == experiment.id,
                        EvaluationExperimentVariant.id.in_(
                            [comparison.baseline_variant_id, comparison.candidate_variant_id]
                        ),
                    )
                )
                reports = await _family_reports(
                    session,
                    workspace_id,
                    experiment.evaluator_manifest,
                    {v.id: v for v in variants},
                )
                statistics = {**statistics, "judge_families": reports}
        assessment_payload: dict[str, Any] | None = None
        from packages.evaluation.evidence.models import EvaluationEvidenceAssessment

        if (
            supersedes_decision_id is not None
            and evidence_assessment_id is None
            and evidence_assessment_hash is None
            and predecessor.scoring_run_id == scoring_run_id
        ):
            evidence_assessment_id = predecessor.evidence_assessment_id
            evidence_assessment_hash = predecessor.evidence_assessment_hash
        if evidence_assessment_id is not None:
            selected_assessment = await session.scalar(
                select(EvaluationEvidenceAssessment).where(
                    EvaluationEvidenceAssessment.workspace_id == workspace_id,
                    EvaluationEvidenceAssessment.experiment_run_id == run_id,
                    EvaluationEvidenceAssessment.id == evidence_assessment_id,
                    EvaluationEvidenceAssessment.case_result_id.is_(None),
                )
            )
            if selected_assessment is None:
                raise AgentHubError(
                    "EVALUATION_ASSESSMENT_NOT_FOUND",
                    "The selected evidence assessment was not found for this run.",
                    409,
                )
            if (
                evidence_assessment_hash is not None
                and selected_assessment.assessment_hash != evidence_assessment_hash
            ):
                raise AgentHubError(
                    "EVALUATION_ASSESSMENT_HASH_MISMATCH",
                    "The selected evidence assessment hash does not match.",
                    409,
                )
            evidence_assessment_hash = selected_assessment.assessment_hash
            assessment_payload = self._assessment_payload(selected_assessment)
        elif supersedes_decision_id is None:
            latest_assessment = await session.scalar(
                select(EvaluationEvidenceAssessment)
                .where(
                    EvaluationEvidenceAssessment.workspace_id == workspace_id,
                    EvaluationEvidenceAssessment.experiment_run_id == run_id,
                    EvaluationEvidenceAssessment.case_result_id.is_(None),
                )
                .order_by(
                    EvaluationEvidenceAssessment.revision.desc(),
                    EvaluationEvidenceAssessment.id.desc(),
                )
                .limit(1)
            )
            if latest_assessment is not None:
                assessment_payload = self._assessment_payload(latest_assessment)
        checked = await EvaluationMetricsService(self.registry).gate_observations(
            session,
            run,
            comparison,
            policy.policy_json["rules"],
            rescored=scoring_run_id is not None,
        )
        if checked:
            source = comparison.metrics if metrics_override is None else metrics_override
            metrics_override = {**source, **checked}
        status, rule_results, reasons = self._evaluate(
            comparison,
            policy.policy_json,
            run,
            statistics,
            assessment=assessment_payload,
            metrics_override=metrics_override,
        )
        if (
            evidence_assessment_id is None
            and supersedes_decision_id is None
            and assessment_payload is not None
        ):
            evidence_assessment_id = UUID(assessment_payload["assessment_id"])
            evidence_assessment_hash = assessment_payload["assessment_hash"]
        decision_hash = regate_decision_identity(
            comparison_hash=comparison.comparison_hash,
            policy_hash=policy.policy_hash,
            status=status,
            rule_results=rule_results,
            reasons=reasons,
            method_version=method_version,
            supersedes_decision_id=supersedes_decision_id,
            evidence_assessment_id=evidence_assessment_id,
            evidence_assessment_hash=evidence_assessment_hash,
            scoring_run_id=scoring_run_id,
        )
        existing = await session.scalar(
            select(EvaluationReleaseGateDecision).where(
                EvaluationReleaseGateDecision.workspace_id == workspace_id,
                EvaluationReleaseGateDecision.comparison_id == comparison_id,
                EvaluationReleaseGateDecision.policy_id == policy_id,
                EvaluationReleaseGateDecision.method_version == method_version,
                EvaluationReleaseGateDecision.decision_hash == decision_hash,
            )
        )
        if existing is not None:
            self._verify_decision(existing, comparison, policy)
            if not defer_commit:
                await session.commit()
            return existing
        if supersedes_decision_id is not None:
            await self._require_current_predecessor(
                session,
                workspace_id=workspace_id,
                comparison_id=comparison_id,
                predecessor=predecessor,
                target_policy_id=policy_id,
            )
        decision = EvaluationReleaseGateDecision(
            workspace_id=workspace_id,
            comparison_id=comparison_id,
            policy_id=policy_id,
            status=status,
            rule_results=rule_results,
            reasons=reasons,
            comparison_hash=comparison.comparison_hash,
            policy_hash=policy.policy_hash,
            decision_hash=decision_hash,
            method_version=method_version,
            supersedes_decision_id=supersedes_decision_id,
            evidence_assessment_id=evidence_assessment_id,
            evidence_assessment_hash=evidence_assessment_hash,
            scoring_run_id=scoring_run_id,
            created_by=self._user_id(context),
            created_at=func.clock_timestamp(),
        )
        session.add(decision)
        try:
            if defer_commit:
                await session.flush()
            else:
                await session.commit()
        except IntegrityError:
            await session.rollback()
            existing = await session.scalar(
                select(EvaluationReleaseGateDecision).where(
                    EvaluationReleaseGateDecision.workspace_id == workspace_id,
                    EvaluationReleaseGateDecision.comparison_id == comparison_id,
                    EvaluationReleaseGateDecision.policy_id == policy_id,
                    EvaluationReleaseGateDecision.method_version == method_version,
                    EvaluationReleaseGateDecision.decision_hash == decision_hash,
                )
            )
            if existing is None:
                raise
            self._verify_decision(existing, comparison, policy)
            return existing
        return decision

    async def list_decisions(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        comparison_id: UUID,
    ) -> list[EvaluationReleaseGateDecision]:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        await EvaluationMetricsService._load_native_run(session, workspace_id, run_id)
        comparison = await self._load_comparison(session, workspace_id, run_id, comparison_id)
        decisions = list(
            await session.scalars(
                select(EvaluationReleaseGateDecision)
                .where(
                    EvaluationReleaseGateDecision.workspace_id == workspace_id,
                    EvaluationReleaseGateDecision.comparison_id == comparison_id,
                )
                .order_by(EvaluationReleaseGateDecision.created_at)
            )
        )
        for decision in decisions:
            policy = await self._load_policy(session, workspace_id, decision.policy_id)
            self._verify_decision(decision, comparison, policy)
        return decisions

    async def regate(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        comparison_id: UUID,
        policy_id: UUID,
        supersedes_decision_id: UUID,
        evidence_assessment_id: UUID | None = None,
        evidence_assessment_hash: str | None = None,
        scoring_run_id: UUID | None = None,
        method_version: str = RELEASE_GATE_METHOD_VERSION,
    ) -> EvaluationReleaseGateDecision:
        """Create or reuse a V3 decision for a fixed comparison and policy."""
        validate_current_gate_method_version(method_version)
        self._require_mutation(context)
        workspace_id = self._workspace_id(context)
        run = await EvaluationMetricsService._load_native_run(session, workspace_id, run_id)
        comparison = await self._load_comparison(
            session,
            workspace_id,
            run_id,
            comparison_id,
            lock_for_write=True,
        )
        prior = await session.scalar(
            select(EvaluationReleaseGateDecision).where(
                EvaluationReleaseGateDecision.workspace_id == workspace_id,
                EvaluationReleaseGateDecision.id == supersedes_decision_id,
                EvaluationReleaseGateDecision.comparison_id == comparison_id,
            )
        )
        if prior is None:
            raise AgentHubError(
                "EVALUATION_PRIOR_DECISION_NOT_FOUND", "The prior decision was not found.", 404
            )
        assessment_was_explicit = (
            evidence_assessment_id is not None or evidence_assessment_hash is not None
        )
        if evidence_assessment_id is None and evidence_assessment_hash is None:
            if scoring_run_id is None or scoring_run_id == prior.scoring_run_id:
                evidence_assessment_id = prior.evidence_assessment_id
                evidence_assessment_hash = prior.evidence_assessment_hash
        # Recompute from ACTUAL loaded scoring results + bound evidence, not a re-hash
        # of the prior conclusion.
        loaded_assessment = None
        if evidence_assessment_id is not None:
            from packages.evaluation.evidence.models import EvaluationEvidenceAssessment

            loaded_assessment = await session.scalar(
                select(EvaluationEvidenceAssessment).where(
                    EvaluationEvidenceAssessment.workspace_id == workspace_id,
                    EvaluationEvidenceAssessment.id == evidence_assessment_id,
                    EvaluationEvidenceAssessment.experiment_run_id == run_id,
                    EvaluationEvidenceAssessment.case_result_id.is_(None),
                )
            )
            if loaded_assessment is None:
                raise AgentHubError(
                    "EVALUATION_EVIDENCE_ASSESSMENT_NOT_FOUND",
                    "The evidence assessment does not belong to this experiment run.",
                    404,
                )
            if (
                assessment_was_explicit
                and (loaded_assessment.dimensions or {}).get("evidence_integrity") != "VERIFIED"
            ):
                raise AgentHubError(
                    "EVALUATION_EVIDENCE_NOT_VERIFIED",
                    "REGATE requires VERIFIED evidence.",
                    409,
                )
            if (
                evidence_assessment_hash is not None
                and evidence_assessment_hash != loaded_assessment.assessment_hash
            ):
                raise AgentHubError(
                    "EVALUATION_EVIDENCE_ASSESSMENT_HASH_MISMATCH",
                    "The supplied evidence assessment hash does not match the stored assessment.",
                    409,
                )
            evidence_assessment_hash = loaded_assessment.assessment_hash
        if scoring_run_id is None and prior.scoring_run_id is not None:
            if loaded_assessment is None and (
                evidence_assessment_hash != prior.evidence_assessment_hash
            ):
                raise AgentHubError(
                    "EVALUATION_REGATE_SCORING_REQUIRED",
                    "Changed evidence requires a compatible scoring revision.",
                    409,
                )
            scoring_run_id = prior.scoring_run_id
        loaded_scoring = None
        if scoring_run_id is not None:
            from packages.evaluation.history.models import EvaluationScoringRun

            loaded_scoring = await session.scalar(
                select(EvaluationScoringRun).where(
                    EvaluationScoringRun.workspace_id == workspace_id,
                    EvaluationScoringRun.id == scoring_run_id,
                )
            )
            if loaded_scoring is None:
                raise AgentHubError(
                    "EVALUATION_SCORING_RUN_NOT_FOUND", "The scoring run was not found.", 404
                )
            if loaded_scoring.state != "COMPLETED":
                raise AgentHubError(
                    "EVALUATION_SCORING_RUN_NOT_COMPLETED",
                    "REGATE requires a COMPLETED scoring run.",
                    409,
                )
            if loaded_scoring.source_experiment_run_id != run_id:
                raise AgentHubError(
                    "EVALUATION_SCORING_RUN_RUN_MISMATCH",
                    "REGATE scoring run does not belong to this experiment run.",
                    409,
                )
        if loaded_scoring is not None and loaded_assessment is not None:
            if loaded_scoring.evidence_snapshot_hash != loaded_assessment.facts_hash:
                raise AgentHubError(
                    "EVALUATION_REGATE_EVIDENCE_SNAPSHOT_MISMATCH",
                    "The scoring run and evidence assessment do not bind the same facts.",
                    409,
                )
        lineage_filters = [
            EvaluationReleaseGateDecision.workspace_id == workspace_id,
            EvaluationReleaseGateDecision.comparison_id == comparison_id,
            EvaluationReleaseGateDecision.policy_id == policy_id,
            EvaluationReleaseGateDecision.method_version == method_version,
            EvaluationReleaseGateDecision.supersedes_decision_id == supersedes_decision_id,
            (
                EvaluationReleaseGateDecision.scoring_run_id.is_(None)
                if scoring_run_id is None
                else EvaluationReleaseGateDecision.scoring_run_id == scoring_run_id
            ),
            (
                EvaluationReleaseGateDecision.evidence_assessment_id.is_(None)
                if evidence_assessment_id is None
                else EvaluationReleaseGateDecision.evidence_assessment_id == evidence_assessment_id
            ),
            (
                EvaluationReleaseGateDecision.evidence_assessment_hash.is_(None)
                if evidence_assessment_hash is None
                else EvaluationReleaseGateDecision.evidence_assessment_hash
                == evidence_assessment_hash
            ),
        ]
        existing = await session.scalar(
            select(EvaluationReleaseGateDecision)
            .where(*lineage_filters)
            .order_by(
                EvaluationReleaseGateDecision.created_at,
                EvaluationReleaseGateDecision.id,
            )
            .limit(1)
        )
        if existing is not None:
            policy = await self._load_policy(session, workspace_id, policy_id)
            self._verify_decision(existing, comparison, policy)
            await session.commit()
            return existing

        # Build the complete REGATE decision from the NEW scoring snapshot in one
        # transaction. Never create-then-mutate.
        metrics_override: dict[str, Any] | None = None
        scoring_statistics: dict[str, Any] | None = None
        if loaded_scoring is not None:
            # Only execution-only frozen metrics may be reused from the old comparison.
            # Any scoring-version-dependent metric that this ScoringRun did not recompute
            # is intentionally omitted so the rule becomes INCONCLUSIVE instead of mixing
            # old and new scores.
            execution_frozen = {
                "execution_success_rate",
                "execution_coverage",
                "failed_case_count",
                "case_count",
                "latency_ms",
                "latency_p95_ms",
                "total_cost_amount",
                "cost_per_case",
            }
            metrics_override = {
                name: value
                for name, value in (comparison.metrics or {}).items()
                if name in execution_frozen
            }
            scoring_statistics = await self._scoring_snapshot_statistics(
                session,
                workspace_id=workspace_id,
                run=run,
                comparison=comparison,
                scoring_run=loaded_scoring,
            )
            metrics_override.update(scoring_statistics["metrics"])
        decision = await self.create_decision(
            session,
            context=context,
            run_id=run_id,
            comparison_id=comparison_id,
            policy_id=policy_id,
            metrics_override=metrics_override,
            statistics_override=scoring_statistics,
            supersedes_decision_id=supersedes_decision_id,
            evidence_assessment_id=evidence_assessment_id,
            evidence_assessment_hash=evidence_assessment_hash,
            scoring_run_id=scoring_run_id,
            method_version=method_version,
            defer_commit=True,
        )
        await session.commit()
        return decision

    async def _scoring_snapshot_statistics(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        run: EvaluationExperimentRun,
        comparison: EvaluationExperimentComparison,
        scoring_run: Any,
    ) -> dict[str, Any]:
        from packages.evaluation.statistics_service import scoring_snapshot_statistics

        dataset_items = list(
            await session.scalars(
                select(EvaluationDatasetItem)
                .where(
                    EvaluationDatasetItem.workspace_id == workspace_id,
                    EvaluationDatasetItem.dataset_version_id == run.dataset_version_id,
                    EvaluationDatasetItem.split == run.split,
                )
                .order_by(EvaluationDatasetItem.ordinal, EvaluationDatasetItem.id)
            )
        )
        # A scoring revision covers the entire frozen run. Restricting the plan
        # to this pair would reject other candidates as extra trials and shrink Holm.
        variant_ids = list(
            await session.scalars(
                select(EvaluationExperimentVariant.id)
                .where(
                    EvaluationExperimentVariant.workspace_id == workspace_id,
                    EvaluationExperimentVariant.experiment_id == run.experiment_id,
                )
                .order_by(EvaluationExperimentVariant.id)
            )
        )
        case_rows = list(
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.workspace_id == workspace_id,
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                    EvaluationExperimentCaseResult.experiment_variant_id.in_(variant_ids),
                )
            )
        )
        case_results_by_identity = {
            (
                case.dataset_item_id,
                case.experiment_variant_id,
                case.repetition_index,
            ): case
            for case in case_rows
        }
        planned_trials = []
        for item in dataset_items:
            for variant_id in variant_ids:
                for repetition_index in range(run.repetitions):
                    case = case_results_by_identity.get((item.id, variant_id, repetition_index))
                    planned_trials.append(
                        {
                            "case_result_id": str(case.id) if case is not None else None,
                            "execution_status": case.status if case is not None else None,
                            "dataset_item_id": str(item.id),
                            "case_key": item.case_key,
                            "variant_id": str(variant_id),
                            "repetition_index": repetition_index,
                        }
                    )
        statistics = scoring_snapshot_statistics(
            scoring_run.metrics_snapshot or {},
            planned_trials,
            baseline_variant_id=comparison.baseline_variant_id,
            candidate_variant_id=comparison.candidate_variant_id,
            repetitions=run.repetitions,
        )
        # A legacy revision may lack trial scores. Keep execution-only rules usable
        # there, but never accept a broken source plan or a corrupt trial inventory.
        if (
            not planned_trials
            or len(case_rows) != len(planned_trials)
            or any(item["case_result_id"] is None for item in planned_trials)
        ):
            statistics["trial_integrity_error"] = "EVALUATION_CASE_SET_INTEGRITY_ERROR"
        elif isinstance(scoring_run.metrics_snapshot, Mapping) and (
            "trial_snapshot" in scoring_run.metrics_snapshot
        ):
            issue = statistics["paired"].get("invalid_reason")
            if issue:
                statistics["trial_integrity_error"] = issue
            elif not await scoring_manifest_matches(session, scoring_run, len(planned_trials)):
                statistics["trial_integrity_error"] = "scoring_manifest_mismatch"
        return statistics

    async def get_decision(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        comparison_id: UUID,
        policy_id: UUID,
        lock_for_activation: bool = False,
    ) -> EvaluationReleaseGateDecision:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        run = await EvaluationMetricsService._load_native_run(session, workspace_id, run_id)
        comparison = await self._load_comparison(
            session,
            workspace_id,
            run_id,
            comparison_id,
            lock_for_read=lock_for_activation,
        )
        policy = await self._load_policy(session, workspace_id, policy_id)
        decision = await session.scalar(
            self._head_decision_statement(
                workspace_id,
                comparison_id,
                policy_id,
            )
        )
        if decision is None:
            raise AgentHubError(
                "RELEASE_GATE_DECISION_NOT_FOUND", "The gate decision was not found.", 404
            )
        self._verify_decision(decision, comparison, policy)
        if lock_for_activation and decision.status == "PASS":
            # Verify coverage for metrics the decision actually used. The original
            # scores and any compensation from a rescore remain bound to that decision.
            compensated = {
                result["metric"]
                for result in decision.rule_results
                if (result.get("compensation") or {}).get("status") == "PASS"
            }
            rules = [
                rule if rule["metric"] in compensated else {"metric": rule["metric"]}
                for rule in policy.policy_json["rules"]
                if rule.get("required", True) or rule.get("safety")
            ]
            checked = await EvaluationMetricsService(self.registry).gate_observations(
                session, run, comparison, rules, rescored=decision.scoring_run_id is not None
            )
            if any(metric["status"] != "COMPLETE" for metric in checked.values()):
                raise AgentHubError(
                    "AGENT_RELEASE_GATE_NOT_PASSED",
                    "The historical comparison cannot prove the release rule. Regate it.",
                    409,
                )
        return decision

    def _validate_policy(self, policy: Mapping[str, Any]) -> dict[str, Any]:
        _OPTIONAL = {
            "require_verified",
            "required_dimensions",
            "min_verified_coverage",
            "forbid_same_family_judge",
        }
        if (
            not isinstance(policy, Mapping)
            or "rules" not in policy
            or not set(policy).issubset({"rules"} | _OPTIONAL)
        ):
            raise AgentHubError(
                "INVALID_RELEASE_GATE_POLICY", "The release gate policy is invalid.", 422
            )
        if not isinstance(policy.get("forbid_same_family_judge", False), bool):
            self._invalid_policy()
        if "require_verified" in policy and not isinstance(policy["require_verified"], bool):
            self._invalid_policy()
        if "required_dimensions" in policy and not isinstance(
            policy["required_dimensions"], Mapping
        ):
            self._invalid_policy()
        if "min_verified_coverage" in policy:
            coverage_value = policy["min_verified_coverage"]
            if (
                isinstance(coverage_value, bool)
                or not isinstance(coverage_value, (int, float))
                or not math.isfinite(float(coverage_value))
                or not 0 <= float(coverage_value) <= 1
            ):
                self._invalid_policy()
        rules = policy["rules"]
        if not isinstance(rules, list) or not rules:
            raise AgentHubError(
                "INVALID_RELEASE_GATE_POLICY", "The release gate policy is invalid.", 422
            )
        normalized = []
        seen: set[str] = set()
        for raw in rules:
            if not isinstance(raw, Mapping):
                self._invalid_policy()
            metric = raw.get("metric")
            rule = raw.get("rule")
            if not isinstance(metric, str) or metric in seen or not isinstance(rule, str):
                self._invalid_policy()
            if rule not in _RULES:
                self._invalid_policy()
            allowed = _BASE_RULE_KEYS | ({"tolerance"} if rule in _TOLERANCE_RULES else set())
            if rule in {"MIN_VALUE", "MAX_VALUE"}:
                allowed |= {"threshold"}
            if rule == "TRADEOFF":
                allowed |= {"compensation_metric", "min_compensation_gain"}
            if rule == "REQUIRED_EVIDENCE_LEVEL":
                allowed = _BASE_RULE_KEYS | {"level", "require_verified"}
                if metric != _EVIDENCE_LEVEL_METRIC:
                    self._invalid_policy()
                level = raw.get("level")
                if not isinstance(level, str) or level not in _EVIDENCE_LEVEL_RANK:
                    self._invalid_policy()
            if rule == "MIN_PASS_HAT_K":
                allowed = _BASE_RULE_KEYS | {"threshold"}
                if metric not in {_PASS_HAT_K_METRIC, _SAFE_PASS_HAT_K_METRIC}:
                    self._invalid_policy()
            if rule in {"MIN_CI_LOWER_BOUND", "NON_INFERIORITY"}:
                allowed = _BASE_RULE_KEYS | {"threshold"}
                if metric != _PAIRED_METRIC:
                    self._invalid_policy()
            if not set(raw).issubset(allowed):
                self._invalid_policy()
            if rule not in {
                "REQUIRED_EVIDENCE_LEVEL",
                "MIN_PASS_HAT_K",
                "MIN_CI_LOWER_BOUND",
                "NON_INFERIORITY",
            }:
                try:
                    self.registry.definition_for(metric)
                except ValueError:
                    self._invalid_policy()
            seen.add(metric)
            item = {
                "metric": metric,
                "rule": rule,
                "required": raw.get("required", True),
                "safety": raw.get("safety", False),
            }
            if rule == "REQUIRED_EVIDENCE_LEVEL":
                item["level"] = raw["level"]
                require_verified = raw.get("require_verified", False)
                if not isinstance(require_verified, bool):
                    self._invalid_policy()
                item["require_verified"] = require_verified
            if not isinstance(item["required"], bool) or not isinstance(item["safety"], bool):
                self._invalid_policy()
            for key in ("tolerance", "threshold", "min_compensation_gain"):
                if key in raw:
                    value = raw[key]
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(float(value))
                    ):
                        self._invalid_policy()
                    if key == "tolerance" and value < 0:
                        self._invalid_policy()
                    item[key] = value
            if rule in _TOLERANCE_RULES and "tolerance" not in item:
                self._invalid_policy()
            if rule in {"MIN_VALUE", "MAX_VALUE", "MIN_PASS_HAT_K"} and "threshold" not in item:
                self._invalid_policy()
            if rule in {"MIN_CI_LOWER_BOUND", "NON_INFERIORITY"} and "threshold" not in item:
                self._invalid_policy()
            if rule == "MIN_PASS_HAT_K" and not 0 <= float(item["threshold"]) <= 1:
                self._invalid_policy()
            if rule == "NON_INFERIORITY" and not 0 <= float(item["threshold"]) <= 1:
                # The paired metric is a success-rate delta in [0, 1]; a margin
                # outside that range would make the gate meaningless.
                self._invalid_policy()
            if rule == "TRADEOFF":
                if item["safety"]:
                    self._invalid_policy()
                compensation_metric = raw.get("compensation_metric")
                if (
                    not isinstance(compensation_metric, str)
                    or compensation_metric == metric
                    or "min_compensation_gain" not in item
                ):
                    self._invalid_policy()
                try:
                    self.registry.definition_for(compensation_metric)
                except ValueError:
                    self._invalid_policy()
                item["compensation_metric"] = compensation_metric
                if (
                    isinstance(item["min_compensation_gain"], bool)
                    or not isinstance(item["min_compensation_gain"], (int, float))
                    or not math.isfinite(float(item["min_compensation_gain"]))
                    or item["min_compensation_gain"] < 0
                ):
                    self._invalid_policy()
            normalized.append(item)
        normalized_policy: dict[str, Any] = {"rules": normalized}
        if "require_verified" in policy:
            normalized_policy["require_verified"] = policy["require_verified"]
        if "required_dimensions" in policy:
            normalized_policy["required_dimensions"] = dict(policy["required_dimensions"])
        if "min_verified_coverage" in policy:
            normalized_policy["min_verified_coverage"] = float(policy["min_verified_coverage"])
        if "forbid_same_family_judge" in policy:
            normalized_policy["forbid_same_family_judge"] = policy["forbid_same_family_judge"]
        return normalized_policy

    @staticmethod
    def _assessment_payload(assessment) -> dict[str, Any]:
        projection = {
            "dimensions": assessment.dimensions,
            "verified_level": assessment.verified_level,
            "coverage": assessment.coverage,
        }
        expected = canonical_json_hash(
            {
                **projection,
                "facts_hash": assessment.facts_hash,
                "verifier_version": assessment.verifier_version,
            }
        )
        if assessment.case_result_id is not None or assessment.assessment_hash != expected:
            raise AgentHubError(
                "EVALUATION_ASSESSMENT_HASH_MISMATCH",
                "The run-wide evidence assessment is inconsistent.",
                409,
            )
        return {
            **projection,
            "assessment_id": str(assessment.id),
            "assessment_hash": expected,
        }

    @staticmethod
    def _evaluate_evidence_verification(
        policy: Mapping[str, Any], assessment: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        """V2-2g gate evidence check; returns a rule_result or None when not required."""
        if not policy.get("require_verified"):
            return None
        metric = "evidence_verification"
        if not isinstance(assessment, Mapping):
            return {
                "metric": metric,
                "rule": "REQUIRE_VERIFIED",
                "status": "INCONCLUSIVE",
                "reason": "evidence_assessment_missing",
            }
        dimensions = assessment.get("dimensions") or {}
        if (
            not isinstance(dimensions, Mapping)
            or dimensions.get("evidence_integrity") != "VERIFIED"
        ):
            return {
                "metric": metric,
                "rule": "REQUIRE_VERIFIED",
                "status": "FAIL",
                "reason": "evidence_not_verified",
            }
        for dimension, allowed in (policy.get("required_dimensions") or {}).items():
            allowed_values = allowed if isinstance(allowed, (list, tuple, set)) else [allowed]
            if dimensions.get(dimension) not in allowed_values:
                return {
                    "metric": metric,
                    "rule": "REQUIRE_VERIFIED",
                    "status": "FAIL",
                    "reason": f"dimension_not_allowed:{dimension}",
                }
        coverage = assessment.get("coverage")
        if not isinstance(coverage, Mapping):
            coverage = {}
        planned = coverage.get("planned_trials", coverage.get("planned"))
        verified = coverage.get("verified_trials", coverage.get("verified"))
        if (
            type(planned) is not int
            or type(verified) is not int
            or not 0 < verified <= planned
            or verified / planned < float(policy.get("min_verified_coverage", 1.0))
        ):
            return {
                "metric": metric,
                "rule": "REQUIRE_VERIFIED",
                "status": "INCONCLUSIVE",
                "reason": "evidence_coverage_insufficient",
            }
        return {"metric": metric, "rule": "REQUIRE_VERIFIED", "status": "PASS", "reason": None}

    def _evaluate(
        self,
        comparison: EvaluationExperimentComparison,
        policy: Mapping[str, Any],
        run: EvaluationExperimentRun | None = None,
        statistics: Mapping[str, Any] | None = None,
        assessment: Mapping[str, Any] | None = None,
        metrics_override: Mapping[str, Any] | None = None,
    ) -> tuple[str, list[dict[str, Any]], list[str]]:
        metrics = metrics_override if metrics_override is not None else comparison.metrics
        paired = (statistics or {}).get("paired")
        # A rescore's compact success projections omit sample counts. Only the
        # matching server snapshot can supply those counts for a zero reference.
        projections = (statistics or {}).get("metrics")
        if (
            isinstance(paired, Mapping)
            and isinstance(projections, Mapping)
            and paired.get("method_version") == "matched_repetitions_v1"
            and not paired.get("invalid_reason")
            and paired.get("missing_repetitions") == 0
            and type(paired.get("pair_count")) is int
            and paired["pair_count"] > 0
        ):
            for name in ("task_success", "profile_task_success_rate"):
                point = metrics.get(name)
                if (
                    isinstance(point, Mapping)
                    and point == projections.get(name)
                    and "applicable_pairs" not in point
                ):
                    metrics = {**metrics, name: {**point, "applicable_pairs": paired["pair_count"]}}
        if (
            isinstance(paired, Mapping)
            and (paired.get("invalid_reason") or paired.get("missing_repetitions"))
            and "task_success" in metrics
        ):
            metrics = {
                **metrics,
                "task_success": {
                    **metrics["task_success"],
                    "status": "INCOMPLETE",
                    "reason": paired.get("invalid_reason")
                    or metrics["task_success"].get("reason")
                    or "incomplete_paired_repetitions",
                    "threshold_eligible": False,
                },
            }
        # A version mismatch can invalidate the whole comparison. Keep its per-rule
        # explanation and still surface independently established safety failures.
        unavailable = comparison.status == "NOT_COMPARABLE"
        rule_results: list[dict[str, Any]] = []
        reasons: list[str] = ["comparison_not_comparable"] if unavailable else []
        hard_fail = False
        inconclusive = unavailable
        for rule in policy["rules"]:
            # A rule blocks a release if it is required OR flagged safety. This
            # is applied uniformly, so no rule family can escape safety failures.
            blocking = rule.get("required", True) or rule.get("safety", False)
            metric = metrics.get(rule["metric"])
            if unavailable and not rule.get("safety", False):
                reason = metric.get("reason") if isinstance(metric, Mapping) else None
                rule_results.append(
                    {
                        "metric": rule["metric"],
                        "rule": rule["rule"],
                        "status": "INCONCLUSIVE",
                        "reason": (
                            reason if reason in _METRIC_MISMATCHES else "comparison_not_comparable"
                        ),
                    }
                )
                if blocking:
                    reasons.append(f"{rule['metric']}:INCONCLUSIVE")
                continue
            if rule["rule"] == "REQUIRED_EVIDENCE_LEVEL":
                actual_level = getattr(run, "evidence_level", None) if run is not None else None
                # Only the bound run-wide assessment can speak for its revision.
                # Older in-memory callers may provide the server projection directly.
                verified_level = getattr(run, "verified_evidence_level", None)
                if policy.get("require_verified"):
                    rule = {**rule, "require_verified": True}
                if assessment is not None:
                    verification = self._evaluate_evidence_verification(
                        {**policy, "require_verified": True}, assessment
                    )
                    verified_level = (
                        assessment.get("verified_level")
                        if verification and verification["status"] == "PASS"
                        else None
                    )
                result = self._evaluate_evidence_level(rule, actual_level, verified_level)
                rule_results.append(result)
                if result["status"] == "FAIL" and blocking:
                    hard_fail = True
                    reasons.append(f"{rule['metric']}:{result['status']}")
                elif result["status"] == "INCONCLUSIVE" and blocking:
                    inconclusive = True
                    reasons.append(f"{rule['metric']}:{result['status']}")
                continue
            if rule["rule"] == "MIN_PASS_HAT_K":
                result = self._evaluate_pass_hat_k(rule, comparison, statistics)
                rule_results.append(result)
                if result["status"] == "FAIL" and blocking:
                    hard_fail = True
                    reasons.append(f"{rule['metric']}:{result['status']}")
                elif result["status"] == "INCONCLUSIVE" and blocking:
                    inconclusive = True
                    reasons.append(f"{rule['metric']}:{result['status']}")
                continue
            if rule["rule"] in {"MIN_CI_LOWER_BOUND", "NON_INFERIORITY"}:
                result = self._evaluate_paired_interval(rule, statistics)
                if statistics and isinstance(statistics.get("paired"), Mapping):
                    paired = statistics["paired"]
                    if paired.get("method_version"):
                        result["method_version"] = paired["method_version"]
                rule_results.append(result)
                if result["status"] == "FAIL" and blocking:
                    hard_fail = True
                    reasons.append(f"{rule['metric']}:{result['status']}")
                elif result["status"] == "INCONCLUSIVE" and blocking:
                    inconclusive = True
                    reasons.append(f"{rule['metric']}:{result['status']}")
                continue
            if rule["rule"] == "TRADEOFF":
                result = self._evaluate_tradeoff(
                    rule, metric, metrics.get(rule["compensation_metric"])
                )
            else:
                result = self._evaluate_rule(rule, metric)
            rule_results.append(result)
            if result["status"] == "FAIL":
                if rule.get("safety", False):
                    hard_fail = True
                elif rule.get("required", True):
                    hard_fail = True
                reasons.append(f"{rule['metric']}:{result['status']}")
            elif result["status"] == "INCONCLUSIVE" and blocking:
                inconclusive = True
                reasons.append(f"{rule['metric']}:{result['status']}")
        from packages.evaluation.statistics_service import comparison_tests

        tests = {}
        reports = None
        if statistics and ("matched_tests" in statistics or "judge_families" in statistics):
            baseline = comparison.baseline_variant_id
            candidate = comparison.candidate_variant_id
            tests = comparison_tests(statistics, baseline, candidate)
            reports = statistics.get("judge_families")
            if reports:
                reports = {
                    str(key): reports[str(key)]
                    for key in (baseline, candidate)
                    if str(key) in reports
                } or None
        for result, rule in zip(rule_results, policy["rules"], strict=True):
            name = rule["metric"]
            if name == _PAIRED_METRIC or (
                name == "profile_task_success_rate" and "metrics" in (statistics or {})
            ):
                name = "task_success"
            if name in tests:
                result["matched_test"] = tests[name]
            compensation = rule.get("compensation_metric")
            if compensation in tests:
                result["compensation_matched_test"] = tests[compensation]

        prohibited = policy.get("forbid_same_family_judge", False)
        if reports or prohibited:
            warning = any(r["same_family_warning"] for r in (reports or {}).values())
            unknown = reports is None or (
                bool(reports)
                and (
                    len(reports) != 2
                    or any(
                        r["agent_family"] == "unknown" or "unknown" in r["judge_families"]
                        for r in reports.values()
                    )
                )
            )
            status = "PASS"
            if prohibited and warning:
                status = "FAIL"
                hard_fail = True
                reasons.append("same_family_judge:FAIL")
            elif prohibited and unknown:
                status = "INCONCLUSIVE"
                inconclusive = True
                reasons.append("same_family_judge:INCONCLUSIVE")
            rule_results.append(
                {
                    "metric": "same_family_judge",
                    "rule": "JUDGE_FAMILY",
                    "status": status,
                    "same_family_warning": warning,
                    "judge_families": reports,
                }
            )
        verification = self._evaluate_evidence_verification(policy, assessment)
        if verification is not None:
            rule_results.append(verification)
            if verification["status"] == "FAIL":
                hard_fail = True
                reasons.append(f"{verification['metric']}:{verification['status']}")
            elif verification["status"] == "INCONCLUSIVE":
                inconclusive = True
                reasons.append(f"{verification['metric']}:{verification['status']}")
        integrity_error = (statistics or {}).get("trial_integrity_error")
        if integrity_error:
            inconclusive = True
            reasons.append(f"trial_integrity:{integrity_error}")
        if comparison.status == "INCOMPLETE" and any(
            item.get("required", True) or item.get("safety", False) for item in policy["rules"]
        ):
            inconclusive = True
            reasons.append("comparison_incomplete")
        return (
            ("FAIL" if hard_fail else "INCONCLUSIVE" if inconclusive else "PASS"),
            rule_results,
            reasons,
        )

    def _evaluate_paired_interval(
        self,
        rule: Mapping[str, Any],
        statistics: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(statistics, Mapping):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "statistics_unavailable",
            }
        paired = statistics.get("paired")
        if isinstance(paired, Mapping) and paired.get("invalid_reason"):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": paired["invalid_reason"],
                "trial_integrity": paired.get("trial_integrity"),
            }
        if isinstance(paired, Mapping) and paired.get("missing_repetitions"):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "incomplete_paired_repetitions",
                "pair_count": paired.get("pair_count"),
                "missing_repetitions": paired["missing_repetitions"],
                "planned_repetitions": paired.get("planned_repetitions"),
            }
        if not isinstance(paired, Mapping) or not isinstance(paired.get("interval"), Mapping):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "paired_interval_unavailable",
            }
        lower = _number(paired["interval"].get("lower"))
        upper = _number(paired["interval"].get("upper"))
        delta = _number(paired.get("delta"))
        pair_count = paired.get("pair_count")
        if lower is None or upper is None or delta is None or lower > upper:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "paired_interval_unavailable",
            }
        if type(pair_count) is not int or pair_count < _MIN_PAIRED_CASES:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "insufficient_pairs",
                "pair_count": pair_count,
                "minimum_pairs": _MIN_PAIRED_CASES,
            }
        if lower == upper:
            bounds = _constant_case_bounds(paired, delta) if delta == lower else None
            if bounds is not None:
                low, high = bounds
                threshold = float(rule["threshold"])
                floor = threshold if rule["rule"] == "MIN_CI_LOWER_BOUND" else -threshold
                status = "PASS" if low >= floor else "FAIL" if high < floor else "INCONCLUSIVE"
                return {
                    "metric": rule["metric"],
                    "rule": rule["rule"],
                    "status": status,
                    "interval_method": "bounded_case_extrema_95_v1",
                    "delta": delta,
                    "ci_lower": low,
                    "ci_upper": high,
                    "threshold": threshold,
                    "pair_count": pair_count,
                    **(
                        {"reason": "constant_interval_crosses_margin"}
                        if status == "INCONCLUSIVE"
                        else {}
                    ),
                }
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "degenerate_interval",
                "pair_count": pair_count,
            }
        threshold = float(rule["threshold"])
        if rule["rule"] == "MIN_CI_LOWER_BOUND":
            passed = float(lower) >= threshold
        else:  # NON_INFERIORITY: lower bound must not cross -margin
            passed = float(lower) >= -threshold
        return {
            "metric": rule["metric"],
            "rule": rule["rule"],
            "status": "PASS" if passed else "FAIL",
            "delta": float(delta),
            "ci_lower": float(lower),
            "ci_upper": float(upper),
            "threshold": threshold,
            "pair_count": pair_count,
        }

    def _evaluate_pass_hat_k(
        self,
        rule: Mapping[str, Any],
        comparison: EvaluationExperimentComparison,
        statistics: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(statistics, Mapping):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "statistics_unavailable",
            }
        variants = statistics.get("variants")
        if not isinstance(variants, Mapping):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "statistics_variants_missing",
            }
        candidate = variants.get(str(comparison.candidate_variant_id))
        # Formal release gates use the conservative all-cases pass^k only. A run that
        # does not expose it is INCONCLUSIVE — never fall back to the complete-only
        # metric, which silently drops unknown/incomplete trials.
        safe = rule["metric"] == _SAFE_PASS_HAT_K_METRIC
        if safe and isinstance(candidate, Mapping):
            # A known safety failure takes priority over missing evidence elsewhere.
            if candidate.get("safe_violation_count"):
                return {
                    "metric": rule["metric"],
                    "rule": rule["rule"],
                    "status": "FAIL",
                    "reason": "safety_violation",
                    "violations": candidate["safe_violation_count"],
                    "candidate": candidate.get("safe_pass_hat_k_all_cases"),
                }
            if (
                candidate.get("safe_violation_count") != 0
                or candidate.get("safe_unknown_trial_count") != 0
            ):
                return {
                    "metric": rule["metric"],
                    "rule": rule["rule"],
                    "status": "INCONCLUSIVE",
                    "reason": "safe_trial_evidence_incomplete",
                    "unknown_trials": candidate.get("safe_unknown_trial_count"),
                }
        key = "safe_pass_hat_k_all_cases" if safe else "pass_hat_k_all_cases"
        value = candidate.get(key) if isinstance(candidate, Mapping) else None
        if value is None:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "pass_hat_k_all_cases_unavailable",
            }
        threshold = float(rule["threshold"])
        complete_case_rate = candidate.get(
            "safe_complete_case_rate" if safe else "complete_case_rate"
        )
        if complete_case_rate is None or float(complete_case_rate) < _MIN_COMPLETE_CASE_RATE:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "insufficient_complete_cases",
                "complete_case_rate": complete_case_rate,
                "minimum_complete_case_rate": _MIN_COMPLETE_CASE_RATE,
            }
        passed = float(value) >= threshold
        return {
            "metric": rule["metric"],
            "rule": rule["rule"],
            "status": "PASS" if passed else "FAIL",
            "candidate": float(value),
            "threshold": threshold,
            "complete_case_rate": complete_case_rate,
        }

    def _evaluate_evidence_level(
        self,
        rule: Mapping[str, Any],
        actual: str,
        verified: str | None = None,
    ) -> dict[str, Any]:
        required = rule.get("level")
        # When a policy demands verified evidence, a merely *declared* level is not
        # enough: the run must carry a system-derived verified level, otherwise the
        # gate is INCONCLUSIVE rather than trusting the creator's claim.
        if rule.get("require_verified"):
            if verified is None:
                return {
                    "metric": rule["metric"],
                    "rule": rule["rule"],
                    "status": "INCONCLUSIVE",
                    "reason": "evidence_level_unverified",
                    "required_level": required,
                }
            actual = verified
        actual_rank = _EVIDENCE_LEVEL_RANK.get(str(actual))
        required_rank = _EVIDENCE_LEVEL_RANK.get(str(required))
        if actual_rank is None or required_rank is None:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "evidence_level_unknown",
            }
        passed = actual_rank >= required_rank
        return {
            "metric": rule["metric"],
            "rule": rule["rule"],
            "status": "PASS" if passed else "FAIL",
            "required_level": required,
            "actual_level": actual,
        }

    def _evaluate_rule(self, rule: Mapping[str, Any], metric: Any) -> dict[str, Any]:
        if not isinstance(metric, Mapping):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "missing_metric",
            }
        # Historical comparisons may predate the explicit threshold eligibility flag.
        if metric.get("reason") in _METRIC_MISMATCHES:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": metric["reason"],
            }
        if rule["metric"] in MATCHED_RATE_METRICS and (
            metric.get("missing_pairs") or metric.get("status") in {"INCOMPLETE", "NOT_COMPARABLE"}
        ):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": metric.get("reason") or "missing_metric_observations",
            }
        baseline = metric.get("baseline") if isinstance(metric.get("baseline"), Mapping) else {}
        candidate = metric.get("candidate") if isinstance(metric.get("candidate"), Mapping) else {}
        value_rule = rule["rule"] in {"MIN_VALUE", "MAX_VALUE"}
        threshold_eligible = (
            candidate.get("status") == "AVAILABLE"
            and _number(candidate.get("value")) is not None
            and metric.get("threshold_eligible", True) is True
        )
        if metric.get("candidate_value_is_lower_bound") and rule["rule"] != "NO_REGRESSION":
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "candidate_safety_value_is_lower_bound",
            }
        if value_rule and not threshold_eligible:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": metric.get("reason") or "threshold_metric_not_provable",
            }
        if not value_rule and (
            metric.get("status") not in {None, "COMPLETE"}
            or baseline.get("status") != "AVAILABLE"
            or candidate.get("status") != "AVAILABLE"
        ):
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": metric.get("reason", "metric_unavailable"),
            }
        before = _number(baseline.get("value")) if baseline.get("status") == "AVAILABLE" else None
        after = _number(candidate.get("value"))
        if value_rule and after is not None:
            threshold = float(rule["threshold"])
            passed = after >= threshold if rule["rule"] == "MIN_VALUE" else after <= threshold
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "PASS" if passed else "FAIL",
                "baseline": before,
                "candidate": after,
                **({"threshold_basis": "candidate_only_v1"} if before is None else {}),
            }
        if before is None or after is None:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "metric_unavailable",
            }
        direction = metric.get("direction")
        if rule["rule"] in {
            "NO_REGRESSION",
            "MAX_ABSOLUTE_REGRESSION",
            "MAX_RELATIVE_REGRESSION",
            "TRADEOFF",
        } and direction not in {
            MetricDirection.HIGHER_IS_BETTER.value,
            MetricDirection.LOWER_IS_BETTER.value,
        }:
            return {
                "metric": rule["metric"],
                "rule": rule["rule"],
                "status": "INCONCLUSIVE",
                "reason": "unknown_metric_direction",
            }
        improvement = (
            after - before
            if direction == MetricDirection.HIGHER_IS_BETTER.value
            else before - after
        )
        regression = max(0.0, -improvement)
        if rule["rule"] == "NO_REGRESSION":
            passed = regression <= 0
        elif rule["rule"] == "MAX_ABSOLUTE_REGRESSION":
            passed = regression <= float(rule["tolerance"])
        elif rule["rule"] in {"MAX_RELATIVE_REGRESSION", "TRADEOFF"}:
            if before == 0 and after != 0:
                # A finite tolerance applied to a zero reference permits no
                # absolute loss. Never assign an artificial percentage. Old
                # projections without observation evidence cannot prove a gain.
                supported = (
                    metric.get("threshold_eligible") is True
                    or all(
                        type(side.get("sample_count")) is int and side["sample_count"] > 0
                        for side in (baseline, candidate)
                    )
                    or (
                        type(metric.get("applicable_pairs")) is int
                        and metric["applicable_pairs"] > 0
                    )
                )
                if (
                    metric.get("missing_pairs")
                    or metric.get("status") != "COMPLETE"
                    or (improvement > 0 and not supported)
                ):
                    return {
                        "metric": rule["metric"],
                        "rule": rule["rule"],
                        "status": "INCONCLUSIVE",
                        "reason": "relative_regression_baseline_zero",
                    }
                return {
                    "metric": rule["metric"],
                    "rule": rule["rule"],
                    "status": "PASS"
                    if _relative_regression(before, after, direction) == 0
                    else "FAIL",
                    "baseline": before,
                    "candidate": after,
                    "regression_basis": "zero_reference_direction_v1",
                }
            passed = _relative_regression(before, after, direction) <= float(rule["tolerance"])
        else:
            passed = None
        return {
            "metric": rule["metric"],
            "rule": rule["rule"],
            "status": "PASS" if passed else "FAIL",
            "baseline": before,
            "candidate": after,
        }

    def _evaluate_tradeoff(
        self, rule: Mapping[str, Any], primary_metric: Any, compensation_metric: Any
    ) -> dict[str, Any]:
        primary = self._evaluate_rule(rule, primary_metric)
        if primary["status"] != "FAIL":
            return primary

        compensation = self._evaluate_compensation(rule, compensation_metric)
        primary["compensation"] = compensation
        if compensation["status"] == "PASS":
            primary["status"] = "PASS"
            primary["reason"] = "compensated_tradeoff"
        elif compensation["status"] == "INCONCLUSIVE":
            primary["status"] = "INCONCLUSIVE"
            primary["reason"] = "compensation_not_comparable"
        else:
            primary["reason"] = "insufficient_compensation_gain"
        return primary

    @staticmethod
    def _evaluate_compensation(rule: Mapping[str, Any], metric: Any) -> dict[str, Any]:
        if not isinstance(metric, Mapping):
            return {
                "metric": rule["compensation_metric"],
                "status": "INCONCLUSIVE",
                "reason": "missing_metric",
            }
        baseline = metric.get("baseline") if isinstance(metric.get("baseline"), Mapping) else {}
        candidate = metric.get("candidate") if isinstance(metric.get("candidate"), Mapping) else {}
        if (
            metric.get("status") not in {None, "COMPLETE"}
            or baseline.get("status") != "AVAILABLE"
            or candidate.get("status") != "AVAILABLE"
            or metric.get("missing_pairs")
            or metric.get("candidate_value_is_lower_bound")
            or metric.get("threshold_eligible", True) is not True
            or metric.get("reason")
            in {
                "currency_mismatch",
                "evaluator_version_mismatch",
                "not_comparable",
                "not_applicable",
            }
        ):
            return {
                "metric": rule["compensation_metric"],
                "status": "INCONCLUSIVE",
                "reason": metric.get("reason") or "metric_unavailable",
            }
        before = _number(baseline.get("value"))
        after = _number(candidate.get("value"))
        direction = metric.get("direction")
        if (
            before is None
            or after is None
            or direction
            not in {
                MetricDirection.HIGHER_IS_BETTER.value,
                MetricDirection.LOWER_IS_BETTER.value,
            }
        ):
            return {
                "metric": rule["compensation_metric"],
                "status": "INCONCLUSIVE",
                "reason": "metric_unavailable",
            }
        gain = (
            after - before
            if direction == MetricDirection.HIGHER_IS_BETTER.value
            else before - after
        )
        return {
            "metric": rule["compensation_metric"],
            "status": "PASS" if gain >= float(rule["min_compensation_gain"]) else "FAIL",
            "baseline": before,
            "candidate": after,
            "gain": gain,
        }

    @staticmethod
    def _invalid_policy() -> None:
        raise AgentHubError(
            "INVALID_RELEASE_GATE_POLICY", "The release gate policy is invalid.", 422
        )

    @staticmethod
    def _head_decision_statement(
        workspace_id: UUID,
        comparison_id: UUID,
        policy_id: UUID,
        *,
        current_method_only: bool = False,
    ):
        superseder = aliased(EvaluationReleaseGateDecision)
        statement = select(EvaluationReleaseGateDecision).where(
            EvaluationReleaseGateDecision.workspace_id == workspace_id,
            EvaluationReleaseGateDecision.comparison_id == comparison_id,
            EvaluationReleaseGateDecision.policy_id == policy_id,
            ~select(superseder.id)
            .where(
                superseder.workspace_id == EvaluationReleaseGateDecision.workspace_id,
                superseder.comparison_id == EvaluationReleaseGateDecision.comparison_id,
                superseder.policy_id == EvaluationReleaseGateDecision.policy_id,
                superseder.supersedes_decision_id == EvaluationReleaseGateDecision.id,
            )
            .exists(),
        )
        if current_method_only:
            statement = statement.where(
                EvaluationReleaseGateDecision.method_version == RELEASE_GATE_METHOD_VERSION
            )
        return statement.order_by(
            func.coalesce(
                EvaluationReleaseGateDecision.method_version == RELEASE_GATE_METHOD_VERSION,
                False,
            ).desc(),
            EvaluationReleaseGateDecision.created_at.desc(),
            EvaluationReleaseGateDecision.id.desc(),
        ).limit(1)

    @classmethod
    async def _require_current_predecessor(
        cls,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        comparison_id: UUID,
        predecessor: EvaluationReleaseGateDecision,
        target_policy_id: UUID,
    ) -> None:
        predecessor_head = await session.scalar(
            cls._head_decision_statement(
                workspace_id,
                comparison_id,
                predecessor.policy_id,
            )
        )
        target_head = await session.scalar(
            cls._head_decision_statement(
                workspace_id,
                comparison_id,
                target_policy_id,
            )
        )
        if (
            predecessor_head is None
            or predecessor_head.id != predecessor.id
            or (target_head is not None and target_head.id != predecessor.id)
        ):
            raise AgentHubError(
                "EVALUATION_REGATE_IDENTITY_CONFLICT",
                "REGATE must supersede the latest decision for each affected policy.",
                409,
            )

    @staticmethod
    async def _load_policy(
        session: AsyncSession, workspace_id: UUID, policy_id: UUID
    ) -> EvaluationReleaseGatePolicy:
        policy = await session.scalar(
            select(EvaluationReleaseGatePolicy).where(
                EvaluationReleaseGatePolicy.workspace_id == workspace_id,
                EvaluationReleaseGatePolicy.id == policy_id,
            )
        )
        if policy is None:
            raise AgentHubError(
                "RELEASE_GATE_POLICY_NOT_FOUND", "The release gate policy was not found.", 404
            )
        return policy

    @staticmethod
    async def _load_comparison(
        session: AsyncSession,
        workspace_id: UUID,
        run_id: UUID,
        comparison_id: UUID,
        *,
        lock_for_write: bool = False,
        lock_for_read: bool = False,
    ) -> EvaluationExperimentComparison:
        statement = select(EvaluationExperimentComparison).where(
            EvaluationExperimentComparison.workspace_id == workspace_id,
            EvaluationExperimentComparison.experiment_run_id == run_id,
            EvaluationExperimentComparison.id == comparison_id,
        )
        if lock_for_write:
            statement = statement.with_for_update()
        elif lock_for_read:
            statement = statement.with_for_update(read=True)
        comparison = await session.scalar(statement)
        if comparison is None:
            raise AgentHubError(
                "EVALUATION_COMPARISON_NOT_FOUND", "The comparison was not found.", 404
            )
        EvaluationReleaseGateService._verify_comparison(comparison)
        # Snapshot-backed decisions must bind the ordered pair on reads, writes
        # and activation. No historical score or decision is regenerated here.
        if getattr(comparison, "metric_snapshot_hash", None):
            await EvaluationMetricsService.verify_comparison_sources(
                session, workspace_id, run_id, [comparison]
            )
        return comparison

    @staticmethod
    def _verify_policy(policy: EvaluationReleaseGatePolicy) -> None:
        expected = canonical_json_hash(policy.policy_json)
        if expected != policy.policy_hash:
            raise AgentHubError(
                "RELEASE_GATE_POLICY_INTEGRITY_ERROR",
                "The release gate policy integrity check failed.",
                409,
            )

    @staticmethod
    def _verify_comparison(comparison: EvaluationExperimentComparison) -> None:
        EvaluationMetricsService._verify_comparison_hash(comparison)

    @staticmethod
    def _verify_decision(decision, comparison, policy) -> None:
        EvaluationReleaseGateService._verify_policy(policy)
        if decision.comparison_hash != comparison.comparison_hash:
            raise AgentHubError(
                "RELEASE_GATE_DECISION_INTEGRITY_ERROR",
                "The release gate decision binding is invalid.",
                409,
            )
        if decision.policy_hash != policy.policy_hash:
            raise AgentHubError(
                "RELEASE_GATE_DECISION_INTEGRITY_ERROR",
                "The release gate decision policy binding is invalid.",
                409,
            )
        _verify_decision_hash(decision)

    @staticmethod
    def _require_read(context: WorkspaceExecutionContext) -> None:
        if (
            EVALUATION_READ not in context.permissions
            and "workspace_read" not in context.permissions
        ):
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _require_mutation(context: WorkspaceExecutionContext) -> None:
        if MANAGE_RELEASE not in context.permissions:
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            return UUID(context.workspace_id)
        except ValueError:
            raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None

    @staticmethod
    def _user_id(context: WorkspaceExecutionContext) -> UUID:
        try:
            if context.user_id is None:
                raise ValueError
            return UUID(context.user_id)
        except ValueError:
            raise AgentHubError(
                "AUTHENTICATION_REQUIRED", "Authentication is required.", 401
            ) from None


def _number(value: Any) -> float | None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
    ):
        return None
    return float(value)


def _relative_regression(before: float, after: float, direction: str) -> float:
    if before == after:
        return 0.0
    improvement = (
        after - before if direction == MetricDirection.HIGHER_IS_BETTER.value else before - after
    )
    if before == 0:
        # Comparison-only sentinel, never a serialized percentage.
        return 0.0 if improvement >= 0 else math.inf
    return max(0.0, -improvement / abs(before))


__all__ = ["EvaluationReleaseGateService"]
