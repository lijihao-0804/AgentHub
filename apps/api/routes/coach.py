"""Server-to-server teaching integration. A browser never chooses a platform actor."""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.coach_turns import submit_coach_turn
from apps.api.dependencies import get_db_session_factory
from apps.api.run_stream_response import run_admission
from packages.core.workspace_rls import workspace_scope
from packages.threads.coach_binding import CoachBindings
from packages.threads.service import ThreadService

router = APIRouter(prefix="/api/v1/coach/conversations", tags=["coach"])


class Conversation(BaseModel):
    conversation_id: UUID
    thread_id: UUID


class CoachTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    input_text: str = Field(min_length=1, max_length=12_000)
    client_token: str = Field(pattern=r"^[a-f0-9]{32}$")


async def scoped_access(
    access: Annotated[CoachAccess, Depends(coach_access)],
) -> AsyncIterator[CoachAccess]:
    with workspace_scope(access.context):
        yield access


Access = Annotated[CoachAccess, Depends(scoped_access, scope="request")]


def binding_keys(access: CoachAccess, conversation_id: UUID) -> dict[str, UUID]:
    return {
        "subject_id": access.subject_id,
        "agent_id": access.agent_id,
        "conversation_id": conversation_id,
    }


@router.put("/{conversation_id}")
async def open_conversation(
    conversation_id: UUID, request: Request, access: Access
) -> Conversation:
    factory = get_db_session_factory(request)
    bindings = CoachBindings(factory)
    keys = binding_keys(access, conversation_id)
    # Reserve before creation. The stored thread id also recovers a lost
    # create response without creating a second history or changing owners.
    thread_id = await bindings.reserve(access.context, **keys)
    await ThreadService(factory).create_thread(
        access.context, agent_id=access.agent_id, thread_id=thread_id, title="Learning session"
    )
    await bindings.require(access.context, **keys)
    return Conversation(conversation_id=conversation_id, thread_id=thread_id)


@router.delete("/{conversation_id}", status_code=204, response_class=Response)
async def revoke_conversation(conversation_id: UUID, request: Request, access: Access) -> Response:
    """Deny future access, retaining the non-reusable binding and audit evidence."""
    await CoachBindings(get_db_session_factory(request)).revoke(
        access.context, **binding_keys(access, conversation_id)
    )
    return Response(status_code=204)


@router.post(
    "/{conversation_id}/turns/stream",
    dependencies=[run_admission],
    response_class=StreamingResponse,
)
async def stream_turn(
    conversation_id: UUID, payload: CoachTurn, request: Request, access: Access
) -> StreamingResponse:
    thread_id = await CoachBindings(get_db_session_factory(request)).require(
        access.context, **binding_keys(access, conversation_id)
    )
    return await submit_coach_turn(
        request=request,
        access=access,
        thread_id=thread_id,
        input_text=payload.input_text,
        client_token=payload.client_token,
    )
