"""Judge calibration service (V2-4, D05)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.admission import evaluate_admission
from packages.evaluation.calibration.models import JudgeCalibrationRun, RubricVersion


class CalibrationService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_rubric(
        self,
        *,
        workspace_id: UUID,
        created_by: UUID,
        name: str,
        version: str,
        dimensions: dict[str, Any] | None = None,
        reference_required: bool = False,
    ) -> RubricVersion:
        rubric = RubricVersion(
            workspace_id=workspace_id,
            name=name,
            version=version,
            dimensions=dimensions or {},
            reference_required=reference_required,
            created_by=created_by,
        )
        self._session.add(rubric)
        await self._session.flush()
        return rubric

    async def create_run(
        self,
        *,
        workspace_id: UUID,
        rubric_version_id: UUID,
        judge_config: dict[str, Any],
        dataset_hash: str,
        human_labels_version: str,
    ) -> JudgeCalibrationRun:
        run = JudgeCalibrationRun(
            workspace_id=workspace_id,
            rubric_version_id=rubric_version_id,
            judge_config=judge_config,
            dataset_hash=dataset_hash,
            human_labels_version=human_labels_version,
            status="LABELING",
        )
        self._session.add(run)
        await self._session.flush()
        return run

    async def adjudicate(
        self,
        *,
        workspace_id: UUID,
        run_id: UUID,
        metrics: dict[str, Any],
        thresholds: dict[str, Any] | None = None,
    ) -> JudgeCalibrationRun:
        run = await self._session.scalar(
            select(JudgeCalibrationRun)
            .with_for_update()
            .execution_options(populate_existing=True)
            .where(
                JudgeCalibrationRun.workspace_id == workspace_id,
                JudgeCalibrationRun.id == run_id,
            )
        )
        if run is None:
            raise AgentHubError(
                "EVALUATION_CALIBRATION_NOT_FOUND", "The calibration run was not found.", 404
            )
        if (
            run.review_set is not None
            or run.method_version != "judge-cal-v1"
            or run.status != "LABELING"
        ):
            raise AgentHubError(
                "EVALUATION_CALIBRATION_CONFLICT",
                "Only open legacy runs accept imported metrics.",
                409,
            )
        verdict = evaluate_admission(metrics, thresholds)
        run.metrics = {**metrics, "admission": verdict}
        run.status = "CALIBRATED" if verdict["status"] == "CALIBRATED" else "REJECTED"
        run.report_hash = canonical_json_hash(
            {
                "rubric_version_id": str(run.rubric_version_id),
                "judge_config": run.judge_config,
                "dataset_hash": run.dataset_hash,
                "human_labels_version": run.human_labels_version,
                "method_version": run.method_version,
                "metrics": metrics,
                "verdict": verdict,
            }
        )
        if run.status == "CALIBRATED":
            run.activated_at = datetime.now(UTC)
        await self._session.flush()
        return run
