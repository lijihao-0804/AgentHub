"""Evidence record + assessment service (V2-2). Server-derived; no user write of verified level."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.evidence.models import (
    EvaluationEvidenceAssessment,
    EvaluationEvidenceRecord,
)
from packages.evaluation.evidence.verifier import EvidenceFact, assess_trials


class EvidenceService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
        query = select(EvaluationEvidenceRecord).where(
            EvaluationEvidenceRecord.workspace_id == workspace_id,
            EvaluationEvidenceRecord.experiment_run_id == experiment_run_id,
        )
        if case_result_id is not None:
            query = query.where(EvaluationEvidenceRecord.case_result_id == case_result_id)
        query = query.order_by(
            EvaluationEvidenceRecord.recorded_at, EvaluationEvidenceRecord.id
        )
        records = list(await self._session.scalars(query))
        facts = [self._fact_from_record(record) for record in records]
        result = assess_trials(facts, planned_trials=planned)
        facts_hash = canonical_json_hash(
            sorted(
                (
                    {"id": str(r.id), "kind": r.kind, "payload_hash": r.payload_hash}
                    for r in records
                ),
                key=lambda entry: entry["id"],
            )
        )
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
