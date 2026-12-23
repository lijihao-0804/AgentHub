"""Workspace-scoped gateway comparison over immutable evaluation bindings."""

from collections import defaultdict
from typing import Any
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import blind_review, run_reviews
from packages.evaluation.evidence.service import EvidenceService, _facts_hash
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.gateway_comparison import summarize
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    EvaluationRunBlindReview,
    PricingSnapshot,
)
from packages.evaluation.release_integrity import scoring_manifest_matches
from packages.evaluation.reproducibility import (
    case_execution_key,
    experiment_spec_hash,
    frozen_variant_projection,
    pricing_snapshot_content_hash,
    variant_hash,
)
from packages.evaluation.scoring.identity import verify_run_manifest
from packages.evaluation.statistics_service import _trial_snapshot_index
from packages.model_gateway.policy_snapshot import gateway_snapshot


def _invalid_binding() -> AgentHubError:
    return AgentHubError(
        "EVALUATION_EXPERIMENT_INTEGRITY_ERROR", "Invalid frozen comparison bindings.", 409
    )


def _snapshot(version: AgentVersion) -> dict[str, Any]:
    return gateway_snapshot(verified_agent_spec(version).model_plan)


async def _review_grades(session, run, cases, review) -> dict[UUID, bool]:
    # Rebuild the exact DEV packet. Never distribute the run-wide summary
    # across variants or use the automatic non-veto as a human label.
    if not review.plan_hash or review.completed_at is None:
        return {}
    plan, _, _ = await run_reviews._assemble(session, run, review)
    ruling = (
        blind_review.Review.model_validate(review.adjudication)
        if review.adjudication is not None
        else None
    )
    gold = blind_review.resolve(plan, run_reviews._reviews(review), ruling)
    # Match the opaque case key from run_reviews._assemble, never vote position,
    # variant order or answer text. Only completed DEV packets reach this path.
    item = EvaluationDatasetItem
    items = {
        row.id: row
        for row in await session.execute(
            select(item.id, item.input, item.expected, item.source_provenance).where(
                item.workspace_id == run.workspace_id,
                item.dataset_version_id == run.dataset_version_id,
                item.split == "DEV",
                item.id.in_({case.dataset_item_id for case in cases}),
            )
        )
    }
    by_key = {}
    for case in cases:
        source = items[case.dataset_item_id]
        key = canonical_json_hash(
            {
                "execution": case.case_execution_key,
                "case_id": str(case.id),
                "spec": run.experiment_spec_hash,
                "dataset": run.dataset_hash,
                "input": source.input,
                "expected": source.expected,
                "source": source.source_provenance,
                "observation": case.observation,
            }
        )
        by_key[key] = case.id
    if by_key.keys() != gold.keys() or len(by_key) != len(cases):
        return {}
    return {
        by_key[key]: all(getattr(labels, axis) == "PASS" for axis in blind_review.AXES)
        for key, labels in gold.items()
    }


def _answer_grade(trial: dict[str, Any]) -> bool | None:
    if trial["execution_status"] != "SUCCEEDED":
        return None
    # Exclude legacy reducers and arbitrary structured predicates, which may
    # merely check task status. Only v2 semantic judges have bound receipts.
    outcomes = [
        entry
        for entry in trial["scorers"]
        if entry["role"] in ("REQUIRED", "QUALITY")
        and (
            entry["type"]
            in ("EXACT_MATCH", "NORMALIZED_MATCH", "NUMERIC_TOLERANCE", "FACT_VERIFICATION")
            or (entry["type"] == "SEMANTIC_JUDGE" and entry["version"] == "v2")
        )
    ]
    if not outcomes:
        return None
    for entry in outcomes:
        if entry["status"] not in ("PASS", "FAIL") or entry["value"] is None:
            return None
        if entry["type"] != "SEMANTIC_JUDGE" and entry["value"] != int(entry["status"] == "PASS"):
            return None
    return all(entry["status"] == "PASS" for entry in outcomes)


async def _scoring_grades(session, run, definition, cases, variant_count) -> dict[UUID, bool]:
    if run.profile_version_id is None:
        return {}
    profile = definition.spec_json.get("runtime", {}).get("profile", {})
    if profile.get("version_id") != str(run.profile_version_id):
        return {}
    score = EvaluationScoringRun
    revision = await session.scalar(
        select(score)
        .where(
            score.workspace_id == run.workspace_id,
            score.source_experiment_run_id == run.id,
            score.profile_version_id == run.profile_version_id,
            score.state == "COMPLETED",
        )
        .order_by(score.revision.desc())
        .limit(1)
    )
    if (
        revision is None
        or not revision.profile_hash
        or revision.profile_hash != profile.get("profile_hash")
    ):
        return {}
    records = await EvidenceService(session)._records(run.workspace_id, run.id)
    if revision.evidence_snapshot_hash != _facts_hash(records) or any(
        canonical_json_hash(record.payload_safe_json) != record.payload_hash for record in records
    ):
        return {}
    item = EvaluationDatasetItem
    dataset = EvaluationDatasetVersion
    items = {
        row.id: row
        for row in await session.execute(
            select(item.id, item.case_key, item.category)
            .join(dataset, dataset.id == item.dataset_version_id)
            .where(
                dataset.workspace_id == run.workspace_id,
                dataset.id == run.dataset_version_id,
                dataset.status == "PUBLISHED",
                dataset.content_hash == run.dataset_hash,
                dataset.schema_version == definition.dataset_schema_version,
                item.workspace_id == run.workspace_id,
                item.split == run.split,
            )
        )
    }
    if not items or len(cases) != len(items) * variant_count * run.repetitions:
        return {}
    expected = {}
    for case in cases:
        identity = (case.dataset_item_id, case.experiment_variant_id, case.repetition_index)
        if (
            case.dataset_item_id not in items
            or identity in expected
            or case.case_execution_key
            != case_execution_key(
                run.id, case.experiment_variant_id, case.dataset_item_id, case.repetition_index
            )
        ):
            return {}
        expected[identity] = {
            "case_result_id": str(case.id),
            "case_key": items[case.dataset_item_id].case_key,
            "execution_status": case.status,
        }
    trials, error, _ = _trial_snapshot_index(revision.metrics_snapshot, expected)
    if error or not await scoring_manifest_matches(session, revision, len(cases)):
        return {}
    return {
        UUID(trial["case_result_id"]): grade
        for (item_id, _, _), trial in trials.items()
        if trial["category"] == items[item_id].category
        and (grade := _answer_grade(trial)) is not None
    }


async def _independent_grades(session, run, definition, cases, variant_count) -> dict[UUID, bool]:
    if not cases or run.status not in ("SUCCEEDED", "FAILED", "CANCELLED"):
        return {}
    try:
        verify_run_manifest(run, definition)
        if run_reviews._eligible(run):
            review = await session.scalar(
                select(EvaluationRunBlindReview).where(
                    EvaluationRunBlindReview.workspace_id == run.workspace_id,
                    EvaluationRunBlindReview.experiment_run_id == run.id,
                    EvaluationRunBlindReview.status == "COMPLETED",
                )
            )
            if review is not None:
                return await _review_grades(session, run, cases, review)
        return await _scoring_grades(session, run, definition, cases, variant_count)
    except (AgentHubError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        # Malformed or stale evidence is not a failed answer. Never downgrade
        # to an older revision or a case's self-reported verdict.
        return {}


async def gateway_report(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    run_ids: list[UUID],
    production_version_id: UUID | None,
) -> dict[str, Any]:
    run = EvaluationExperimentRun
    experiment = EvaluationExperiment
    variant = EvaluationExperimentVariant
    case = EvaluationExperimentCaseResult
    runs = {
        item.id: (item, definition)
        for item, definition in await session.execute(
            select(run, experiment)
            .join(experiment, experiment.id == run.experiment_id)
            .where(
                run.workspace_id == workspace_id,
                experiment.workspace_id == workspace_id,
                run.id.in_(run_ids),
            )
        )
    }
    if len(runs) != len(run_ids):
        raise AgentHubError(
            "EVALUATION_EXPERIMENT_RUN_NOT_FOUND", "The experiment run was not found.", 404
        )

    production_signature = None
    if production_version_id is not None:
        version = await session.scalar(
            select(AgentVersion).where(
                AgentVersion.workspace_id == workspace_id, AgentVersion.id == production_version_id
            )
        )
        if version is None:
            raise AgentHubError(
                "EVALUATION_AGENT_VERSION_NOT_FOUND", "The agent version was not found.", 404
            )
        production = _snapshot(version)
        if production["comparable"]:
            production_signature = production["signature"]

    # Verify the persisted manifest without re-resolving knowledge, touching
    # a dataset, or consulting live profiles and provider credentials.
    bindings = defaultdict(list)
    for item, version, pricing in await session.execute(
        select(variant, AgentVersion, PricingSnapshot)
        .join(AgentVersion, AgentVersion.id == variant.agent_version_id)
        .join(PricingSnapshot, PricingSnapshot.id == variant.pricing_snapshot_id)
        .where(
            variant.workspace_id == workspace_id,
            AgentVersion.workspace_id == workspace_id,
            PricingSnapshot.workspace_id == workspace_id,
            variant.experiment_id.in_({r.experiment_id for r, _ in runs.values()}),
        )
        .order_by(variant.ordinal, variant.id)
    ):
        if (
            item.resolved_spec_hash != version.resolved_spec_hash
            or item.pricing_snapshot_hash != pricing.content_hash
            or pricing_snapshot_content_hash(pricing) != pricing.content_hash
            or variant_hash(**frozen_variant_projection(item)) != item.variant_hash
        ):
            raise _invalid_binding()
        snapshot = _snapshot(version)
        ExperimentService._validate_pricing_model(version.resolved_spec, pricing)
        bindings[item.experiment_id].append((item, snapshot, pricing))

    groups = {}
    for run_id in run_ids:
        current, definition = runs[run_id]
        entries = bindings[definition.id]
        spec = definition.spec_json
        if (
            not entries
            or not isinstance(spec, dict)
            or experiment_spec_hash(spec) != definition.spec_hash
            or current.experiment_spec_hash != definition.spec_hash
            or current.dataset_version_id != definition.dataset_version_id
            or current.dataset_hash != definition.dataset_content_hash
            or current.git_commit != definition.build_sha
            or current.split != definition.split
            or current.purpose != definition.purpose
            or current.repetitions != definition.repetitions
            or current.evidence_level != definition.evidence_level
            or current.execution_policy_version_id != definition.execution_policy_version_id
            or current.environment_profile_version_id != definition.environment_profile_version_id
            or current.profile_version_id != definition.profile_version_id
            or current.budget_policy != definition.budget_policy
            or spec.get("build_sha") != current.git_commit
            or spec.get("variants") != [ExperimentService._variant_spec(v) for v, _, _ in entries]
        ):
            raise _invalid_binding()
        for item, snapshot, pricing in entries:
            groups[run_id, item.id] = (item, snapshot, pricing, [])

    # A workspace FK alone does not prove that a case's variant belongs to
    # this run's experiment. Never pool runs sharing a variant.
    for result, version_id, digest in await session.execute(
        select(case, AgentRun.agent_version_id, AgentRun.resolved_spec_hash)
        .outerjoin(
            AgentRun,
            and_(AgentRun.workspace_id == workspace_id, AgentRun.id == case.agent_run_id),
        )
        .options(defer(case.safe_failure_message, raiseload=True))
        .where(case.workspace_id == workspace_id, case.experiment_run_id.in_(run_ids))
    ):
        key = (result.experiment_run_id, result.experiment_variant_id)
        if key not in groups:
            raise _invalid_binding()
        item, _, _, cases = groups[key]
        if (
            not 0 <= result.repetition_index < runs[result.experiment_run_id][0].repetitions
            or (
                result.agent_run_id is not None
                and (version_id != item.agent_version_id or digest != item.resolved_spec_hash)
            )
            or (
                isinstance(result.observation, dict)
                and result.observation.get("variant_hash", item.variant_hash) != item.variant_hash
            )
        ):
            raise _invalid_binding()
        cases.append(result)

    grades = {}
    for run_id, (current, definition) in runs.items():
        entries = bindings[definition.id]
        cases = [case for v, _, _ in entries for case in groups[run_id, v.id][3]]
        grades[run_id] = await _independent_grades(
            session, current, definition, cases, len(entries)
        )

    rows = []
    for (run_id, variant_id), (_, snapshot, pricing, cases) in groups.items():
        summary = summarize(
            cases, snapshot=snapshot, pricing=pricing, production_signature=production_signature
        )
        verified = grades[run_id]
        answers = [verified[case.id] for case in cases if case.id in verified]
        rows.append(
            {
                **summary,
                "run_id": run_id,
                "variant_id": variant_id,
                "graded": len(answers) if answers else None,
                "correct": sum(answers) if answers else None,
            }
        )
    return {"rows": rows, "production_signature": production_signature}
