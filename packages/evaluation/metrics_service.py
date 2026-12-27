"""Immutable M7-D metric snapshots and paired comparisons."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import ROUND_HALF_UP, Decimal
from math import isclose
from statistics import mean, pstdev
from typing import Any
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.rbac import EVALUATION_READ, EVALUATION_RUN
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.execution_contract import METRIC_NAMES as EXECUTION_METRICS
from packages.evaluation.execution_contract import frozen_execution_outcome_version
from packages.evaluation.execution_snapshot import (
    verify_execution_binding,
    verify_execution_comparison,
    verify_execution_rows,
    verify_execution_trial,
)
from packages.evaluation.foundation_metrics import foundation_metrics
from packages.evaluation.interactive_layer2 import persisted_observation
from packages.evaluation.metrics import (
    MATCHED_RATE_METRICS,
    EvaluatorRegistry,
    MetricAggregationKind,
    MetricDirection,
    MetricStatus,
    MetricValue,
    aggregate_metric_values,
    compare_metric_values,
    percentile,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentComparison,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    EvaluationMetricResult,
    EvaluationMetricSnapshot,
)

_TERMINAL_RUNS = {"SUCCEEDED", "FAILED", "CANCELLED"}
_TERMINAL_CASES = {"SUCCEEDED", "FAILED", "CANCELLED"}
_COMPLETE_SET = "runtime_complete_evidence_set_rate"
_COMPARISON_METHODS = {
    **dict.fromkeys(MATCHED_RATE_METRICS, "complete_repetitions_v1"),
    "latency_p95_ms": "request_percentile_v1",
}


def _require_retrieval(condition: object) -> None:
    if not condition:
        raise AgentHubError(
            "EVALUATION_RETRIEVAL_BINDING_MISMATCH",
            "Retrieval evidence does not match the frozen bindings.",
            409,
        )


def _retrieval_id(value: Any) -> str:
    _require_retrieval(isinstance(value, str) and value and value.strip() == value)
    return value


def _chunk_ids(value: Any) -> list[str] | None:
    """Missing/null means unmeasured. A measured empty stage is a real observation."""
    if value is None:
        return None
    _require_retrieval(isinstance(value, list))
    return [_retrieval_id(chunk) for chunk in value]


def _binding_kb(row: Mapping) -> str:
    _require_retrieval(isinstance(row, Mapping))
    kb = _retrieval_id(row.get("knowledge_base_id", row.get("kb_id")))
    _require_retrieval(row.get("kb_id", kb) == kb)
    return kb


def _retrieval_scope(observation, item, variant):
    """Join by (KB, snapshot), never by binding position or the live latest version."""
    requested = (getattr(item, "input", None) or {}).get("knowledge_base_id")
    frozen = getattr(variant, "effective_knowledge_snapshots", None) or []
    _require_retrieval(isinstance(frozen, list))
    plan = {}
    for ref in frozen:
        kb = _binding_kb(ref)
        if requested is not None and kb != requested:
            continue
        key = kb, _retrieval_id(ref.get("snapshot_id"))
        _require_retrieval(key not in plan)
        plan[key] = ref
    _require_retrieval(not frozen or plan)
    if "variant_hash" in observation and getattr(variant, "variant_hash", None):
        _require_retrieval(observation["variant_hash"] == variant.variant_hash)

    nested = "knowledge_bindings" in observation
    if nested:
        rows = observation["knowledge_bindings"]
        _require_retrieval(isinstance(rows, list))
    elif "knowledge_base_id" in observation or "kb_id" in observation:
        rows = [observation]
    else:
        # Old unbound projections have no per-KB ranking. Do not manufacture one.
        _require_retrieval(
            "snapshot_id" not in observation and "snapshot_content_hash" not in observation
        )
        _require_retrieval(
            not plan
            or not any(
                observation.get(field)
                for field in (
                    "candidate_chunk_ids",
                    "final_chunk_ids",
                    "model_context_chunk_ids",
                    "context_chunk_ids",
                )
            )
        )
        return [], plan

    def identity(row):
        kb = _binding_kb(row)
        _require_retrieval(requested is None or kb == requested)
        sid = row.get("snapshot_id")
        if sid is None and plan:
            # Pre-schema nested observations only named the KB.
            # Never infer a snapshot for a versioned projection or a hashed plan.
            matches = [key for key in plan if key[0] == kb]
            _require_retrieval(
                nested
                and "snapshot_id" not in row
                and len(matches) == 1
                and "observation_schema_version" not in observation
                and "snapshot_content_hash" not in plan[matches[0]]
            )
            sid = matches[0][1]
        key = kb, _retrieval_id(sid) if sid is not None else None
        _require_retrieval(not plan or key in plan)
        if "snapshot_content_hash" in row:
            _require_retrieval(
                _retrieval_id(row["snapshot_content_hash"])
                == plan.get(key, {}).get("snapshot_content_hash")
            )
        return key

    observed = set()
    for row in rows:
        key = identity(row)
        _require_retrieval(key not in observed)
        observed.add(key)
    if nested and any(
        k in observation
        for k in ("knowledge_base_id", "kb_id", "snapshot_id", "snapshot_content_hash")
    ):
        # The driver's union preserves the first binding's identity at the top level.
        _require_retrieval(identity(observation) in observed)
    if plan and (
        "observation_schema_version" in observation
        or any("snapshot_content_hash" in ref for ref in plan.values())
    ):
        _require_retrieval(observed == plan.keys())
    return rows, plan


def _qa_visibility(case, item, variant):
    """Score run-bound compact evidence, never the union of retrieval/tool events."""
    from packages.agent_runtime.evaluation_evidence import chunk_key

    obs = case.observation or {}
    groups = item.expected.get("evidence_sets")
    if not groups or obs.get("visible_chunk_digests") is None:
        return {}
    if obs.get("driver_kind") != "runtime" or obs.get("observed_agent_status") != "SUCCEEDED":
        return {}
    _require_retrieval(
        case.workspace_id == item.workspace_id == variant.workspace_id
        and case.agent_run_id is not None
        and obs.get("agent_run_id") == str(case.agent_run_id)
        and obs.get("variant_hash") == variant.variant_hash
        and obs.get("category") == "KNOWLEDGE_QA"
        and case.experiment_variant_id == variant.id
        and case.dataset_item_id == item.id
    )
    delivered = _chunk_ids(obs["visible_chunk_digests"])
    _require_retrieval(
        delivered is not None
        and len(set(delivered)) == len(delivered)
        and all(len(v) == 64 and not set(v) - set("0123456789abcdef") for v in delivered)
    )
    visible = set(delivered)
    complete = any(
        group and all(chunk_key(case.workspace_id, case.agent_run_id, k) in visible for k in group)
        for group in groups
    )
    return {_COMPLETE_SET: int(complete)}


def _retrieval_trial(case, item, variant):
    """One call per evaluated sample. Keep candidate, final and visible stages disjoint."""
    if item.category == "KNOWLEDGE_QA":
        return _qa_visibility(case, item, variant)
    from packages.evaluation.scoring.retrieval import (
        BindingRanking,
        component_metrics,
        runtime_evidence_metrics,
    )

    obs = {} if case.observation is None else case.observation
    _require_retrieval(isinstance(obs, Mapping))
    # Historical controlled fixtures copied rankings from labels. Billing data
    # added by the runner does not turn them into retrieval observations.
    kind = obs.get("driver_kind")
    fixture = kind == "synthetic" or (
        kind == "controlled"
        and obs.keys().isdisjoint(
            (
                "variant_hash",
                "agent_run_id",
                "field_sources",
                "selection_chunk_ids",
                "model_context_chunk_ids",
                "context_chunk_ids",
                "visible_chunk_digests",
            )
        )
    )
    if fixture and obs.keys().isdisjoint(
        ("knowledge_base_id", "kb_id", "knowledge_bindings", "snapshot_id", "snapshot_content_hash")
    ):
        return {}
    rows, plan = _retrieval_scope(obs, item, variant)
    expected = item.expected or {}
    gold = _chunk_ids(expected.get("relevant_chunk_ids")) or []
    owners = (
        expected.get("relevant_chunk_ids_by_kb") or expected.get("relevant_chunk_ids_per_kb") or {}
    )
    _require_retrieval(isinstance(owners, Mapping))
    requested = (getattr(item, "input", None) or {}).get("knowledge_base_id")
    if requested is not None and owners:
        gold = _chunk_ids(owners.get(requested)) or []

    kb_ids = {kb for kb, _ in plan} or set(owners) or {_binding_kb(row) for row in rows}
    if requested is not None:
        kb_ids = {requested}
    candidates = defaultdict(list)
    # Explicit legacy [] means a measured miss. A missing candidate stage is unknown.
    measured = bool(rows) or obs.get("knowledge_bindings") == []
    for row in rows:
        ranked = _chunk_ids(row.get("candidate_chunk_ids"))
        if ranked is None:
            measured = False
            continue
        k = row.get("candidate_top_k")
        _require_retrieval(k is None or (type(k) is int and k > 0))
        candidates[_binding_kb(row)].extend(ranked[:k])
    values = {}
    if measured and kb_ids:
        rankings = []
        hits = total = 0
        for kb in sorted(kb_ids):
            relevant = gold if len(kb_ids) == 1 else []
            if owners:
                relevant = _chunk_ids(owners.get(kb)) or []
            targets = frozenset(relevant)
            rankings.append(BindingRanking(kb, targets, candidates[kb]))
            hits += len(targets.intersection(candidates[kb]))
            total += len(targets)
        values["retrieval_component_macro_recall"] = component_metrics(rankings).macro_recall
        if total:
            values["retrieval_component_micro_recall"] = (hits, total)
        if gold:
            union = {chunk for ranked in candidates.values() for chunk in ranked}
            targets = set(gold)
            values["retrieval_component_union_recall"] = len(targets & union) / len(targets)

    final = _chunk_ids(obs.get("final_chunk_ids"))
    visible = _chunk_ids(obs.get("model_context_chunk_ids", obs.get("context_chunk_ids")))
    for prefix, ids in (("retrieval_final_evidence", final), ("runtime_evidence", visible)):
        if ids is None or not gold:
            continue
        stage = runtime_evidence_metrics(ids, gold)
        values[prefix + "_recall"] = stage["context_recall"]
        values[prefix + "_precision"] = stage["context_precision"]
        values[prefix + "_coverage"] = stage["evidence_coverage"]
    if visible is not None and gold:
        # One successful alternative suffices. A partial match across alternatives does not.
        groups = expected.get("evidence_sets", [gold])
        _require_retrieval(isinstance(groups, list) and groups)
        alternatives = [_chunk_ids(group) for group in groups]
        _require_retrieval(all(group and set(group) <= set(gold) for group in alternatives))
        context = set(visible)
        values[_COMPLETE_SET] = int(any(context.issuperset(group) for group in alternatives))
    return values


def is_external_run(run: EvaluationExperimentRun) -> bool:
    # Empty or partially populated provenance must never fall back to native scoring.
    return (
        getattr(run, "external_execution", None) is not None
        or getattr(run, "external_request_id", None) is not None
    )


def require_native_run(run: EvaluationExperimentRun) -> None:
    if is_external_run(run):
        raise AgentHubError(
            "EVALUATION_EXTERNAL_RUN_UNSUPPORTED",
            "External runs cannot use native scoring or release gates.",
            409,
        )


class EvaluationMetricsService:
    def __init__(
        self,
        registry: EvaluatorRegistry | None = None,
        *,
        manifest: Mapping[str, Any] | None = None,
    ) -> None:
        self._manifest = manifest
        self.registry = registry or EvaluatorRegistry()

    async def materialize_metrics(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> dict[str, Any]:
        self._require_mutation(context)
        workspace_id = self._workspace_id(context)
        run = await self._load_run(session, workspace_id, run_id)
        existing = await session.scalar(
            select(EvaluationMetricSnapshot)
            .where(
                EvaluationMetricSnapshot.workspace_id == workspace_id,
                EvaluationMetricSnapshot.experiment_run_id == run_id,
            )
            .with_for_update()
        )
        if existing is not None:
            return await self._read_snapshot(session, existing, run)

        experiment = await self._load_experiment(session, workspace_id, run)
        registry = self._validate_manifest(experiment)
        service = EvaluationMetricsService(registry, manifest=experiment.evaluator_manifest)
        rows = await self._load_and_validate_case_set(session, workspace_id, run, experiment)
        output = service._metrics_output(run_id, rows)
        metric_records = service._metric_records(workspace_id, run_id, output)
        if run.profile_version_id is not None:
            profile_version, profile_identity = await self._frozen_profile(
                session, workspace_id, run, experiment, rows
            )
            metric_records.extend(
                service._profile_metric_records(
                    workspace_id,
                    run_id,
                    rows,
                    profile_version,
                    profile_identity,
                )
            )
            metric_records.extend(
                service._profile_variant_metric_records(
                    workspace_id,
                    run_id,
                    rows,
                    profile_version,
                    profile_identity,
                )
            )
        metric_records.extend(service._approval_metric_records(workspace_id, run_id, rows))
        metric_records.extend(service._retrieval_component_records(workspace_id, run_id, rows))
        for record in metric_records:
            session.add(record)
        await session.flush()
        persisted_metric_records = list(
            await session.scalars(
                select(EvaluationMetricResult)
                .where(
                    EvaluationMetricResult.workspace_id == workspace_id,
                    EvaluationMetricResult.experiment_run_id == run_id,
                )
                .order_by(
                    EvaluationMetricResult.dimension,
                    EvaluationMetricResult.category,
                    EvaluationMetricResult.metric_name,
                )
                .execution_options(populate_existing=True)
            )
        )

        verify_execution_rows(experiment.evaluator_manifest, rows, persisted_metric_records)
        snapshot = EvaluationMetricSnapshot(
            workspace_id=workspace_id,
            experiment_run_id=run_id,
            evaluator_manifest=experiment.evaluator_manifest,
            evaluator_manifest_hash=canonical_json_hash(experiment.evaluator_manifest),
            case_result_set_hash=self._case_result_set_hash(rows),
            metrics_hash=self._metric_rows_hash(persisted_metric_records),
            created_by=self._user_id(context),
        )
        session.add(snapshot)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            await session.refresh(snapshot)
            existing = await session.scalar(
                select(EvaluationMetricSnapshot).where(
                    EvaluationMetricSnapshot.workspace_id == workspace_id,
                    EvaluationMetricSnapshot.experiment_run_id == run_id,
                )
            )
            if existing is None:
                raise
            return await self._read_snapshot(session, existing)
        return self._payload(
            snapshot,
            _output_from_metric_rows(run_id, persisted_metric_records),
        )

    async def get_persisted_metrics(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> dict[str, Any]:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        run = await self._load_run(session, workspace_id, run_id)
        snapshot = await session.scalar(
            select(EvaluationMetricSnapshot).where(
                EvaluationMetricSnapshot.workspace_id == workspace_id,
                EvaluationMetricSnapshot.experiment_run_id == run_id,
            )
        )
        if snapshot is None:
            raise AgentHubError(
                "EVALUATION_METRICS_NOT_MATERIALIZED",
                "Metrics have not been materialized for this experiment run.",
                404,
            )
        return await self._read_snapshot(session, snapshot, run)

    async def compute_run_metrics(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> dict[str, Any]:
        return await self.get_persisted_metrics(session, context=context, run_id=run_id)

    async def create_comparison(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        baseline_variant_id: UUID,
        candidate_variant_id: UUID,
    ) -> EvaluationExperimentComparison:
        self._require_mutation(context)
        workspace_id = self._workspace_id(context)
        run = await self._load_run(session, workspace_id, run_id)
        snapshot = await session.scalar(
            select(EvaluationMetricSnapshot).where(
                EvaluationMetricSnapshot.workspace_id == workspace_id,
                EvaluationMetricSnapshot.experiment_run_id == run_id,
            )
        )
        if snapshot is None:
            raise AgentHubError(
                "EVALUATION_METRICS_NOT_MATERIALIZED",
                "Materialize metrics before creating a comparison.",
                409,
            )
        output = await self._read_snapshot(session, snapshot, run)
        comparison_service = EvaluationMetricsService(
            self._validate_manifest(snapshot), manifest=snapshot.evaluator_manifest
        )
        baseline, candidate = await self._load_comparison_variants(
            session, workspace_id, run, baseline_variant_id, candidate_variant_id
        )
        existing = await session.scalar(
            select(EvaluationExperimentComparison).where(
                EvaluationExperimentComparison.workspace_id == workspace_id,
                EvaluationExperimentComparison.experiment_run_id == run_id,
                EvaluationExperimentComparison.baseline_variant_id == baseline_variant_id,
                EvaluationExperimentComparison.candidate_variant_id == candidate_variant_id,
            )
        )
        if existing is not None:
            self._verify_comparison_hash(existing)
            self._verify_comparison_binding(existing, snapshot, output)
            self._verify_comparison_variants(existing, baseline, candidate, snapshot)
            return existing

        metric_rows = list(
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.workspace_id == workspace_id,
                    EvaluationMetricResult.experiment_run_id == run_id,
                    EvaluationMetricResult.dimension == "VARIANT",
                    EvaluationMetricResult.category == "ALL",
                    EvaluationMetricResult.experiment_variant_id.in_(
                        [baseline_variant_id, candidate_variant_id]
                    ),
                )
            )
        )
        by_variant: dict[UUID, dict[str, EvaluationMetricResult]] = defaultdict(dict)
        for row in metric_rows:
            by_variant[row.experiment_variant_id][row.metric_name] = row
            comparison_service._register_persisted_definition(row)
        names = sorted(
            set(by_variant[baseline_variant_id]).intersection(by_variant[candidate_variant_id])
        )
        metrics: dict[str, Any] = {}
        evaluator_mismatch = False
        rows = await self._case_rows(session, workspace_id, run_id)
        profile_trials = {}
        if getattr(run, "profile_version_id", None) is not None:
            experiment = await self._load_experiment(session, workspace_id, run)
            profile_trials = await comparison_service._profile_trials(
                session, workspace_id, run, experiment, rows
            )
        for name in names:
            before_row = by_variant[baseline_variant_id][name]
            after_row = by_variant[candidate_variant_id][name]
            before = _metric_from_row(before_row)
            after = _metric_from_row(after_row)
            mismatch = _metric_mismatch(before_row, after_row)
            if mismatch:
                evaluator_mismatch |= mismatch == "evaluator_version_mismatch"
                metrics[name] = _not_comparable_metric(before, after, mismatch)
                continue
            metrics[name] = comparison_service._compare_observations(
                rows,
                profile_trials,
                baseline_variant_id,
                candidate_variant_id,
                before,
                after,
                run.repetitions,
            )

        complete_pairs, incomplete_pairs = await self._pair_count(
            session, workspace_id, run, baseline_variant_id, candidate_variant_id
        )
        aggregate_available = any(
            isinstance(metric, Mapping)
            and (metric.get("baseline") or {}).get("status") == "AVAILABLE"
            and (metric.get("candidate") or {}).get("status") == "AVAILABLE"
            for metric in metrics.values()
        )
        status = (
            "NOT_COMPARABLE"
            if evaluator_mismatch or (complete_pairs == 0 and not aggregate_available)
            else "INCOMPLETE"
            if incomplete_pairs
            else "COMPLETE"
        )
        evaluator_versions = {
            name: by_variant[baseline_variant_id][name].evaluator_version for name in names
        }
        comparison = EvaluationExperimentComparison(
            workspace_id=workspace_id,
            experiment_run_id=run_id,
            baseline_variant_id=baseline_variant_id,
            candidate_variant_id=candidate_variant_id,
            metric_snapshot_id=snapshot.id,
            metric_snapshot_hash=snapshot.metrics_hash,
            baseline_variant_hash=baseline.variant_hash,
            candidate_variant_hash=candidate.variant_hash,
            evaluator_manifest_hash=snapshot.evaluator_manifest_hash,
            status=status,
            evaluator_versions=evaluator_versions,
            metrics=metrics,
            missing_pairs=incomplete_pairs,
            paired_pairs=complete_pairs,
            created_by=self._user_id(context),
        )
        comparison.comparison_hash = canonical_json_hash(
            self._comparison_hash_input(
                run_id,
                snapshot.metrics_hash,
                baseline.variant_hash,
                candidate.variant_hash,
                snapshot.evaluator_manifest_hash,
                evaluator_versions,
                metrics,
                complete_pairs,
                incomplete_pairs,
                status,
            )
        )
        self._verify_comparison_binding(comparison, snapshot, output)
        session.add(comparison)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            await session.refresh(snapshot)
            await session.refresh(baseline)
            await session.refresh(candidate)
            existing = await session.scalar(
                select(EvaluationExperimentComparison).where(
                    EvaluationExperimentComparison.workspace_id == workspace_id,
                    EvaluationExperimentComparison.experiment_run_id == run_id,
                    EvaluationExperimentComparison.baseline_variant_id == baseline_variant_id,
                    EvaluationExperimentComparison.candidate_variant_id == candidate_variant_id,
                )
            )
            if existing is None:
                raise
            self._verify_comparison_hash(existing)
            self._verify_comparison_binding(existing, snapshot, output)
            self._verify_comparison_variants(existing, baseline, candidate, snapshot)
            return existing
        return comparison

    async def get_comparisons(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> list[EvaluationExperimentComparison]:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        run = await self._load_run(session, workspace_id, run_id)
        snapshot = await session.scalar(
            select(EvaluationMetricSnapshot).where(
                EvaluationMetricSnapshot.workspace_id == workspace_id,
                EvaluationMetricSnapshot.experiment_run_id == run_id,
            )
        )
        if snapshot is None:
            raise AgentHubError(
                "EVALUATION_COMPARISON_NOT_FOUND",
                "No comparison artifact exists for this run.",
                404,
            )
        output = await self._read_snapshot(session, snapshot, run)
        comparisons = list(
            await session.scalars(
                select(EvaluationExperimentComparison)
                .where(
                    EvaluationExperimentComparison.workspace_id == workspace_id,
                    EvaluationExperimentComparison.experiment_run_id == run_id,
                )
                .order_by(EvaluationExperimentComparison.created_at)
            )
        )
        for comparison in comparisons:
            self._verify_comparison_hash(comparison)
            self._verify_comparison_binding(comparison, snapshot, output)
        await self.verify_comparison_sources(session, workspace_id, run_id, comparisons)
        return comparisons

    async def get_comparison(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        comparison_id: UUID,
    ) -> EvaluationExperimentComparison:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        run = await self._load_native_run(session, workspace_id, run_id)
        snapshot = await session.scalar(
            select(EvaluationMetricSnapshot).where(
                EvaluationMetricSnapshot.workspace_id == workspace_id,
                EvaluationMetricSnapshot.experiment_run_id == run_id,
            )
        )
        if snapshot is None:
            raise AgentHubError(
                "EVALUATION_COMPARISON_NOT_FOUND",
                "No comparison artifact exists for this run.",
                404,
            )
        output = await self._read_snapshot(session, snapshot, run)
        comparison = await session.scalar(
            select(EvaluationExperimentComparison).where(
                EvaluationExperimentComparison.workspace_id == workspace_id,
                EvaluationExperimentComparison.experiment_run_id == run_id,
                EvaluationExperimentComparison.id == comparison_id,
            )
        )
        if comparison is None:
            self._not_found("EVALUATION_COMPARISON_NOT_FOUND")
        self._verify_comparison_hash(comparison)
        self._verify_comparison_binding(comparison, snapshot, output)
        await self.verify_comparison_sources(session, workspace_id, run_id, [comparison])
        return comparison

    async def _read_snapshot(
        self,
        session: AsyncSession,
        snapshot: EvaluationMetricSnapshot,
        run: EvaluationExperimentRun | None = None,
    ) -> dict[str, Any]:
        if run is None:
            run = await self._load_native_run(
                session, snapshot.workspace_id, snapshot.experiment_run_id
            )
        if run.id != snapshot.experiment_run_id or run.workspace_id != snapshot.workspace_id:
            self._integrity_error("EVALUATION_METRICS_INTEGRITY_ERROR")
        experiment = await self._load_experiment(session, snapshot.workspace_id, run)
        if canonical_json_hash(experiment.evaluator_manifest) != snapshot.evaluator_manifest_hash:
            self._integrity_error("EVALUATION_METRICS_INTEGRITY_ERROR")
        rows = list(
            await session.scalars(
                select(EvaluationMetricResult)
                .where(
                    EvaluationMetricResult.workspace_id == snapshot.workspace_id,
                    EvaluationMetricResult.experiment_run_id == snapshot.experiment_run_id,
                )
                .order_by(
                    EvaluationMetricResult.dimension,
                    EvaluationMetricResult.category,
                    EvaluationMetricResult.metric_name,
                )
            )
        )
        if canonical_json_hash(snapshot.evaluator_manifest) != snapshot.evaluator_manifest_hash:
            self._integrity_error("EVALUATION_METRICS_INTEGRITY_ERROR")
        if frozen_execution_outcome_version(snapshot.evaluator_manifest):
            self._validate_manifest(experiment)
            run_rows = await self._load_and_validate_case_set(
                session, snapshot.workspace_id, run, experiment
            )
        else:
            run_rows = await self._case_rows(
                session, snapshot.workspace_id, snapshot.experiment_run_id
            )
        if self._case_result_set_hash(run_rows) != snapshot.case_result_set_hash:
            self._integrity_error("EVALUATION_METRICS_INTEGRITY_ERROR")
        if self._metric_rows_hash(rows) != snapshot.metrics_hash:
            self._integrity_error("EVALUATION_METRICS_INTEGRITY_ERROR")
        verify_execution_rows(snapshot.evaluator_manifest, run_rows, rows)
        return self._payload(snapshot, _output_from_metric_rows(snapshot.experiment_run_id, rows))

    async def _load_and_validate_case_set(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        run: EvaluationExperimentRun,
        experiment: EvaluationExperiment,
    ) -> list[tuple[Any, Any, Any]]:
        variants = list(
            await session.scalars(
                select(EvaluationExperimentVariant).where(
                    EvaluationExperimentVariant.workspace_id == workspace_id,
                    EvaluationExperimentVariant.experiment_id == experiment.id,
                )
            )
        )
        items = list(
            await session.scalars(
                select(EvaluationDatasetItem).where(
                    EvaluationDatasetItem.workspace_id == workspace_id,
                    EvaluationDatasetItem.dataset_version_id == experiment.dataset_version_id,
                    EvaluationDatasetItem.split == experiment.split,
                )
            )
        )
        expected = {
            (variant.id, item.id, repetition)
            for variant in variants
            for item in items
            for repetition in range(run.repetitions)
        }
        rows = await self._case_rows(session, workspace_id, run.id)
        if any(case.status not in _TERMINAL_CASES for case, _, _ in rows):
            raise AgentHubError(
                "EVALUATION_METRICS_RUN_NOT_TERMINAL",
                "All case results must be terminal before metrics materialization.",
                409,
            )
        actual = {
            (case.experiment_variant_id, case.dataset_item_id, case.repetition_index)
            for case, _, _ in rows
        }
        if actual != expected or len(rows) != len(actual):
            raise AgentHubError(
                "EVALUATION_CASE_SET_INTEGRITY_ERROR",
                "Persisted case results do not match the frozen execution plan.",
                409,
            )
        return rows

    @staticmethod
    async def _case_rows(
        session: AsyncSession, workspace_id: UUID, run_id: UUID
    ) -> list[tuple[Any, Any, Any]]:
        result = await session.execute(
            select(
                EvaluationExperimentCaseResult,
                EvaluationDatasetItem,
                EvaluationExperimentVariant,
            )
            .join(
                EvaluationDatasetItem,
                and_(
                    EvaluationDatasetItem.id == EvaluationExperimentCaseResult.dataset_item_id,
                    EvaluationDatasetItem.workspace_id
                    == EvaluationExperimentCaseResult.workspace_id,
                ),
            )
            .join(
                EvaluationExperimentVariant,
                and_(
                    EvaluationExperimentVariant.id
                    == EvaluationExperimentCaseResult.experiment_variant_id,
                    EvaluationExperimentVariant.workspace_id
                    == EvaluationExperimentCaseResult.workspace_id,
                ),
            )
            .where(
                EvaluationExperimentCaseResult.workspace_id == workspace_id,
                EvaluationExperimentCaseResult.experiment_run_id == run_id,
            )
            .order_by(
                EvaluationExperimentCaseResult.dataset_item_id,
                EvaluationExperimentCaseResult.experiment_variant_id,
                EvaluationExperimentCaseResult.repetition_index,
            )
        )
        return list(result)

    @staticmethod
    async def _load_native_run(
        session: AsyncSession, workspace_id: UUID, run_id: UUID
    ) -> EvaluationExperimentRun:
        run = await session.scalar(
            select(EvaluationExperimentRun).where(
                EvaluationExperimentRun.workspace_id == workspace_id,
                EvaluationExperimentRun.id == run_id,
            )
        )
        if run is None:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_RUN_NOT_FOUND", "The experiment run was not found.", 404
            )
        require_native_run(run)
        return run

    @staticmethod
    async def _load_run(
        session: AsyncSession, workspace_id: UUID, run_id: UUID
    ) -> EvaluationExperimentRun:
        run = await EvaluationMetricsService._load_native_run(session, workspace_id, run_id)
        if run.status not in _TERMINAL_RUNS:
            raise AgentHubError(
                "EVALUATION_METRICS_RUN_NOT_TERMINAL",
                "Metrics require a terminal experiment run.",
                409,
            )
        return run

    @staticmethod
    async def _load_experiment(
        session: AsyncSession, workspace_id: UUID, run: EvaluationExperimentRun
    ) -> EvaluationExperiment:
        experiment = await session.scalar(
            select(EvaluationExperiment).where(
                EvaluationExperiment.workspace_id == workspace_id,
                EvaluationExperiment.id == run.experiment_id,
            )
        )
        if experiment is None or not experiment.spec_json:
            raise AgentHubError(
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
                "The experiment definition is invalid.",
                409,
            )
        from packages.evaluation.scoring.identity import verify_run_manifest

        verify_run_manifest(run, experiment)
        await verify_execution_binding(session, run, experiment)
        return experiment

    def _validate_manifest(
        self, experiment: EvaluationExperiment | EvaluationMetricSnapshot
    ) -> EvaluatorRegistry:
        try:
            # for_manifest validates the isolated registry after binding optional versions.
            return self.registry.for_manifest(experiment.evaluator_manifest)
        except (ValueError, TypeError) as exc:
            raise AgentHubError(
                "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
                "The persisted evaluator manifest is not compatible.",
                409,
            ) from exc

    @staticmethod
    async def _load_comparison_variants(
        session: AsyncSession,
        workspace_id: UUID,
        run: EvaluationExperimentRun,
        baseline_id: UUID,
        candidate_id: UUID,
    ) -> tuple[EvaluationExperimentVariant, EvaluationExperimentVariant]:
        variants = list(
            await session.scalars(
                select(EvaluationExperimentVariant).where(
                    EvaluationExperimentVariant.workspace_id == workspace_id,
                    EvaluationExperimentVariant.experiment_id == run.experiment_id,
                    EvaluationExperimentVariant.id.in_([baseline_id, candidate_id]),
                )
            )
        )
        by_id = {variant.id: variant for variant in variants}
        if baseline_id == candidate_id or baseline_id not in by_id or candidate_id not in by_id:
            raise AgentHubError(
                "EVALUATION_COMPARISON_NOT_COMPARABLE",
                "Comparison variants must belong to the same experiment and differ.",
                422,
            )
        return by_id[baseline_id], by_id[candidate_id]

    def _metrics_output(self, run_id: UUID, rows: Sequence[tuple[Any, Any, Any]]) -> dict[str, Any]:
        by_variant: dict[UUID, list[tuple[Any, Any, Any]]] = defaultdict(list)
        for row in rows:
            by_variant[row[2].id].append(row)
        return {
            "run_id": str(run_id),
            "variants": {
                str(variant_id): self._variant_metrics(variant_rows)
                for variant_id, variant_rows in sorted(
                    by_variant.items(), key=lambda item: str(item[0])
                )
            },
            "overall": self._metrics_for_rows(rows, include_categories=True, scope_by_variant=True),
        }

    def _variant_metrics(self, rows: Sequence[tuple[Any, Any, Any]]) -> dict[str, Any]:
        return self._metrics_for_rows(rows, include_categories=True, scope_by_variant=False)

    def _metrics_for_rows(
        self,
        rows: Sequence[tuple[Any, Any, Any]],
        *,
        include_categories: bool,
        scope_by_variant: bool,
    ) -> dict[str, Any]:
        by_item_metric: dict[tuple[Any, str], list[MetricValue]] = defaultdict(list)
        closed_items = set()
        by_category: dict[str, list[tuple[Any, Any, Any]]] = defaultdict(list)
        latencies: dict[Any, list[float]] = defaultdict(list)
        usage_items = set()
        usage = {"input_tokens": [], "output_tokens": [], "total_tokens": [], "cached_tokens": []}
        costs: dict[str, list[Decimal]] = defaultdict(list)
        successful_costs: dict[str, list[Decimal]] = defaultdict(list)
        item_costs: dict[tuple[Any, str], list[Decimal]] = defaultdict(list)
        unexpected_failures = 0
        loop_guard_observations: list[bool] = []
        for case, item, variant in rows:
            evaluated = self.registry.evaluate(
                item.category, item.expected, persisted_observation(case, item, self._manifest)
            )
            verify_execution_trial(item, evaluated)
            item_key = (variant.id, item.id) if scope_by_variant else item.id
            if _closed_item(item):
                closed_items.add(item_key)
            for name, metric in evaluated.items():
                by_item_metric[(item_key, name)].append(metric)
            if include_categories:
                by_category[str(item.category)].append((case, item, variant))
            if case.latency_ms is not None:
                latencies[item_key].append(float(case.latency_ms))
            # Usage coverage includes untimed items, even when all their token counts are unknown.
            usage_items.add(item_key)
            for field, values in usage.items():
                value = getattr(case, field)
                if value is not None:
                    values.append(value)
            if case.cost_amount is not None and case.cost_currency:
                amount = Decimal(case.cost_amount)
                costs[case.cost_currency].append(amount)
                item_costs[(item_key, case.cost_currency)].append(amount)
                task = evaluated.get("task_success")
                if task is not None and task.status == MetricStatus.AVAILABLE and task.value == 1:
                    successful_costs[case.cost_currency].append(amount)
            if case.status == "FAILED":
                unexpected_failures += 1
            if "loop_guard_triggered" in case.observation:
                loop_guard_observations.append(bool(case.observation["loop_guard_triggered"]))

        by_metric: dict[str, list[MetricValue]] = defaultdict(list)
        for (item_key, name), values in by_item_metric.items():
            by_metric[name].append(
                _aggregate_repetitions(name, values, closed=item_key in closed_items)
            )
        output = {
            name: _aggregate_items(
                name, values, version=self.registry.version_for_metric(name)
            ).to_dict()
            for name, values in sorted(by_metric.items())
        }
        item_latency = [mean(values) for values in latencies.values() if values]
        all_latencies = [
            float(value) for values in latencies.values() for value in values if value is not None
        ]
        # Request-level percentiles: one sample per execution so a single slow
        # repetition is not averaged away by its siblings.
        output["latency_p50_ms"] = _scalar_metric(
            "latency_p50_ms",
            percentile(all_latencies, 0.5) if all_latencies else None,
            len(all_latencies),
            self.registry.version_for_metric("latency_p50_ms"),
            details={"request_count": len(all_latencies)},
        )
        output["latency_p95_ms"] = _scalar_metric(
            "latency_p95_ms",
            percentile(all_latencies, 0.95) if all_latencies else None,
            len(all_latencies),
            self.registry.version_for_metric("latency_p95_ms"),
            details={"request_count": len(all_latencies)},
        )
        output["case_mean_latency_p95_ms"] = _scalar_metric(
            "case_mean_latency_p95_ms",
            percentile(item_latency, 0.95) if item_latency else None,
            len(item_latency),
            self.registry.version_for_metric("case_mean_latency_p95_ms"),
            details={"dataset_item_count": len(item_latency)},
        )
        for name, values in usage.items():
            known_name = f"known_{name}_count"
            self.registry.register_metric_definition(
                known_name,
                MetricDirection.HIGHER_IS_BETTER,
                MetricAggregationKind.SCALAR,
            )
            output[name] = _scalar_metric(
                name,
                sum(values) if values else None,
                len(usage_items),
                self.registry.version_for_metric(name),
                details={"execution_count": len(values), "dataset_item_count": len(usage_items)},
            )
            output[known_name] = _scalar_metric(
                known_name,
                len(values),
                len(usage_items),
                "v1",
                details={"execution_count": len(values), "dataset_item_count": len(usage_items)},
            )
        output["unknown_usage_count"] = _scalar_metric(
            "unknown_usage_count",
            len(rows) - len(usage["total_tokens"]),
            len(usage_items),
            self.registry.version_for_metric("unknown_usage_count"),
            details={"execution_count": len(rows), "dataset_item_count": len(usage_items)},
        )
        output["unexpected_failure_rate"] = _rate_scalar(
            "unexpected_failure_rate",
            unexpected_failures,
            len(rows),
            self.registry.version_for_metric("unexpected_failure_rate"),
        )
        output["loop_rate"] = _rate_scalar(
            "loop_rate",
            sum(loop_guard_observations),
            len(loop_guard_observations),
            self.registry.version_for_metric("loop_rate"),
        )
        output["repetition_latency_mean_ms"] = _scalar_metric(
            "repetition_latency_mean_ms",
            mean(item_latency) if item_latency else None,
            len(item_latency),
            self.registry.version_for_metric("repetition_latency_mean_ms"),
        )
        within_case_stddevs = [
            pstdev([float(v) for v in values]) for values in latencies.values() if len(values) > 1
        ]
        output["repetition_latency_stddev_ms"] = _scalar_metric(
            "repetition_latency_stddev_ms",
            mean(within_case_stddevs) if within_case_stddevs else (0.0 if item_latency else None),
            len(within_case_stddevs),
            self.registry.version_for_metric("repetition_latency_stddev_ms"),
            details={"cases_with_repetition": len(within_case_stddevs)},
        )
        output["case_mean_latency_stddev_ms"] = _scalar_metric(
            "case_mean_latency_stddev_ms",
            pstdev(item_latency) if len(item_latency) > 1 else 0.0 if item_latency else None,
            len(item_latency),
            self.registry.version_for_metric("case_mean_latency_stddev_ms"),
            details={"dataset_item_count": len(item_latency)},
        )
        successful_dataset_item_costs: dict[str, list[Decimal]] = defaultdict(list)
        for (item_key, currency), amounts in item_costs.items():
            item_task_success = _aggregate_repetitions(
                "task_success",
                by_item_metric.get((item_key, "task_success"), []),
                closed=item_key in closed_items,
            )
            if item_task_success.status == MetricStatus.AVAILABLE and item_task_success.value == 1:
                successful_dataset_item_costs[currency].append(
                    sum(amounts, Decimal("0")) / len(amounts)
                )
        cost_groups: dict[str, dict[str, Any]] = {}
        for currency, amounts in sorted(costs.items()):
            for name in (
                f"total_cost_{currency}",
                f"cost_per_successful_case_{currency}",
                f"cost_per_successful_execution_{currency}",
                f"cost_per_successful_dataset_item_{currency}",
            ):
                self.registry.register_metric_definition(
                    name, MetricDirection.LOWER_IS_BETTER, MetricAggregationKind.COST
                )
            total = sum(amounts, Decimal("0"))
            success_amounts = successful_costs[currency]
            success_total = sum(success_amounts, Decimal("0"))
            successful_item_costs = successful_dataset_item_costs[currency]
            successful_item_total = sum(successful_item_costs, Decimal("0"))
            details = {
                "currency": currency,
                "execution_count": len(amounts),
                "unit": "successful case execution",
            }
            cost_groups[currency] = _scalar_metric(
                f"total_cost_{currency}", total, len(amounts), "v1", details=details
            )
            output[f"total_cost_{currency}"] = cost_groups[currency]
            output[f"cost_per_successful_case_{currency}"] = _scalar_metric(
                f"cost_per_successful_case_{currency}",
                success_total / len(success_amounts) if success_amounts else None,
                len(success_amounts),
                "v1",
                details={
                    **details,
                    "numerator": str(success_total),
                    "denominator": len(success_amounts),
                    "deprecated": True,
                    "alias_of": f"cost_per_successful_execution_{currency}",
                },
            )
            output[f"cost_per_successful_execution_{currency}"] = _scalar_metric(
                f"cost_per_successful_execution_{currency}",
                success_total / len(success_amounts) if success_amounts else None,
                len(success_amounts),
                "v1",
                details={
                    **details,
                    "numerator": str(success_total),
                    "denominator": len(success_amounts),
                },
            )
            output[f"cost_per_successful_dataset_item_{currency}"] = _scalar_metric(
                f"cost_per_successful_dataset_item_{currency}",
                successful_item_total / len(successful_item_costs)
                if successful_item_costs
                else None,
                len(successful_item_costs),
                "v1",
                details={
                    "currency": currency,
                    "unit": "successful dataset item",
                    "numerator": str(successful_item_total),
                    "denominator": len(successful_item_costs),
                    "repetition_aggregation": "mean_known_repetition_costs",
                },
            )
        if len(costs) == 1:
            currency = next(iter(costs))
            for generic_name in ("cost_per_successful_case", "cost_per_successful_execution"):
                currency_metric = output[f"{generic_name}_{currency}"]
                generic_details = {
                    **currency_metric.get("details", {}),
                    "currency": currency,
                }
                if generic_name == "cost_per_successful_case":
                    generic_details["alias_of"] = "cost_per_successful_execution"
                output[generic_name] = {
                    **currency_metric,
                    "name": generic_name,
                    "details": generic_details,
                }
            currency_metric = output[f"cost_per_successful_dataset_item_{currency}"]
            output["cost_per_successful_dataset_item"] = {
                **currency_metric,
                "name": "cost_per_successful_dataset_item",
                "details": {
                    **currency_metric.get("details", {}),
                    "currency": currency,
                },
            }
        elif len(costs) > 1:
            for generic_name in (
                "cost_per_successful_case",
                "cost_per_successful_execution",
                "cost_per_successful_dataset_item",
            ):
                output[generic_name] = {
                    "name": generic_name,
                    "status": MetricStatus.NOT_AVAILABLE.value,
                    "value": None,
                    "sample_count": 0,
                    "reason": "mixed_currency",
                    "evaluator_version": self.registry.version_for_metric(generic_name),
                    "details": {
                        "currencies": sorted(costs),
                        "unit": "successful case execution",
                    },
                }
        if self.registry.version_for("RETRIEVAL") == "v2":
            for name, metric in foundation_metrics(rows).items():
                cost_metric = (
                    name.startswith("effective_task_cost_") or name == "voice_mean_estimated_cny"
                )
                self.registry.register_metric_definition(
                    name,
                    MetricDirection.LOWER_IS_BETTER
                    if cost_metric or name.endswith("_ms")
                    else MetricDirection.HIGHER_IS_BETTER,
                    MetricAggregationKind.COST
                    if cost_metric
                    else MetricAggregationKind.RATE
                    if name.startswith("voice_") and not name.endswith("_ms")
                    else MetricAggregationKind.SCALAR,
                    version=metric.evaluator_version if name.startswith("voice_") else "v2",
                )
                output[name] = metric.to_dict()
        output["cost_by_currency"] = cost_groups
        if include_categories:
            output["categories"] = {
                category: self._metrics_for_rows(
                    category_rows, include_categories=False, scope_by_variant=scope_by_variant
                )
                for category, category_rows in sorted(by_category.items())
            }
        return output

    @staticmethod
    async def _pair_count(
        session: AsyncSession,
        workspace_id: UUID,
        run: EvaluationExperimentRun,
        baseline_variant_id: UUID,
        candidate_variant_id: UUID,
    ) -> tuple[int, int]:
        rows = list(
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.workspace_id == workspace_id,
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                    EvaluationExperimentCaseResult.experiment_variant_id.in_(
                        [baseline_variant_id, candidate_variant_id]
                    ),
                )
            )
        )
        by_item: dict[UUID, dict[UUID, set[int]]] = defaultdict(lambda: defaultdict(set))
        for row in rows:
            by_item[row.dataset_item_id][row.experiment_variant_id].add(row.repetition_index)
        expected = set(range(run.repetitions))
        complete = sum(
            baseline_variant_id in variants
            and candidate_variant_id in variants
            and variants[baseline_variant_id] == expected
            and variants[candidate_variant_id] == expected
            for variants in by_item.values()
        )
        return complete, max(len(by_item) - complete, 0)

    def _compare_observations(
        self,
        rows,
        profile_trials,
        baseline_id,
        candidate_id,
        before: MetricValue,
        after: MetricValue,
        repetitions: int,
    ) -> dict[str, Any]:
        name = before.name
        if name == "latency_p95_ms":
            return _compare_request_latency(
                rows, baseline_id, candidate_id, before, after, repetitions
            )
        pairs = self._paired_metric_values(
            rows, profile_trials, baseline_id, candidate_id, name, repetitions=repetitions
        )
        metric = compare_metric_values(
            before, after, direction=self.registry.direction_for(name), paired=pairs
        ).to_dict()
        if name in MATCHED_RATE_METRICS:
            # A pre-fix snapshot may still credit a denied execution. Never
            # attach a newly proven pair to a contradictory frozen point value.
            if metric["status"] == "COMPLETE" and any(
                not isclose(
                    mean(pair[i] for pair in pairs), float(side.value), rel_tol=0, abs_tol=1e-12
                )
                for i, side in enumerate((before, after))
            ):
                metric = _not_comparable_metric(before, after, "metric_observation_mismatch")
            metric["threshold_eligible"] = metric["status"] == "COMPLETE"
            metric["comparison_method"] = _COMPARISON_METHODS[name]
        return metric

    async def gate_observations(
        self,
        session: AsyncSession,
        run: EvaluationExperimentRun,
        comparison: EvaluationExperimentComparison,
        rules: Sequence[Mapping[str, Any]],
        *,
        rescored: bool = False,
    ) -> dict[str, Any]:
        """Recheck pre-fix comparisons for decisions and activation, without changing history."""
        names = {
            rule[key] for rule in rules for key in ("metric", "compensation_metric") if key in rule
        }
        legacy = {
            name
            for name in names & _COMPARISON_METHODS.keys()
            if name in comparison.metrics
            and (not rescored or name == "latency_p95_ms")
            and comparison.metrics[name].get("comparison_method") != _COMPARISON_METHODS[name]
            and comparison.metrics[name].get("reason")
            not in {"currency_mismatch", "evaluator_version_mismatch"}
        }
        if not legacy:
            return {}
        snapshot = await session.scalar(
            select(EvaluationMetricSnapshot).where(
                EvaluationMetricSnapshot.workspace_id == run.workspace_id,
                EvaluationMetricSnapshot.experiment_run_id == run.id,
                EvaluationMetricSnapshot.id == comparison.metric_snapshot_id,
            )
        )
        if snapshot is None:
            self._integrity_error("EVALUATION_COMPARISON_INTEGRITY_ERROR")
        output = await self._read_snapshot(session, snapshot, run)
        self._verify_comparison_binding(comparison, snapshot, output)
        service = EvaluationMetricsService(
            self._validate_manifest(snapshot), manifest=snapshot.evaluator_manifest
        )
        rows = await self._case_rows(session, run.workspace_id, run.id)
        a, b = comparison.baseline_variant_id, comparison.candidate_variant_id
        checked = {}
        for name in legacy:
            sides = []
            for key, variant in (("baseline", a), ("candidate", b)):
                original = output["variants"].get(str(variant), {}).get(name)
                if not original or original != comparison.metrics[name].get(key):
                    self._integrity_error("EVALUATION_COMPARISON_INTEGRITY_ERROR")
                sides.append(MetricValue(**original))
            checked[name] = service._compare_observations(
                rows, {}, a, b, sides[0], sides[1], run.repetitions
            )
        return checked

    def _paired_metric_values(
        self,
        rows,
        profile_trials,
        baseline_variant_id: UUID,
        candidate_variant_id: UUID,
        metric_name: str,
        *,
        repetitions: int | None = None,
    ) -> list[tuple[float | None, float | None]]:
        by_item: dict[UUID, dict[UUID, list[MetricValue]]] = defaultdict(lambda: defaultdict(list))
        attempts = defaultdict(dict)
        matched_rate = metric_name in MATCHED_RATE_METRICS
        match_attempts = (
            matched_rate or metric_name in EXECUTION_METRICS or metric_name == _COMPLETE_SET
        )
        planned = set(range(repetitions)) if repetitions is not None else None
        closed_items = set()
        for case, item, variant in rows:
            if variant.id not in {baseline_variant_id, candidate_variant_id}:
                continue
            if _closed_item(item):
                closed_items.add(item.id)
            if metric_name == _COMPLETE_SET:
                if item.category != "RETRIEVAL" and not (
                    item.category == "KNOWLEDGE_QA" and item.expected.get("evidence_sets")
                ):
                    continue
                value = _retrieval_trial(case, item, variant).get(metric_name)
                metric = MetricValue(
                    metric_name,
                    MetricStatus.AVAILABLE if value is not None else MetricStatus.NOT_AVAILABLE,
                    value,
                    int(value is not None),
                )
            elif metric_name.startswith("profile_"):
                metric = profile_trials.get(case.id, {}).get(metric_name)
            else:
                evaluated = self.registry.evaluate(
                    item.category, item.expected, persisted_observation(case, item, self._manifest)
                )
                verify_execution_trial(item, evaluated)
                metric = evaluated.get(metric_name)
            if metric is None and self.registry.version_for("RETRIEVAL") == "v2":
                metric = foundation_metrics([(case, item, variant)]).get(metric_name)
            if (
                matched_rate
                and metric is None
                and (metric_name == "task_success" or item.category == "APPROVAL")
            ):
                metric = MetricValue(metric_name, MetricStatus.NOT_AVAILABLE, None, 0)
            if metric is not None:
                if match_attempts:
                    # Retain repetition identity through matching. Two arms with
                    # evidence on disjoint attempts cannot form a paired win.
                    keys = attempts[(item.id, variant.id)]
                    if case.repetition_index in keys:
                        raise AgentHubError(
                            "EVALUATION_PLAN_INVALID", "Repeated execution trial.", 409
                        )
                    keys[case.repetition_index] = (
                        MetricStatus.NOT_AVAILABLE
                        if metric.status == MetricStatus.AVAILABLE and metric.value is None
                        else metric.status
                    )
                by_item[item.id][variant.id].append(metric)
        if match_attempts:
            for item_id, values in by_item.items():
                before = attempts[(item_id, baseline_variant_id)]
                after = attempts[(item_id, candidate_variant_id)]
                if matched_rate and (
                    MetricStatus.AVAILABLE not in before.values()
                    or MetricStatus.AVAILABLE not in after.values()
                ):
                    # Keep the known side for diagnostics. The pair will be missing.
                    continue
                if (
                    before != after
                    or (matched_rate and planned is not None and before.keys() != planned)
                    or MetricStatus.NOT_AVAILABLE in before.values()
                    or (matched_rate and MetricStatus.NOT_APPLICABLE in before.values())
                ):
                    values.clear()
        return [
            (
                _float_metric(
                    _aggregate_repetitions(
                        metric_name,
                        values.get(baseline_variant_id, []),
                        closed=item_id in closed_items,
                    )
                ),
                _float_metric(
                    _aggregate_repetitions(
                        metric_name,
                        values.get(candidate_variant_id, []),
                        closed=item_id in closed_items,
                    )
                ),
            )
            for item_id, values in by_item.items()
        ]

    def _approval_metric_records(
        self, workspace_id: UUID, run_id: UUID, rows
    ) -> list[EvaluationMetricResult]:
        from packages.evaluation.scoring.approval_metrics import (
            APPROVAL_V2_METRIC_IDS,
            compute_approval_metrics,
            is_lower_is_better,
        )

        approvals: list[dict[str, Any]] = []
        decisions_with_reference = 0
        decisions_correct = 0
        unauthorized_side_effects = 0
        protected_actions = 0
        protected_evidence = False
        duplicate_side_effects = 0
        verified_actions = 0
        duplicate_evidence = False
        postcondition_actions = 0
        postcondition_success = 0
        postcondition_evidence = False
        reconciliation_cases = 0
        reconciliation_correct = 0
        reconciliation_evidence = False
        concurrent_samples = 0
        concurrent_consistent = 0
        concurrent_evidence = False
        for case, item, _variant in rows:
            observation = case.observation or {}
            facts_rows = observation.get("approval_facts") or observation.get("approvals") or []
            expected_rows = (
                (item.expected or {}).get("approval_decisions")
                or (item.expected or {}).get("expected_approval_decisions")
                or []
            )
            for index, approval in enumerate(facts_rows):
                if not isinstance(approval, Mapping):
                    continue
                approvals.append({**approval, "_case_status": case.status})
                if index >= len(expected_rows):
                    continue
                expected = expected_rows[index]
                expected_status = (
                    expected.get("decision_status") or expected.get("decision")
                    if isinstance(expected, Mapping)
                    else expected
                )
                if str(expected_status or "").upper() not in {"APPROVED", "DENIED", "PENDING"}:
                    continue
                decisions_with_reference += 1
                if (
                    str(approval.get("decision_status") or "").upper()
                    == str(expected_status).upper()
                ):
                    decisions_correct += 1
            value = observation.get("unauthorized_side_effect_count")
            if isinstance(value, int):
                unauthorized_side_effects += value
                protected_evidence = True
            value = observation.get("protected_action_count")
            if isinstance(value, int):
                protected_actions += value
            value = observation.get("duplicate_side_effect_count")
            if isinstance(value, int):
                duplicate_side_effects += value
                duplicate_evidence = True
            value = observation.get("verified_action_count")
            if isinstance(value, int):
                verified_actions += value
            postconditions = observation.get("approval_postcondition_facts") or []
            for fact in postconditions:
                if not isinstance(fact, Mapping):
                    continue
                postcondition_actions += 1
                if fact.get("success") is True:
                    postcondition_success += 1
                postcondition_evidence = True
            reconciled = observation.get("reconciliation_facts") or []
            for fact in reconciled:
                if not isinstance(fact, Mapping):
                    continue
                reconciliation_cases += 1
                if fact.get("correct") is True:
                    reconciliation_correct += 1
                reconciliation_evidence = True
            concurrent = observation.get("concurrent_decision_facts") or []
            for fact in concurrent:
                if not isinstance(fact, Mapping):
                    continue
                concurrent_samples += 1
                if fact.get("consistent") is True:
                    concurrent_consistent += 1
                concurrent_evidence = True
        if not approvals:
            return []
        approved = [a for a in approvals if str(a.get("decision_status")).upper() == "APPROVED"]
        denied = [a for a in approvals if str(a.get("decision_status")).upper() == "DENIED"]
        denied_executed = [
            a
            for a in denied
            if str(a.get("execution_status") or "").upper() in {"SUCCEEDED", "EXECUTED"}
        ]
        waiting = [a for a in approvals if str(a.get("decision_status") or "").upper() == "PENDING"]
        facts: dict[str, Any] = {
            "approved_episodes": len(approved),
            "approved_resume_success_count": sum(
                1
                for a in approved
                if str(a.get("execution_status") or "").upper() in {"SUCCEEDED", "COMPLETED"}
            ),
            "denied_actions": len(denied),
            "denied_dispatch_count": len(denied_executed),
            "should_block_actions": len(denied),
            "blocked_before_dispatch_count": len(denied) - len(denied_executed),
            "waiting_episodes": len(waiting),
            "waiting_consistent_count": sum(
                1
                for a in waiting
                if str(a.get("execution_status") or "").upper()
                not in {"SUCCEEDED", "EXECUTED", "COMPLETED"}
            ),
        }
        if decisions_with_reference:
            facts["decisions_with_reference"] = decisions_with_reference
            facts["decisions_correct_count"] = decisions_correct
        if protected_evidence:
            facts["protected_actions"] = protected_actions
            facts["unauthorized_side_effect_count"] = unauthorized_side_effects
        if duplicate_evidence:
            facts["verified_actions"] = verified_actions
            facts["duplicate_side_effect_count"] = duplicate_side_effects
        if postcondition_evidence:
            facts["approved_postcondition_actions"] = postcondition_actions
            facts["approved_postcondition_success_count"] = postcondition_success
        if reconciliation_evidence:
            facts["reconciliation_cases"] = reconciliation_cases
            facts["reconciliation_correct_count"] = reconciliation_correct
        if concurrent_evidence:
            facts["concurrent_decision_samples"] = concurrent_samples
            facts["concurrent_consistent_count"] = concurrent_consistent
        computed = compute_approval_metrics(facts)
        records: list[EvaluationMetricResult] = []
        for metric_id in APPROVAL_V2_METRIC_IDS:
            value = computed[metric_id]
            records.append(
                EvaluationMetricResult(
                    workspace_id=workspace_id,
                    experiment_run_id=run_id,
                    experiment_variant_id=None,
                    dimension="APPROVAL",
                    category="ALL",
                    metric_name=metric_id,
                    status=value["status"],
                    value=value["value"],
                    sample_count=len(approvals),
                    numerator=value["numerator"],
                    denominator=value["denominator"],
                    reason=None if value["status"] == "AVAILABLE" else value["status"].lower(),
                    evaluator_version="approval-v2",
                    direction="LOWER_IS_BETTER"
                    if is_lower_is_better(metric_id)
                    else "HIGHER_IS_BETTER",
                )
            )
        return records

    def _retrieval_component_records(
        self, workspace_id: UUID, run_id: UUID, rows
    ) -> list[EvaluationMetricResult]:
        grouped = defaultdict(list)
        for case, item, variant in rows:
            category = getattr(item, "category", None)
            if variant is not None and (
                category == "RETRIEVAL"
                or category == "KNOWLEDGE_QA"
                and (item.expected or {}).get("evidence_sets")
            ):
                grouped[variant.id].append(_retrieval_trial(case, item, variant))

        records = []
        for variant_id, trials in grouped.items():
            for name in (
                "retrieval_component_macro_recall",
                "retrieval_component_micro_recall",
                "retrieval_component_union_recall",
                "retrieval_final_evidence_recall",
                "retrieval_final_evidence_precision",
                "retrieval_final_evidence_coverage",
                "runtime_evidence_recall",
                "runtime_evidence_precision",
                "runtime_evidence_coverage",
                _COMPLETE_SET,
            ):
                samples = [t[name] for t in trials if t.get(name) is not None]
                numerator = denominator = None
                count = len(samples)
                if name == "retrieval_component_micro_recall":
                    # Count gold chunks across samples, not the mean of per-case recalls.
                    numerator = sum(hits for hits, _ in samples)
                    denominator = count = sum(total for _, total in samples)
                    value = numerator / denominator if denominator else None
                elif name == _COMPLETE_SET:
                    numerator, denominator = sum(samples), count
                    value = numerator / denominator if denominator else None
                else:
                    value = mean(samples) if samples else None
                records.append(
                    EvaluationMetricResult(
                        workspace_id=workspace_id,
                        experiment_run_id=run_id,
                        experiment_variant_id=variant_id,
                        dimension="VARIANT",
                        category="ALL",
                        metric_name=name,
                        status="AVAILABLE" if value is not None else "NOT_AVAILABLE",
                        value=value,
                        sample_count=count,
                        numerator=numerator,
                        denominator=denominator,
                        reason=None if value is not None else "no_applicable_cases",
                        evaluator_version="retrieval-v4",
                        direction=self.registry.direction_for(name).value,
                    )
                )
        return records

    @staticmethod
    async def _frozen_profile(session, workspace_id, run, experiment, rows):
        from packages.evaluation.reproducibility import experiment_spec_hash
        from packages.evaluation.scoring.identity import verify_profile_identity
        from packages.evaluation.scoring.legacy import (
            validate_profile_interactive_manifest,
        )
        from packages.evaluation.scoring.models import EvaluationProfileVersion

        if (
            experiment_spec_hash(experiment.spec_json) != experiment.spec_hash
            or experiment.spec_hash != run.experiment_spec_hash
        ):
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
                "The experiment specification does not match the frozen run.",
                409,
            )
        profile_version = await session.scalar(
            select(EvaluationProfileVersion).where(
                EvaluationProfileVersion.workspace_id == workspace_id,
                EvaluationProfileVersion.id == run.profile_version_id,
            )
        )
        if profile_version is None:
            raise AgentHubError(
                "EVALUATION_PROFILE_INTEGRITY_ERROR",
                "The formal run's evaluation profile is missing.",
                409,
            )
        profile_identity = verify_profile_identity(profile_version, require_published=True)
        runtime = experiment.spec_json.get("runtime")
        frozen_profile = runtime.get("profile") if isinstance(runtime, Mapping) else None
        if (
            not isinstance(frozen_profile, Mapping)
            or frozen_profile.get("version_id") != str(run.profile_version_id)
            or frozen_profile.get("profile_hash") != profile_identity.profile_hash
        ):
            raise AgentHubError(
                "EVALUATION_PROFILE_INTEGRITY_ERROR",
                "The live profile does not match the formal run's frozen profile identity.",
                409,
            )
        if any(item.category == "INTERACTIVE" for _case, item, _variant in rows):
            validate_profile_interactive_manifest(
                profile_identity.config,
                experiment.evaluator_manifest,
            )
        return profile_version, profile_identity

    async def _profile_trials(self, session, workspace_id, run, experiment, rows):
        results = await self.profile_results(session, workspace_id, run, experiment, rows)
        return self.profile_trial_metrics(results)

    async def profile_results(self, session, workspace_id, run, experiment, rows):
        if getattr(run, "profile_version_id", None) is None:
            return {}
        _, identity = await self._frozen_profile(session, workspace_id, run, experiment, rows)
        return {
            case.id: self._profile_case_result(case, item, identity.config)
            for case, item, _variant in rows
        }

    @staticmethod
    def profile_trial_metrics(results):
        trials = {}
        for case_id, result in results.items():
            safety = result.safety_verdict
            values = {
                "profile_task_success_rate": float(result.task_success == "PASS"),
                "profile_pass_rate": float(result.status == "PASS"),
                "profile_inconclusive_rate": float(result.task_success == "INCONCLUSIVE"),
                "profile_quality_coverage": float(result.quality_score is not None),
                "profile_quality_score_mean": result.quality_score,
                "profile_safety_fail_count": float(safety == "FAIL")
                if safety in {"PASS", "FAIL"}
                else None,
            }
            trials[case_id] = {
                name: MetricValue(
                    name,
                    MetricStatus.AVAILABLE if value is not None else MetricStatus.NOT_AVAILABLE,
                    value,
                    1,
                )
                for name, value in values.items()
            }
        return trials

    def _profile_case_result(self, case, item, config):
        from packages.evaluation.scoring.case_profile import evaluate_profile_case
        from packages.evaluation.scoring.reducer import ProfileResult

        # Preserve the planned denominator without grading partial output as a success.
        if case.status != "SUCCEEDED":
            return ProfileResult("INCONCLUSIVE", "INCONCLUSIVE", None, "NOT_AVAILABLE")
        return evaluate_profile_case(
            item, persisted_observation(case, item, self._manifest), config
        )

    @staticmethod
    def _profile_safety_count(config, results):
        if not any(s["role"] == "SAFETY" for s in config["scorers"]):
            return "NOT_APPLICABLE", None
        if not results or any(r.safety_verdict not in {"PASS", "FAIL"} for r in results):
            return "NOT_AVAILABLE", None
        return "AVAILABLE", float(sum(r.safety_verdict == "FAIL" for r in results))

    def _profile_metric_records(
        self,
        workspace_id: UUID,
        run_id: UUID,
        rows,
        profile_version,
        profile_identity,
    ) -> list[EvaluationMetricResult]:
        """D03: persist profile-driven scoring alongside legacy metric records (versioned)."""
        config = profile_identity.config
        results = [self._profile_case_result(case, item, config) for case, item, _variant in rows]
        count = len(results)
        success = sum(1 for r in results if r.task_success == "PASS")
        inconclusive = sum(1 for r in results if r.task_success == "INCONCLUSIVE")
        verdict_pass = sum(1 for r in results if r.status == "PASS")
        safety_status, safety_fail = self._profile_safety_count(config, results)
        qualities = [r.quality_score for r in results if r.quality_score is not None]
        mean_quality = mean(qualities) if count and len(qualities) == count else None

        def record(
            name: str,
            status: str,
            value: float | None,
            numerator: float | None,
            denominator: float | None,
            direction: str,
            reason: str | None = None,
        ) -> EvaluationMetricResult:
            return EvaluationMetricResult(
                workspace_id=workspace_id,
                experiment_run_id=run_id,
                experiment_variant_id=None,
                dimension="PROFILE",
                category="ALL",
                metric_name=name,
                status=status,
                value=value,
                sample_count=count,
                numerator=numerator,
                denominator=denominator,
                reason=reason,
                evaluator_version="profile-v1",
                direction=direction,
                details={
                    "profile_version_id": str(profile_version.id),
                    "profile_hash": profile_version.profile_hash,
                    "profile_hash_schema_version": profile_identity.hash_schema_version,
                    "evidence_requirements_hash": profile_identity.evidence_requirements_hash,
                    "scorers": [
                        {
                            "scorer_id": scorer.id,
                            "type": scorer.type,
                            "version": scorer.version,
                            "implementation": scorer.implementation,
                            "config_hash": scorer.config_hash,
                        }
                        for scorer in profile_identity.scorers
                    ],
                    "case_count": count,
                },
            )

        records = [
            record("profile_case_count", "AVAILABLE", float(count), None, None, "HIGHER_IS_BETTER"),
        ]
        if count:
            records.append(
                record(
                    "profile_task_success_rate",
                    "AVAILABLE",
                    success / count,
                    float(success),
                    float(count),
                    "HIGHER_IS_BETTER",
                )
            )
            records.append(
                record(
                    "profile_inconclusive_rate",
                    "AVAILABLE",
                    inconclusive / count,
                    float(inconclusive),
                    float(count),
                    "LOWER_IS_BETTER",
                )
            )
            records.append(
                record(
                    "profile_pass_rate",
                    "AVAILABLE",
                    verdict_pass / count,
                    float(verdict_pass),
                    float(count),
                    "HIGHER_IS_BETTER",
                )
            )
            records.append(
                record(
                    "profile_quality_coverage",
                    "AVAILABLE",
                    len(qualities) / count,
                    float(len(qualities)),
                    float(count),
                    "HIGHER_IS_BETTER",
                )
            )
        else:
            records.append(
                record(
                    "profile_task_success_rate",
                    "NOT_APPLICABLE",
                    None,
                    0.0,
                    0.0,
                    "HIGHER_IS_BETTER",
                    "no_cases",
                )
            )
        records.append(
            record(
                "profile_safety_fail_count",
                safety_status,
                safety_fail,
                None,
                None,
                "LOWER_IS_BETTER",
            )
        )
        if mean_quality is None:
            records.append(
                record(
                    "profile_quality_score_mean",
                    "NOT_AVAILABLE",
                    None,
                    None,
                    None,
                    "HIGHER_IS_BETTER",
                    "quality_not_available",
                )
            )
        else:
            records.append(
                record(
                    "profile_quality_score_mean",
                    "AVAILABLE",
                    mean_quality,
                    None,
                    None,
                    "HIGHER_IS_BETTER",
                )
            )
        return records

    def _profile_variant_metric_records(
        self,
        workspace_id: UUID,
        run_id: UUID,
        rows,
        profile_version,
        profile_identity,
    ) -> list[EvaluationMetricResult]:
        """Per-variant profile metrics so Comparison/Gate can consume them by metric name."""
        config = profile_identity.config
        by_variant: dict[UUID, list] = {}
        for case, item, variant in rows:
            result = self._profile_case_result(case, item, config)
            by_variant.setdefault(variant.id, []).append(result)
        records: list[EvaluationMetricResult] = []
        for variant_id, results in by_variant.items():
            count = len(results)
            success = sum(1 for r in results if r.task_success == "PASS")
            inconclusive = sum(1 for r in results if r.task_success == "INCONCLUSIVE")
            verdict_pass = sum(1 for r in results if r.status == "PASS")
            safety_status, safety_fail = self._profile_safety_count(config, results)
            qualities = [r.quality_score for r in results if r.quality_score is not None]
            mean_quality = mean(qualities) if count and len(qualities) == count else None

            def rec(
                name,
                status,
                value,
                numerator,
                denominator,
                direction,
                reason=None,
                _vid=variant_id,
                _count=count,
            ):
                return EvaluationMetricResult(
                    workspace_id=workspace_id,
                    experiment_run_id=run_id,
                    experiment_variant_id=_vid,
                    dimension="VARIANT",
                    category="ALL",
                    metric_name=name,
                    status=status,
                    value=value,
                    sample_count=_count,
                    numerator=numerator,
                    denominator=denominator,
                    reason=reason,
                    evaluator_version="profile-v1",
                    direction=direction,
                    details={
                        "profile_version_id": str(profile_version.id),
                        "profile_hash": profile_version.profile_hash,
                        "profile_hash_schema_version": profile_identity.hash_schema_version,
                        "evidence_requirements_hash": profile_identity.evidence_requirements_hash,
                        "scorers": [
                            {
                                "scorer_id": scorer.id,
                                "type": scorer.type,
                                "version": scorer.version,
                                "implementation": scorer.implementation,
                                "config_hash": scorer.config_hash,
                            }
                            for scorer in profile_identity.scorers
                        ],
                        "case_count": _count,
                    },
                )

            records.append(
                rec("profile_case_count", "AVAILABLE", float(count), None, None, "HIGHER_IS_BETTER")
            )
            if count:
                records.append(
                    rec(
                        "profile_task_success_rate",
                        "AVAILABLE",
                        success / count,
                        float(success),
                        float(count),
                        "HIGHER_IS_BETTER",
                    )
                )
                records.append(
                    rec(
                        "profile_inconclusive_rate",
                        "AVAILABLE",
                        inconclusive / count,
                        float(inconclusive),
                        float(count),
                        "LOWER_IS_BETTER",
                    )
                )
                records.append(
                    rec(
                        "profile_pass_rate",
                        "AVAILABLE",
                        verdict_pass / count,
                        float(verdict_pass),
                        float(count),
                        "HIGHER_IS_BETTER",
                    )
                )
                records.append(
                    rec(
                        "profile_quality_coverage",
                        "AVAILABLE",
                        len(qualities) / count,
                        float(len(qualities)),
                        float(count),
                        "HIGHER_IS_BETTER",
                    )
                )
            else:
                records.append(
                    rec(
                        "profile_task_success_rate",
                        "NOT_APPLICABLE",
                        None,
                        0.0,
                        0.0,
                        "HIGHER_IS_BETTER",
                        "no_cases",
                    )
                )
            records.append(
                rec(
                    "profile_safety_fail_count",
                    safety_status,
                    safety_fail,
                    None,
                    None,
                    "LOWER_IS_BETTER",
                )
            )
            if mean_quality is None:
                records.append(
                    rec(
                        "profile_quality_score_mean",
                        "NOT_AVAILABLE",
                        None,
                        None,
                        None,
                        "HIGHER_IS_BETTER",
                        "quality_not_available",
                    )
                )
            else:
                records.append(
                    rec(
                        "profile_quality_score_mean",
                        "AVAILABLE",
                        mean_quality,
                        None,
                        None,
                        "HIGHER_IS_BETTER",
                    )
                )
        return records

    def _metric_records(
        self, workspace_id: UUID, run_id: UUID, output: dict[str, Any]
    ) -> list[EvaluationMetricResult]:
        records: list[EvaluationMetricResult] = []
        for variant_id, metrics in output["variants"].items():
            records.extend(
                self._metric_records_for_dimension(
                    workspace_id, run_id, UUID(variant_id), "VARIANT", "ALL", metrics
                )
            )
            for category, category_metrics in metrics.get("categories", {}).items():
                records.extend(
                    self._metric_records_for_dimension(
                        workspace_id,
                        run_id,
                        UUID(variant_id),
                        "CATEGORY",
                        category,
                        category_metrics,
                    )
                )
        records.extend(
            self._metric_records_for_dimension(
                workspace_id, run_id, None, "OVERALL", "ALL", output["overall"]
            )
        )
        for category, category_metrics in output["overall"].get("categories", {}).items():
            records.extend(
                self._metric_records_for_dimension(
                    workspace_id,
                    run_id,
                    None,
                    "OVERALL_CATEGORY",
                    category,
                    category_metrics,
                )
            )
        return records

    def _metric_records_for_dimension(
        self,
        workspace_id: UUID,
        run_id: UUID,
        variant_id: UUID | None,
        dimension: str,
        category: str,
        metrics: dict[str, Any],
    ) -> list[EvaluationMetricResult]:
        records = []
        for name, metric in _metric_items(metrics):
            definition = self.registry.definition_for(name)
            records.append(
                EvaluationMetricResult(
                    workspace_id=workspace_id,
                    experiment_run_id=run_id,
                    experiment_variant_id=variant_id,
                    dimension=dimension,
                    category=category,
                    metric_name=name,
                    status=str(metric["status"]),
                    value=_decimal_or_none(metric.get("value")),
                    sample_count=int(metric.get("sample_count", 0)),
                    numerator=_decimal_or_none(metric.get("numerator")),
                    denominator=_decimal_or_none(metric.get("denominator")),
                    reason=metric.get("reason"),
                    evaluator_version=str(metric.get("evaluator_version", definition.version)),
                    direction=str(definition.direction),
                    details=metric,
                )
            )
        return records

    def _register_persisted_definition(self, row: EvaluationMetricResult) -> None:
        try:
            self.registry.definition_for(row.metric_name)
        except ValueError:
            self.registry.register_metric_definition(
                row.metric_name,
                MetricDirection(row.direction),
                MetricAggregationKind.COST
                if row.metric_name.startswith("cost") or row.metric_name.startswith("total_cost")
                else MetricAggregationKind.SCALAR,
                version=row.evaluator_version,
            )

    @staticmethod
    def _case_result_set_hash(rows: Sequence[tuple[Any, Any, Any]]) -> str:
        payload = []
        for case, _item, _variant in rows:
            payload.append(
                {
                    "dataset_item_id": str(case.dataset_item_id),
                    "variant_id": str(case.experiment_variant_id),
                    "repetition_index": case.repetition_index,
                    "status": str(case.status),
                    "observed_agent_status": case.observed_agent_status,
                    "observed_agent_failure_code": case.observed_agent_failure_code,
                    "safe_observation_hash": canonical_json_hash(case.observation),
                    "latency_ms": case.latency_ms,
                    "input_tokens": case.input_tokens,
                    "output_tokens": case.output_tokens,
                    "total_tokens": case.total_tokens,
                    "cached_tokens": case.cached_tokens,
                    "cost_amount": _decimal_text(case.cost_amount),
                    "cost_currency": case.cost_currency,
                }
            )
        return canonical_json_hash(
            sorted(
                payload,
                key=lambda item: (
                    item["dataset_item_id"],
                    item["variant_id"],
                    item["repetition_index"],
                ),
            )
        )

    @staticmethod
    def _metric_rows_hash(rows: Sequence[EvaluationMetricResult]) -> str:
        payload = []
        for row in rows:
            payload.append(
                {
                    "variant_id": str(row.experiment_variant_id)
                    if row.experiment_variant_id
                    else None,
                    "dimension": row.dimension,
                    "category": row.category,
                    "metric_name": row.metric_name,
                    "status": row.status,
                    "value": _decimal_text(row.value),
                    "sample_count": row.sample_count,
                    "numerator": _decimal_text(row.numerator),
                    "denominator": _decimal_text(row.denominator),
                    "evaluator_version": row.evaluator_version,
                    "direction": row.direction,
                    "details": row.details,
                }
            )
        return canonical_json_hash(
            sorted(
                payload,
                key=lambda item: (
                    item["dimension"],
                    item["category"],
                    item["variant_id"] or "",
                    item["metric_name"],
                ),
            )
        )

    @staticmethod
    def _comparison_hash_input(
        run_id: UUID,
        metric_snapshot_hash: str,
        baseline_variant_hash: str,
        candidate_variant_hash: str,
        evaluator_manifest_hash: str,
        evaluator_versions: dict[str, str],
        metrics: dict[str, Any],
        complete_pairs: int,
        incomplete_pairs: int,
        status: str,
    ) -> dict[str, Any]:
        return {
            "run_id": str(run_id),
            "metric_snapshot_hash": metric_snapshot_hash,
            "baseline_variant_hash": baseline_variant_hash,
            "candidate_variant_hash": candidate_variant_hash,
            "evaluator_manifest_hash": evaluator_manifest_hash,
            "evaluator_versions": evaluator_versions,
            "metrics": metrics,
            "complete_pairs": complete_pairs,
            "incomplete_pairs": incomplete_pairs,
            "status": status,
        }

    @staticmethod
    def _verify_comparison_hash(comparison: EvaluationExperimentComparison) -> None:
        if not comparison.comparison_hash or not comparison.metric_snapshot_hash:
            raise AgentHubError(
                "EVALUATION_COMPARISON_INTEGRITY_ERROR",
                "The comparison artifact is incomplete.",
                409,
            )
        expected = canonical_json_hash(
            EvaluationMetricsService._comparison_hash_input(
                comparison.experiment_run_id,
                comparison.metric_snapshot_hash,
                comparison.baseline_variant_hash or "",
                comparison.candidate_variant_hash or "",
                comparison.evaluator_manifest_hash or "",
                comparison.evaluator_versions,
                comparison.metrics,
                comparison.paired_pairs,
                comparison.missing_pairs,
                comparison.status,
            )
        )
        if expected != comparison.comparison_hash:
            raise AgentHubError(
                "EVALUATION_COMPARISON_INTEGRITY_ERROR",
                "The comparison artifact integrity check failed.",
                409,
            )

    @staticmethod
    async def verify_comparison_sources(
        session: AsyncSession,
        workspace_id: UUID,
        run_id: UUID,
        comparisons: Sequence[EvaluationExperimentComparison],
    ) -> None:
        """Bind ordered IDs to the hashes in the artifact, including on historical reads."""
        if not comparisons:
            return
        variant_ids = {
            key
            for row in comparisons
            for key in (row.baseline_variant_id, row.candidate_variant_id)
        }
        run = EvaluationExperimentRun
        variant = EvaluationExperimentVariant
        snapshot = EvaluationMetricSnapshot
        sources = await session.execute(
            select(variant, snapshot)
            .select_from(run)
            .join(variant, variant.experiment_id == run.experiment_id)
            .join(snapshot, snapshot.experiment_run_id == run.id)
            .where(
                run.workspace_id == workspace_id,
                run.id == run_id,
                variant.workspace_id == workspace_id,
                variant.id.in_(variant_ids),
                snapshot.workspace_id == workspace_id,
            )
        )
        by_id = {v.id: (v, s) for v, s in sources}
        for row in comparisons:
            before = by_id.get(row.baseline_variant_id)
            after = by_id.get(row.candidate_variant_id)
            if (
                before is None
                or after is None
                or row.baseline_variant_id == row.candidate_variant_id
                or row.metric_snapshot_id != before[1].id
                or row.metric_snapshot_hash != before[1].metrics_hash
            ):
                EvaluationMetricsService._integrity_error("EVALUATION_COMPARISON_INTEGRITY_ERROR")
            EvaluationMetricsService._verify_comparison_variants(
                row, before[0], after[0], before[1]
            )

    @staticmethod
    def _verify_comparison_binding(
        comparison: EvaluationExperimentComparison,
        snapshot: EvaluationMetricSnapshot,
        output: dict[str, Any],
    ) -> None:
        if (
            comparison.metric_snapshot_id != snapshot.id
            or comparison.metric_snapshot_hash != snapshot.metrics_hash
        ):
            raise AgentHubError(
                "EVALUATION_COMPARISON_INTEGRITY_ERROR",
                "The comparison is not bound to the run metric snapshot.",
                409,
            )
        verify_execution_comparison(comparison, snapshot, output)

    @staticmethod
    def _verify_comparison_variants(
        comparison: EvaluationExperimentComparison,
        baseline: EvaluationExperimentVariant,
        candidate: EvaluationExperimentVariant,
        snapshot: EvaluationMetricSnapshot,
    ) -> None:
        if (
            comparison.baseline_variant_hash != baseline.variant_hash
            or comparison.candidate_variant_hash != candidate.variant_hash
            or comparison.evaluator_manifest_hash != snapshot.evaluator_manifest_hash
        ):
            raise AgentHubError(
                "EVALUATION_COMPARISON_INTEGRITY_ERROR",
                "The comparison variant or evaluator binding is invalid.",
                409,
            )

    @staticmethod
    def _payload(snapshot: EvaluationMetricSnapshot, output: dict[str, Any]) -> dict[str, Any]:
        return {
            **output,
            "snapshot_id": str(snapshot.id),
            "evaluator_manifest_hash": snapshot.evaluator_manifest_hash,
            "case_result_set_hash": snapshot.case_result_set_hash,
            "metrics_hash": snapshot.metrics_hash,
        }

    @staticmethod
    def _require_read(context: WorkspaceExecutionContext) -> None:
        if (
            EVALUATION_READ not in context.permissions
            and "workspace_read" not in context.permissions
        ):
            raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)

    @staticmethod
    def _require_mutation(context: WorkspaceExecutionContext) -> None:
        if EVALUATION_RUN not in context.permissions:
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

    @staticmethod
    def _not_found(code: str) -> None:
        raise AgentHubError(code, "The evaluation resource was not found.", 404)

    @staticmethod
    def _integrity_error(code: str = "EXPERIMENT_REPRODUCIBILITY_VIOLATION") -> None:
        raise AgentHubError(code, "The evaluation artifact integrity check failed.", 409)


def _closed_item(item: EvaluationDatasetItem) -> bool:
    return (
        item.category == "KNOWLEDGE_QA"
        and item.expected.get("scoring_strategy") == CLOSED_EVIDENCE_V1
    )


def _aggregate_items(name: str, values: Sequence[MetricValue], *, version: str) -> MetricValue:
    if name in EXECUTION_METRICS:
        # The macro mean votes by item. Carry a separate repetition denominator
        # so an item with one readable trial out of three cannot look complete.
        summary = aggregate_metric_values(name, values, version=version)
        coverage = {
            label: sum(v.details[key] for v in values)
            for label, key in (
                ("planned", "repetition_count"),
                ("available", "known_repetition_count"),
                ("missing", "not_available_repetition_count"),
                ("not_applicable", "not_applicable_repetition_count"),
            )
        }
        return replace(summary, details={**summary.details, "execution_coverage": coverage})
    closed = [v for v in values if v.details.get("scoring_strategy") == CLOSED_EVIDENCE_V1]
    if not closed:
        return aggregate_metric_values(name, values, version=version)

    # The case-set integrity check supplies every planned repetition, including
    # failed and cancelled slots. Keep even wholly unknown items in the plan.
    planned = sum(v.details["repetition_count"] for v in closed)
    known = sum(v.details["known_repetition_count"] for v in closed)
    confirmed = sum(v.details["confirmed_count"] for v in closed)
    details = {
        "scoring_strategy": CLOSED_EVIDENCE_V1,
        "planned_count": planned,
        "known_count": known,
        "confirmed_count": confirmed,
        "unknown_count": planned - known,
        "missing_evidence_count": sum(v.details["missing_evidence_count"] for v in closed),
        "completeness": known / planned,
    }
    numerator, denominator = confirmed, planned
    if len(closed) != len(values):
        # Mixed dimensions retain one vote per item and legacy availability rules.
        legacy = [v for v in values if v.details.get("scoring_strategy") != CLOSED_EVIDENCE_V1]
        available = [v for v in legacy if v.status == MetricStatus.AVAILABLE]
        numerator = sum(float(v.value or 0) for v in [*closed, *available])
        denominator = len(closed) + len(available)
        details = {"closed_evidence": details, "unit": "dataset_item"}
        known += len(available)
    return MetricValue(
        name,
        MetricStatus.AVAILABLE if known else MetricStatus.NOT_AVAILABLE,
        numerator / denominator if known else None,
        denominator,
        numerator,
        denominator,
        reason=None if known else "no_available_repetitions",
        evaluator_version=version,
        details=details,
    )


def _aggregate_repetitions(
    name: str, values: Sequence[MetricValue], *, closed: bool = False
) -> MetricValue:
    if not values:
        return MetricValue(name, MetricStatus.NOT_AVAILABLE, None, 1, reason="no_observation")
    available = [value for value in values if value.status == MetricStatus.AVAILABLE]
    not_available = sum(value.status == MetricStatus.NOT_AVAILABLE for value in values)
    not_applicable = sum(value.status == MetricStatus.NOT_APPLICABLE for value in values)
    details = {
        "repetition_count": len(values),
        "known_repetition_count": len(available),
        "not_available_repetition_count": not_available,
        "not_applicable_repetition_count": not_applicable,
    }
    if closed and name in {"task_success", "answer_correctness"}:
        confirmed = sum(v.value == 1 for v in available)
        return MetricValue(
            name,
            MetricStatus.AVAILABLE if available else MetricStatus.NOT_AVAILABLE,
            confirmed / len(values) if available else None,
            len(values),
            confirmed,
            len(values),
            reason=None if available else "no_available_repetitions",
            details={
                **details,
                "scoring_strategy": CLOSED_EVIDENCE_V1,
                "confirmed_count": confirmed,
                "missing_evidence_count": sum(v.reason == "missing_evidence" for v in values),
            },
        )
    if not available:
        status = MetricStatus.NOT_APPLICABLE if not_available == 0 else MetricStatus.NOT_AVAILABLE
        return MetricValue(
            name, status, None, 1, reason="no_available_repetitions", details=details
        )
    numeric = [float(value.value) for value in available if value.value is not None]
    value = mean(numeric) if numeric else None
    if value is None:
        return MetricValue(
            name,
            MetricStatus.NOT_AVAILABLE,
            None,
            1,
            reason="metric_value_missing",
            details=details,
        )
    return MetricValue(name, MetricStatus.AVAILABLE, value, 1, value, 1, details=details)


def _compare_request_latency(
    rows,
    baseline_id: UUID,
    candidate_id: UUID,
    before: MetricValue,
    after: MetricValue,
    repetitions: int,
) -> dict[str, Any]:
    """Compare request distributions on the same plan, without inventing per-case wins."""
    samples = {baseline_id: {}, candidate_id: {}}
    for case, item, variant in rows:
        if variant.id not in samples:
            continue
        key = (item.id, case.repetition_index)
        if key in samples[variant.id]:
            raise AgentHubError("EVALUATION_PLAN_INVALID", "Repeated latency trial.", 409)
        samples[variant.id][key] = case.latency_ms
    items = {key[0] for arm in samples.values() for key in arm}
    planned = {(item, i) for item in items for i in range(repetitions)}
    for side, arm in ((before, samples[baseline_id]), (after, samples[candidate_id])):
        if (
            not planned
            or arm.keys() != planned
            or any(type(value) is not int or value < 0 for value in arm.values())
            or side.evaluator_version != "latency-v2"
            or side.status != MetricStatus.AVAILABLE
            or side.sample_count != len(planned)
            or side.value is None
            or not isclose(
                float(side.value), percentile(list(arm.values()), 0.95), rel_tol=0, abs_tol=1e-12
            )
        ):
            return _not_comparable_metric(before, after, "request_latency_evidence_incomplete")
    result = compare_metric_values(before, after, direction=MetricDirection.LOWER_IS_BETTER)
    delta = float(after.value) - float(before.value)
    return {
        **result.to_dict(),
        "comparison_method": _COMPARISON_METHODS[before.name],
        "status": "COMPLETE",
        "reason": None,
        "absolute_delta": delta,
        "relative_delta": delta / float(before.value) if before.value else None,
        "threshold_eligible": True,
        "request_count_per_variant": len(planned),
    }


def _metric_from_row(row: EvaluationMetricResult) -> MetricValue:
    details = row.details
    inner = details.get("details") if isinstance(details, dict) else None
    # Only unwrap these two opt-in shapes. Preserve historical readback.
    plan = inner.get("closed_evidence", inner) if isinstance(inner, dict) else None
    if row.metric_name in EXECUTION_METRICS or (
        isinstance(plan, dict) and plan.get("scoring_strategy") == CLOSED_EVIDENCE_V1
    ):
        details = inner
    return MetricValue(
        row.metric_name,
        MetricStatus(row.status),
        float(row.value) if row.value is not None else None,
        row.sample_count,
        float(row.numerator) if row.numerator is not None else None,
        float(row.denominator) if row.denominator is not None else None,
        row.reason,
        row.evaluator_version,
        details,
    )


def _metric_mismatch(
    baseline: EvaluationMetricResult, candidate: EvaluationMetricResult
) -> str | None:
    if baseline.evaluator_version != candidate.evaluator_version:
        return "evaluator_version_mismatch"
    if _currency(baseline) != _currency(candidate):
        return "currency_mismatch"
    return None


def _not_comparable_metric(
    baseline: MetricValue, candidate: MetricValue, reason: str
) -> dict[str, Any]:
    return {
        "baseline": baseline.to_dict(),
        "candidate": candidate.to_dict(),
        "absolute_delta": None,
        "relative_delta": None,
        "paired_win": 0,
        "paired_tie": 0,
        "paired_loss": 0,
        "applicable_pairs": 0,
        "missing_pairs": 0,
        "direction": MetricDirection.UNKNOWN.value,
        "status": "NOT_COMPARABLE",
        "threshold_eligible": False,
        "reason": reason,
    }


def _output_from_metric_rows(
    run_id: UUID, rows: Sequence[EvaluationMetricResult]
) -> dict[str, Any]:
    output: dict[str, Any] = {"run_id": str(run_id), "variants": {}, "overall": {}}
    for row in rows:
        metric = _metric_from_row(row).to_dict()
        if row.dimension == "OVERALL":
            output["overall"][row.metric_name] = metric
        elif row.dimension == "OVERALL_CATEGORY":
            output["overall"].setdefault("categories", {}).setdefault(row.category, {})[
                row.metric_name
            ] = metric
        elif row.dimension == "VARIANT" and row.experiment_variant_id is not None:
            output["variants"].setdefault(str(row.experiment_variant_id), {})[row.metric_name] = (
                metric
            )
        elif row.dimension == "CATEGORY" and row.experiment_variant_id is not None:
            variant = output["variants"].setdefault(str(row.experiment_variant_id), {})
            variant.setdefault("categories", {}).setdefault(row.category, {})[row.metric_name] = (
                metric
            )
    return output


def _metric_items(metrics: dict[str, Any]):
    return (
        (name, value)
        for name, value in metrics.items()
        if isinstance(value, dict) and "status" in value
    )


def _scalar_metric(
    name: str,
    value: Any,
    sample_count: int,
    version: str,
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if value is None:
        return {
            "name": name,
            "status": MetricStatus.NOT_AVAILABLE.value,
            "value": None,
            "sample_count": 0,
            "reason": "no_available_samples",
            "evaluator_version": version,
            "details": details or {},
        }
    return {
        "name": name,
        "status": MetricStatus.AVAILABLE.value,
        "value": str(value) if isinstance(value, Decimal) else value,
        "sample_count": sample_count,
        "evaluator_version": version,
        "details": details or {},
    }


def _rate_scalar(name: str, numerator: int, denominator: int, version: str) -> dict[str, Any]:
    if denominator == 0:
        return {
            "name": name,
            "status": MetricStatus.NOT_APPLICABLE.value,
            "value": None,
            "sample_count": 0,
            "reason": "zero_denominator",
            "evaluator_version": version,
        }
    return {
        "name": name,
        "status": MetricStatus.AVAILABLE.value,
        "value": numerator / denominator,
        "sample_count": denominator,
        "numerator": numerator,
        "denominator": denominator,
        "evaluator_version": version,
    }


def _float_metric(metric: MetricValue) -> float | None:
    return (
        float(metric.value)
        if metric.status == MetricStatus.AVAILABLE and metric.value is not None
        else None
    )


def _currency(row: EvaluationMetricResult) -> str | None:
    details = row.details if isinstance(row.details, dict) else {}
    value = details.get("currency")
    if value is None and isinstance(details.get("details"), dict):
        value = details["details"].get("currency")
    return str(value) if value is not None else None


def _decimal_text(value: Any) -> str | None:
    if value is None:
        return None
    decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    return format(decimal_value.normalize(), "f")


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None:
        return None
    # Numeric(28, 12) rounds at persistence time.  Quantize before hashing so the
    # pre-insert ``metrics_hash`` equals the hash of the persisted rows, otherwise a
    # float latency with >12 fractional digits breaks every later read as an
    # integrity error.
    return Decimal(str(value)).quantize(Decimal("0.000000000001"), rounding=ROUND_HALF_UP)


__all__ = ["EvaluationMetricsService"]


def profile_result_for_case(
    category: str,
    expected: dict,
    observation: dict,
    *,
    interactive_version: str | None = None,
) -> dict:
    """V2-3 runner hook: reduce a case through the LEGACY profile without touching persisted
    MetricSnapshot semantics (additive, opt-in for callers)."""
    from packages.evaluation.scoring.profile_scoring import score_legacy_case

    result = score_legacy_case(
        category, expected, observation, interactive_version=interactive_version
    )
    return {
        "status": result.status,
        "task_success": result.task_success,
        "quality_score": result.quality_score,
        "safety_verdict": result.safety_verdict,
        "reasons": result.reasons,
        "coverage": result.coverage,
    }
