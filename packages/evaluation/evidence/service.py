"""Evidence record + assessment service (V2-2). Server-derived; no user write of verified level."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.evidence.models import (
    EvaluationEvidenceAssessment,
    EvaluationEvidenceRecord,
)
from packages.evaluation.evidence.verifier import VERIFIER_VERSION, EvidenceFact, assess_trials
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationEvidenceLevel,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)

_EVIDENCE_RANK = {level: rank for rank, level in enumerate(EvaluationEvidenceLevel)}


class EvidenceService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _lock_snapshot(self, workspace_id: UUID, run_id: UUID, *, append: bool) -> None:
        """Keep inserts out of the interval between final validation and activation.

        Row locks alone do not cover a new fact or a newer assessment. Facts can
        be appended concurrently. Assessment and release take the exclusive side
        of the same run-scoped lock until their caller commits or rolls back.
        """
        key = func.hashtextextended(f"evaluation-evidence:{workspace_id}:{run_id}", 0)
        lock = func.pg_advisory_xact_lock_shared if append else func.pg_advisory_xact_lock
        await self._session.execute(select(lock(key)))

    async def record_fact(
        self,
        *,
        workspace_id: UUID,
        experiment_run_id: UUID,
        kind: str,
        payload_safe_json: dict[str, Any],
        dedup_key: str,
        source_service: str = "",
        source_ref: str = "",
        trust_domain: str = "UNKNOWN",
        producer_identity: str = "",
        case_result_id: UUID | None = None,
        agent_run_id: UUID | None = None,
        observed_at: datetime | None = None,
    ) -> EvaluationEvidenceRecord:
        await self._lock_snapshot(workspace_id, experiment_run_id, append=True)
        existing = await self._session.scalar(
            select(EvaluationEvidenceRecord).where(
                EvaluationEvidenceRecord.workspace_id == workspace_id,
                EvaluationEvidenceRecord.dedup_key == dedup_key,
            )
        )
        if existing is not None:
            return existing
        record = EvaluationEvidenceRecord(
            workspace_id=workspace_id,
            experiment_run_id=experiment_run_id,
            case_result_id=case_result_id,
            agent_run_id=agent_run_id,
            kind=kind,
            source_service=source_service,
            source_ref=source_ref,
            observed_at=observed_at,
            payload_safe_json=payload_safe_json,
            payload_hash=canonical_json_hash(payload_safe_json),
            trust_domain=trust_domain,
            dedup_key=dedup_key,
            producer_identity=producer_identity,
        )
        self._session.add(record)
        await self._session.flush()
        return record

    @staticmethod
    def _fact_from_record(record: EvaluationEvidenceRecord) -> EvidenceFact:
        payload = record.payload_safe_json or {}
        return EvidenceFact(
            kind=record.kind,
            source_service=record.source_service,
            actor_role=payload.get("actor_role"),
            inference_origin=payload.get("inference_origin"),
            data_origin=payload.get("data_origin"),
            environment_origin=payload.get("environment_origin"),
            execution_origin=payload.get("execution_origin"),
            payload_hash_ok=canonical_json_hash(payload) == record.payload_hash,
            status=payload.get("status", record.status),
            trial_key=payload.get("trial_key")
            or (str(record.case_result_id) if record.case_result_id else None),
        )

    async def assess_run(
        self,
        *,
        workspace_id: UUID,
        experiment_run_id: UUID,
        verifier_version: str,
        case_result_id: UUID | None = None,
        planned: int | None = None,
    ) -> EvaluationEvidenceAssessment:
        await self._lock_snapshot(workspace_id, experiment_run_id, append=False)
        records = await self._records(workspace_id, experiment_run_id, case_result_id)
        facts = [self._fact_from_record(record) for record in records]
        result = assess_trials(facts, planned_trials=planned)
        facts_hash = _facts_hash(records)
        revision_query = select(EvaluationEvidenceAssessment).where(
            EvaluationEvidenceAssessment.workspace_id == workspace_id,
            EvaluationEvidenceAssessment.experiment_run_id == experiment_run_id,
        )
        previous = list(
            await self._session.scalars(
                revision_query.order_by(EvaluationEvidenceAssessment.revision.desc())
            )
        )
        revision = (previous[0].revision + 1) if previous else 1
        supersedes = previous[0].id if previous else None
        assessment_hash = canonical_json_hash(
            {
                "facts_hash": facts_hash,
                "verifier_version": verifier_version,
                "dimensions": result.dimensions,
                "verified_level": result.verified_level,
                "coverage": result.coverage,
            }
        )
        assessment = EvaluationEvidenceAssessment(
            workspace_id=workspace_id,
            experiment_run_id=experiment_run_id,
            case_result_id=case_result_id,
            revision=revision,
            supersedes_id=supersedes,
            verifier_version=verifier_version,
            facts_hash=facts_hash,
            assessment_hash=assessment_hash,
            dimensions=result.dimensions,
            verified_level=result.verified_level,
            coverage=result.coverage,
            missing_reason=result.missing_reason,
            conflict_reason=result.conflict_reason,
        )
        self._session.add(assessment)
        await self._session.flush()
        return assessment

    async def require_release_evidence(
        self,
        *,
        run: EvaluationExperimentRun,
        assessment_id: UUID,
        assessment_hash: str,
        policy: Mapping[str, Any],
    ) -> str:
        await self._lock_snapshot(run.workspace_id, run.id, append=False)
        assessment = await self._session.scalar(
            select(EvaluationEvidenceAssessment)
            .where(
                EvaluationEvidenceAssessment.workspace_id == run.workspace_id,
                EvaluationEvidenceAssessment.experiment_run_id == run.id,
                EvaluationEvidenceAssessment.case_result_id.is_(None),
            )
            .order_by(
                EvaluationEvidenceAssessment.revision.desc(),
                EvaluationEvidenceAssessment.id.desc(),
            )
            .limit(1)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if assessment is None or assessment.id != assessment_id:
            raise AgentHubError(
                "AGENT_RELEASE_EVIDENCE_STALE",
                "The decision must reference the latest run-wide evidence assessment.",
                409,
            )
        if assessment.verifier_version != VERIFIER_VERSION:
            raise AgentHubError(
                "AGENT_RELEASE_EVIDENCE_METHOD_UNSUPPORTED",
                "The assessment must use the current evidence verifier.",
                409,
            )
        records = await self._records(run.workspace_id, run.id, lock=True)
        if assessment.facts_hash != _facts_hash(records):
            raise AgentHubError(
                "AGENT_RELEASE_EVIDENCE_STALE", "The assessed evidence set has changed.", 409
            )
        stored_hash = canonical_json_hash(
            {
                "facts_hash": assessment.facts_hash,
                "verifier_version": assessment.verifier_version,
                "dimensions": assessment.dimensions,
                "verified_level": assessment.verified_level,
                "coverage": assessment.coverage,
            }
        )
        if assessment.assessment_hash != assessment_hash or stored_hash != assessment_hash:
            raise AgentHubError(
                "AGENT_RELEASE_EVIDENCE_INTEGRITY", "The evidence assessment hash is invalid.", 409
            )
        case_ids = set(
            await self._session.scalars(
                select(EvaluationExperimentCaseResult.id).where(
                    EvaluationExperimentCaseResult.workspace_id == run.workspace_id,
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                )
            )
        )
        item_count = (
            select(func.count(EvaluationDatasetItem.id))
            .where(
                EvaluationDatasetItem.workspace_id == run.workspace_id,
                EvaluationDatasetItem.dataset_version_id == run.dataset_version_id,
                EvaluationDatasetItem.split == run.split,
            )
            .scalar_subquery()
        )
        variant_count = (
            select(func.count(EvaluationExperimentVariant.id))
            .where(
                EvaluationExperimentVariant.workspace_id == run.workspace_id,
                EvaluationExperimentVariant.experiment_id == run.experiment_id,
            )
            .scalar_subquery()
        )
        planned_trials = await self._session.scalar(
            select(item_count * variant_count * run.repetitions)
        )
        result = assess_trials(
            [self._fact_from_record(record) for record in records], planned_trials=len(case_ids)
        )
        verified_ids = {
            trial["trial_key"] for trial in result.coverage["trials"] if trial["verified"]
        }
        required_levels = [run.evidence_level]
        required_levels.extend(
            rule["level"]
            for rule in policy["rules"]
            if rule["rule"] == "REQUIRED_EVIDENCE_LEVEL"
            and (rule.get("required", True) or rule.get("safety", False))
        )
        if (
            not case_ids
            or len(case_ids) != planned_trials
            or result.integrity != "VERIFIED"
            or assessment.missing_reason is not None
            or assessment.conflict_reason is not None
            or verified_ids != {str(case_id) for case_id in case_ids}
            or result.coverage != assessment.coverage
            or result.dimensions != assessment.dimensions
            or result.verified_level != assessment.verified_level
            or any(
                level not in _EVIDENCE_RANK
                or _EVIDENCE_RANK.get(result.verified_level, -1) < _EVIDENCE_RANK[level]
                for level in required_levels
            )
            or any(
                result.dimensions.get(dimension) not in (
                    allowed if isinstance(allowed, (list, tuple)) else [allowed]
                )
                for dimension, allowed in (policy.get("required_dimensions") or {}).items()
            )
        ):
            raise AgentHubError(
                "AGENT_RELEASE_EVIDENCE_INSUFFICIENT",
                "Activation requires verified evidence for every trial at the required level.",
                409,
            )
        return assessment.facts_hash

    async def _records(
        self, workspace_id: UUID, run_id: UUID, case_id: UUID | None = None, *, lock: bool = False
    ) -> list[EvaluationEvidenceRecord]:
        statement = select(EvaluationEvidenceRecord).where(
            EvaluationEvidenceRecord.workspace_id == workspace_id,
            EvaluationEvidenceRecord.experiment_run_id == run_id,
        )
        if case_id is not None:
            statement = statement.where(EvaluationEvidenceRecord.case_result_id == case_id)
        if lock:
            statement = statement.with_for_update(read=True).execution_options(
                populate_existing=True
            )
        return list(
            await self._session.scalars(
                statement.order_by(
                    EvaluationEvidenceRecord.recorded_at, EvaluationEvidenceRecord.id
                )
            )
        )


def _facts_hash(records: Sequence[EvaluationEvidenceRecord]) -> str:
    return canonical_json_hash(
        [
            {"id": str(record.id), "kind": record.kind, "payload_hash": record.payload_hash}
            for record in sorted(records, key=lambda record: str(record.id))
        ]
    )
