from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_workspace_context
from apps.api.schemas.agents import (
    AgentCreateRequest,
    AgentDeriveResponse,
    AgentMemoryCreateRequest,
    AgentMemoryListResponse,
    AgentMemoryResponse,
    AgentPatchRequest,
    AgentPreflightResponse,
    AgentPublishResponse,
    AgentReleaseActivateRequest,
    AgentReleaseEnableRequest,
    AgentReleaseResponse,
    AgentReleaseTransitionRequest,
    AgentReleaseTransitionResponse,
    AgentResponse,
    AgentVersionResponse,
)
from packages.agent_runtime.models import Agent
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.release import AgentReleaseService, AgentReleaseState
from packages.control_plane.rbac import MANAGE_RELEASE
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.release_adapter import ReleaseQualification
from packages.memory.models import WorkspaceMemory
from packages.memory.service import MAX_PAGE_SIZE, MAX_SEARCH_LENGTH, MemoryAdminService

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/agents", tags=["agents"])
db_session_dependency = Depends(get_db_session)
context_dependency = Depends(get_workspace_context)


def _release_service() -> AgentReleaseService:
    return AgentReleaseService(release_qualification=ReleaseQualification())


def _publisher(request: Request) -> AgentPublishService:
    return AgentPublishService(settings=request.app.state.settings)


publisher_dependency = Depends(_publisher)


MemoryStatusFilter = Literal["ACTIVE", "SUPERSEDED", "INVALIDATED"]
MemoryKindFilter = Literal["FACT", "PREFERENCE", "DECISION", "CONSTRAINT"]
memory_status_query = Query(default=None, alias="status")
memory_kind_query = Query(default=None, alias="kind")
memory_search_query = Query(default=None, alias="q", max_length=MAX_SEARCH_LENGTH)
memory_limit_query = Query(default=50, ge=1, le=MAX_PAGE_SIZE)
memory_offset_query = Query(default=0, ge=0)


def _agent_response(agent: Agent) -> AgentResponse:
    return AgentResponse.model_validate(agent, from_attributes=True)


def _memory_response(memory: WorkspaceMemory) -> AgentMemoryResponse:
    response = AgentMemoryResponse.model_validate(memory, from_attributes=True)
    if memory.owner_user_id is None:
        # Sharing a statement does not grant access to its originating conversation.
        return response.model_copy(
            update={"thread_id": None, "source_run_id": None, "provenance": {}}
        )
    return response


def _release_response(
    release: AgentReleaseState, context: WorkspaceExecutionContext
) -> AgentReleaseResponse:
    return AgentReleaseResponse(
        active_version_id=release.active_version_id,
        policy_id=release.policy_id,
        last_transition=(
            AgentReleaseTransitionResponse.model_validate(release.last_transition)
            if release.last_transition is not None
            else None
        ),
        can_manage=MANAGE_RELEASE in context.permissions,
    )


@router.post("", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
async def create_agent(
    workspace_id: UUID,
    payload: AgentCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> AgentResponse:
    del workspace_id
    agent = await publisher.create_draft(
        session,
        context,
        name=payload.name,
        description=payload.description,
        system_prompt=payload.system_prompt,
        prompt_version=payload.prompt_version,
        model_profile_id=payload.model_profile_id,
        knowledge_binding_mode=payload.knowledge_binding_mode,
        model_retry_policy=payload.model_retry_policy.model_dump(),
        retrieval_config=payload.retrieval_config.model_dump(exclude_none=True),
        runtime_config=payload.runtime_config.model_dump(exclude_none=True),
    )
    return _agent_response(agent)


@router.get("", response_model=list[AgentResponse])
async def list_agents(
    workspace_id: UUID,
    published_only: bool = False,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> list[AgentResponse]:
    del workspace_id
    agents = await publisher.list_drafts(session, context, published_only=published_only)
    return [_agent_response(agent) for agent in agents]


@router.get("/{agent_id}", response_model=AgentResponse)
async def get_agent(
    workspace_id: UUID,
    agent_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> AgentResponse:
    del workspace_id
    agent = await publisher.get_draft(session, context, agent_id)
    return _agent_response(agent)


@router.patch("/{agent_id}", response_model=AgentResponse)
async def update_agent(
    workspace_id: UUID,
    agent_id: UUID,
    payload: AgentPatchRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> AgentResponse:
    del workspace_id
    values = payload.model_dump(exclude_unset=True)
    agent = await publisher.update_draft(session, context, agent_id, values)
    return _agent_response(agent)


class AgentPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_resolved_spec_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("expected_resolved_spec_hash")
    @classmethod
    def require_hash_when_present(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Omit the field for an unconditional publish")
        return value


@router.post("/{agent_id}/publish", response_model=AgentPublishResponse)
async def publish_agent(
    workspace_id: UUID,
    agent_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
    payload: AgentPublishRequest | None = None,
) -> AgentPublishResponse:
    del workspace_id
    if payload is None or payload.expected_resolved_spec_hash is None:
        published = await publisher.publish(session, context, agent_id)
    else:
        published = await publisher.publish(
            session,
            context,
            agent_id,
            expected_resolved_spec_hash=payload.expected_resolved_spec_hash,
        )
    return AgentPublishResponse(
        agent_version_id=published.id,
        agent_id=published.agent_id,
        version_number=published.version_number,
        resolved_spec_hash=published.resolved_spec_hash,
        created_at=published.created_at,
    )


@router.post("/{agent_id}/preflight", response_model=AgentPreflightResponse)
async def preflight_agent(
    workspace_id: UUID,
    agent_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> AgentPreflightResponse:
    del workspace_id
    return AgentPreflightResponse.model_validate(
        await publisher.preflight(session, context, agent_id)
    )


@router.get("/{agent_id}/versions", response_model=list[AgentVersionResponse])
async def list_agent_versions(
    workspace_id: UUID,
    agent_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> list[AgentVersionResponse]:
    del workspace_id
    versions = await publisher.list_versions(session, context, agent_id)
    return [
        AgentVersionResponse.model_validate(version, from_attributes=True) for version in versions
    ]


@router.get("/{agent_id}/release", response_model=AgentReleaseResponse)
async def get_agent_release(
    agent_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentReleaseResponse:
    release = await _release_service().get_state(session, context, agent_id)
    return _release_response(release, context)


@router.post("/{agent_id}/release/enable", response_model=AgentReleaseResponse)
async def enable_agent_release(
    agent_id: UUID,
    payload: AgentReleaseEnableRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentReleaseResponse:
    release = await _release_service().enable(
        session, context, agent_id, policy_id=payload.policy_id
    )
    return _release_response(release, context)


@router.post("/{agent_id}/release/activate", response_model=AgentReleaseResponse)
async def activate_agent_release(
    agent_id: UUID,
    payload: AgentReleaseActivateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentReleaseResponse:
    release = await _release_service().activate(
        session, context, agent_id, **payload.model_dump()
    )
    return _release_response(release, context)


@router.post("/{agent_id}/release/rollback", response_model=AgentReleaseResponse)
async def rollback_agent_release(
    agent_id: UUID,
    payload: AgentReleaseTransitionRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentReleaseResponse:
    release = await _release_service().rollback(
        session, context, agent_id, **payload.model_dump()
    )
    return _release_response(release, context)


@router.get(
    "/{agent_id}/versions/{version_id}",
    response_model=AgentVersionResponse,
)
async def get_agent_version(
    workspace_id: UUID,
    agent_id: UUID,
    version_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> AgentVersionResponse:
    del workspace_id
    return AgentVersionResponse.model_validate(
        await publisher.get_version(session, context, agent_id, version_id),
        from_attributes=True,
    )


@router.post(
    "/{agent_id}/versions/{version_id}/derive",
    response_model=AgentDeriveResponse,
)
async def derive_agent_draft(
    workspace_id: UUID,
    agent_id: UUID,
    version_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    publisher: AgentPublishService = publisher_dependency,
) -> AgentDeriveResponse:
    del workspace_id
    return AgentDeriveResponse.model_validate(
        await publisher.derive_draft_values(session, context, agent_id, version_id)
    )


__all__ = ["router"]


@router.get("/{agent_id}/memories", response_model=AgentMemoryListResponse)
async def list_agent_memories(
    workspace_id: UUID,
    agent_id: UUID,
    scope: Literal["private", "shared", "all"] = "private",
    status_filter: MemoryStatusFilter | None = memory_status_query,
    kind_filter: MemoryKindFilter | None = memory_kind_query,
    search: str | None = memory_search_query,
    limit: int = memory_limit_query,
    offset: int = memory_offset_query,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentMemoryListResponse:
    del workspace_id
    page = await MemoryAdminService().list_for_agent(
        session,
        context,
        agent_id=agent_id,
        scope=scope,
        status=status_filter,
        kind=kind_filter,
        search=search,
        limit=limit,
        offset=offset,
    )
    return AgentMemoryListResponse(
        items=[_memory_response(memory) for memory in page.items], total=page.total
    )


@router.post(
    "/{agent_id}/memories",
    response_model=AgentMemoryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_agent_memory(
    workspace_id: UUID,
    agent_id: UUID,
    payload: AgentMemoryCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentMemoryResponse:
    """Manually record a per-user memory for this agent."""

    del workspace_id
    memory = await MemoryAdminService().create(
        session,
        context,
        agent_id=agent_id,
        content=payload.content,
        kind=payload.kind,
        expires_at=payload.expires_at,
        condition=payload.condition,
        scope_tags=payload.scope_tags,
        supersedes_memory_id=payload.supersedes_memory_id,
    )
    return _memory_response(memory)


@router.post("/{agent_id}/memories/{memory_id}/invalidate", response_model=AgentMemoryResponse)
async def invalidate_agent_memory(
    workspace_id: UUID,
    agent_id: UUID,
    memory_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentMemoryResponse:
    """Stop using this memory. Not a delete -- see ADR-011."""

    del workspace_id
    memory = await MemoryAdminService().invalidate(
        session, context, agent_id=agent_id, memory_id=memory_id
    )
    return _memory_response(memory)


@router.post("/{agent_id}/memories/{memory_id}/reactivate", response_model=AgentMemoryResponse)
async def reactivate_agent_memory(
    workspace_id: UUID,
    agent_id: UUID,
    memory_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> AgentMemoryResponse:
    del workspace_id
    memory = await MemoryAdminService().reactivate(
        session, context, agent_id=agent_id, memory_id=memory_id
    )
    return _memory_response(memory)
