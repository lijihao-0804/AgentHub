"""Recover lost receipt headers without replaying the input or dispatching work."""

from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from apps.api.coach_revocation import pin_delivery
from apps.api.dependencies import get_db_session_factory
from apps.api.routes.coach import Access, binding_keys
from packages.agent_runtime.coach_scope import resolve_coach_turn
from packages.threads.coach_binding import CoachBindings

router = APIRouter(prefix="/api/v1/coach/conversations", tags=["coach"])


class ReceiptKey(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    client_token: str = Field(pattern="^[a-f0-9]{32}$", repr=False)


class TurnReceipt(BaseModel):
    run_id: UUID
    turn_id: UUID
    thread_id: UUID


@router.post("/{conversation_id}/turns/resolve")
async def resolve_receipt(
    conversation_id: UUID, payload: ReceiptKey, request: Request, response: Response, access: Access
) -> TurnReceipt:
    """A missing link is inconclusive. Never authorize a refund or new run from a 404."""
    factory = get_db_session_factory(request)
    bindings = CoachBindings(factory)
    keys = binding_keys(access, conversation_id)
    thread_id = await bindings.require(access.context, **keys)
    run_id, turn_id = await resolve_coach_turn(
        factory,
        access.context,
        thread_id=thread_id,
        agent_id=access.agent_id,
        client_token=payload.client_token,
    )
    await bindings.require(access.context, **keys)
    pin_delivery(request, access, conversation_id, thread_id, run_id=run_id, turn_id=turn_id)
    response.headers["Cache-Control"] = "no-store"
    return TurnReceipt(thread_id=thread_id, run_id=run_id, turn_id=turn_id)
