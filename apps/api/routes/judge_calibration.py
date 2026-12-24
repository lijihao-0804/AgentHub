"""Workspace manager endpoints for offline judge calibration."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_agent_run_workspace_context
from packages.control_plane.panel_access import can_assign_evaluation_panel, lock_panel_manager
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.canonical.json_parse import load_unique_json
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.calibration.ballots import Ballot, packet, submit
from packages.evaluation.calibration.confidence import review_advisory
from packages.evaluation.calibration.panel_report import panel_diagnostics
from packages.evaluation.calibration.reviews import (
    CalibrationSet,
    Input,
    Labels,
    ReviewService,
    conflict,
    conflicts,
    due_calibrations,
    invalid,
    report_hash,
    review_overlap,
    summary,
)
from packages.evaluation.calibration.service import CalibrationService


async def _unambiguous_input(request: Request) -> None:
    """Pydantic sees only the last duplicate. Check the cached body before any write."""
    if request.method != "POST":
        return
    try:
        load_unique_json((await request.body()).decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise invalid("Expected a single calibration document with unique fields.") from None


router = APIRouter(
    prefix="/api/v1/workspaces/{workspace_id}/evaluation",
    tags=["evaluation"],
    dependencies=[Depends(_unambiguous_input)],
)
Session = Annotated[AsyncSession, Depends(get_db_session)]


def manager(
    workspace_id: UUID,
    context: Annotated[WorkspaceExecutionContext, Depends(get_agent_run_workspace_context)],
) -> UUID:
    if (
        str(workspace_id) != context.workspace_id
        or not context.user_id
        or EVALUATION_MANAGE not in context.permissions
    ):
        raise AgentHubError(
            "FORBIDDEN", "Workspace evaluation management permission required.", 403
        )
    return UUID(str(context.user_id))


Actor = Annotated[UUID, Depends(manager)]


class Rubric(Input):
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=32)
    dimensions: dict[str, Annotated[str, Field(min_length=1)]] = Field(min_length=1, max_length=64)
    reference_required: bool = False


@router.post("/calibration-rubrics", status_code=201)
async def create_rubric(
    workspace_id: UUID, payload: Rubric, actor: Actor, session: Session
) -> dict:
    try:
        row = await CalibrationService(session).create_rubric(
            workspace_id=workspace_id, created_by=actor, **payload.model_dump()
        )
        result = {"id": row.id}
        await session.commit()
        return result
    except IntegrityError:
        await session.rollback()
        raise conflict("Rubric version already exists.") from None


async def _check_actor(session: AsyncSession, workspace_id: UUID, actor: UUID) -> None:
    if not await lock_panel_manager(session, workspace_id, actor):
        raise AgentHubError(
            "FORBIDDEN", "Workspace evaluation management permission required.", 403
        )


async def _check_assignment(
    workspace_id: UUID, payload: CalibrationSet, actor: Actor, session: Session
) -> None:
    await _check_actor(session, workspace_id, actor)
    if panel := payload.assigned_panel:
        nominees = {seat.actor_id for seat in [*panel.reviewers, panel.adjudicator]}
        if actor in nominees or not await can_assign_evaluation_panel(
            session, workspace_id, nominees
        ):
            raise invalid("The assigned panel is not eligible for this workspace.")


@router.post("/calibration-runs/preview")
async def preview(
    workspace_id: UUID, payload: CalibrationSet, actor: Actor, session: Session, response: Response
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    await _check_assignment(workspace_id, payload, actor, session)
    return await ReviewService(session, workspace_id).preview(actor, payload)


@router.post("/calibration-runs", status_code=201)
async def create(
    workspace_id: UUID, payload: CalibrationSet, actor: Actor, session: Session
) -> dict:
    await _check_assignment(workspace_id, payload, actor, session)
    result = summary(await ReviewService(session, workspace_id).create(actor, payload))
    await session.commit()
    return result


@router.get("/calibration-runs/due")
async def due(workspace_id: UUID, actor: Actor, session: Session) -> list[UUID]:
    return await due_calibrations(session, workspace_id)


@router.get("/calibration-runs/{run_id}/diagnostics")
async def diagnostics(
    workspace_id: UUID,
    run_id: UUID,
    actor: Actor,
    session: Session,
    include_overlap: bool = False,
    include_reliability: bool = False,
) -> dict:
    """The platform summary needs aggregate evidence only, never sample or actor data."""
    run = await ReviewService(session, workspace_id).get(run_id)

    def project(metrics):
        return {
            key: metrics[key]
            for key in ("error_pass_diagnostics", "family_error_pass_diagnostics")
            if isinstance(metrics, dict) and key in metrics
        }

    latest = run.drift_checks[-1] if run.drift_checks else None
    extra = {}
    if include_overlap and run.report_hash and report_hash(run) == run.report_hash:
        overlap = review_overlap(run)
        if overlap is not None:
            extra = {
                "review_overlap": overlap,
                "review_advisory": review_advisory(overlap, run.metrics),
            }
            if include_reliability:
                reliability = await run_in_threadpool(panel_diagnostics, run)
                if reliability is not None:
                    extra["panel_reliability"] = reliability
    if "assigned_panel" in (run.review_set or {}):
        extra["recheck_mode"] = (
            "BOUND_WORKER" if run.judge_config.get("execution_hash") else "RECREATE_AT_EXPIRY"
        )
    return {
        **extra,
        "metrics": project(run.metrics),
        "drift": {"metrics": project(latest.get("metrics"))} if latest else None,
    }


@router.get("/calibration-runs/{run_id}")
async def detail(
    workspace_id: UUID, run_id: UUID, actor: Actor, session: Session
) -> dict[str, Any]:
    run = await ReviewService(session, workspace_id).get(run_id)
    data = run.review_set
    result = summary(run)
    if "assigned_panel" in data:
        # Members read assigned items through per-actor blind packets only.
        # The legacy detail view exposes keys and the original split.
        return result
    result.update(
        rubric=data["rubric"],
        reviewed=str(actor) in data["reviews"],
        samples=[
            {k: v for k, v in s.items() if k not in ("prediction", "split")}
            for s in data["samples"]
        ],
    )
    if len(data["reviews"]) == 2 and str(actor) not in data["reviews"]:
        result["conflicts"] = conflicts(data)
    if run.report_hash:
        result.update(
            judge_config=run.judge_config,
            rubric_version_id=run.rubric_version_id,
            human_labels_version=run.human_labels_version,
            method_version=run.method_version,
            drift_checks=[
                {k: v for k, v in row.items() if k != "actor"} for row in run.drift_checks
            ],
            holdout_keys=[s["key"] for s in data["samples"] if s["split"] == "HOLDOUT"],
        )
    return result


@router.get("/calibration-runs/{run_id}/blind-packet")
async def blind_packet(
    workspace_id: UUID, run_id: UUID, actor: Actor, session: Session, response: Response
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    await _check_actor(session, workspace_id, actor)
    run = await ReviewService(session, workspace_id).get(run_id)
    return packet(run, actor)


@router.post("/calibration-runs/{run_id}/blind-packet", status_code=201)
async def cast_ballot(
    workspace_id: UUID, run_id: UUID, payload: Ballot, actor: Actor, session: Session
) -> dict:
    await _check_actor(session, workspace_id, actor)
    await submit(ReviewService(session, workspace_id), run_id, actor, payload)
    await session.commit()
    return {"accepted": True}


@router.post("/calibration-runs/{run_id}/reviews", status_code=201)
async def review(
    workspace_id: UUID, run_id: UUID, payload: Labels, actor: Actor, session: Session
) -> dict:
    result = summary(await ReviewService(session, workspace_id).review(run_id, actor, payload))
    await session.commit()
    return result


@router.post("/calibration-runs/{run_id}/adjudicate")
async def adjudicate(
    workspace_id: UUID, run_id: UUID, payload: Labels, actor: Actor, session: Session
) -> dict:
    result = summary(await ReviewService(session, workspace_id).adjudicate(run_id, actor, payload))
    await session.commit()
    return result


@router.post("/calibration-runs/{run_id}/drift-checks", status_code=201)
async def drift(
    workspace_id: UUID, run_id: UUID, payload: Labels, actor: Actor, session: Session
) -> dict:
    result = summary(await ReviewService(session, workspace_id).check_drift(run_id, actor, payload))
    await session.commit()
    return result
