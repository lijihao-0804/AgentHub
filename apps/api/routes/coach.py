"""Server-to-server teaching integration. A browser never chooses a platform actor."""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from apps.api.coach_auth import CoachAccess, coach_access
from apps.api.dependencies import get_db_session_factory
from packages.core.workspace_rls import workspace_scope
from packages.threads.coach_binding import CoachBindings
from packages.threads.service import ThreadService

router = APIRouter(prefix="/api/v1/coach/conversations", tags=["coach"])


class Conversation(BaseModel):
    conversation_id: UUID
    thread_id: UUID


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
async def revoke_conversation(
    conversation_id: UUID, request: Request, access: Access
) -> Response:
    """Deny future access, retaining the non-reusable binding and audit evidence."""
    await CoachBindings(get_db_session_factory(request)).revoke(
        access.context, **binding_keys(access, conversation_id)
    )
    return Response(status_code=204)
