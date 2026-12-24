"""Workspace-authorized, opt-in audit of an actual evaluation run."""

from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import Field, StrictBool

from apps.api.routes.judge_calibration import Actor, Session
from packages.evaluation.blind_review import Frozen, PairVote, Vote
from packages.evaluation.run_reviews import MAX_CASES, RunReviewService

router = APIRouter(
    prefix="/api/v1/workspaces/{workspace_id}/evaluation/runs/{run_id}/blind-review",
    tags=["evaluation"],
)


class Assign(Frozen):
    reviewers: tuple[UUID, UUID]
    adjudicator: UUID
    pairwise: StrictBool = False


class Ballot(Frozen):
    packet_hash: str = Field(pattern="^[0-9a-f]{64}$")
    votes: tuple[Vote, ...] | tuple[PairVote, ...] = Field(min_length=1, max_length=MAX_CASES)


@router.get("")
async def status(
    workspace_id: UUID, run_id: UUID, actor: Actor, session: Session, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    return await RunReviewService(session, workspace_id, actor).status(run_id)


@router.post("", status_code=201)
async def assign(workspace_id: UUID, run_id: UUID, payload: Assign, actor: Actor, session: Session):
    result = await RunReviewService(session, workspace_id, actor).create(
        run_id, payload.reviewers, payload.adjudicator, pairwise=payload.pairwise
    )
    await session.commit()
    return result


@router.get("/packet")
async def packet(
    workspace_id: UUID, run_id: UUID, actor: Actor, session: Session, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    return await RunReviewService(session, workspace_id, actor).packet(run_id)


@router.post("/votes")
async def vote(workspace_id: UUID, run_id: UUID, payload: Ballot, actor: Actor, session: Session):
    result = await RunReviewService(session, workspace_id, actor).vote(
        run_id, payload.packet_hash, payload.votes
    )
    await session.commit()
    return result
