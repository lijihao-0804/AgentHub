"""Publish the dedicated Coach once with python -m scripts.coach_publish."""

import asyncio
import json
import os
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import Agent, AgentVersion
from packages.agent_runtime.publish import AgentPublishService
from packages.control_plane.repositories import SqlAlchemyUserRepository
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.execution_context.models import PrincipalContext

COACH_NAME = "InterviewForge Coach"
COACH_PROMPT_VERSION = 1
COACH_SYSTEM_PROMPT = (
    "你是编程学习教练。结合本次对话回答问题，循序渐进地解释思路，"
    "必要时先询问缺失信息。不要声称能访问其他会话、学习记录或执行代码。"
)
COACH_RUNTIME_CONFIG = {"memory": {"long_term_memory": False, "thread_history_search": False}}


def _check_version(version: AgentVersion, source: AgentVersion, profile_id: UUID) -> None:
    spec = version.resolved_spec
    runtime = spec["runtime"]
    # The publisher omits a memory block with both switches disabled.
    if (
        version.agent_id == source.agent_id
        or version.workspace_id != source.workspace_id
        or version.created_by != source.created_by
        or version.version_number != 1
        or canonical_json_hash(spec) != version.resolved_spec_hash
        or spec["model"]["profile_id"] != str(profile_id)
        or spec["prompt"]
        != {
            "system_prompt": COACH_SYSTEM_PROMPT,
            "prompt_version": COACH_PROMPT_VERSION,
        }
        or spec["tools"] != []
        or spec["retrieval"]["knowledge_bindings"] != []
        or spec["retrieval"]["knowledge_binding_mode"] != "PINNED"
        or "wiki_binding" in spec
        or "worker_model" in spec
        or runtime.get("memory", {}) not in ({}, COACH_RUNTIME_CONFIG["memory"])
        or any(
            runtime.get(key)
            for key in (
                "summary_policy",
                "subagents",
                "research_subagents",
                "working_state_enabled",
                "tool_output_offload",
            )
        )
    ):
        raise ValueError("Unexpected Coach publication")


async def _publish(session: AsyncSession, settings: Settings, source: AgentVersion) -> AgentVersion:
    profile_id = UUID(source.resolved_spec["model"]["profile_id"])
    actor = await SqlAlchemyUserRepository(session).get_by_id(source.created_by)
    if actor is None or not actor.is_active:
        raise ValueError("Inactive legacy publisher")
    request_id = str(uuid4())
    access = await TenantService().get_workspace_access(
        session,
        principal=PrincipalContext(
            user_id=str(source.created_by), request_id=request_id, trace_id=request_id
        ),
        workspace_id=source.workspace_id,
    )
    context = access.context
    if not {"agent_create", "agent_edit", "workspace_read"} <= context.permissions:
        raise PermissionError("Coach publisher permissions required")
    publisher = AgentPublishService(settings=settings)
    marker = f"InterviewForge Coach v{COACH_PROMPT_VERSION} from {source.id}"
    existing = (
        await session.scalars(
            select(Agent)
            .where(
                Agent.workspace_id == source.workspace_id,
                (Agent.description == marker) | (Agent.name == COACH_NAME),
            )
            .with_for_update()
        )
    ).one_or_none()
    if existing is None:
        draft = await publisher.create_draft(
            session,
            context,
            name=COACH_NAME,
            description=marker,
            system_prompt=COACH_SYSTEM_PROMPT,
            prompt_version=COACH_PROMPT_VERSION,
            model_profile_id=profile_id,
            knowledge_binding_mode="PINNED",
            model_retry_policy={"max_attempts": 1},
            runtime_config=COACH_RUNTIME_CONFIG,
        )
        if draft.id == source.agent_id:
            raise ValueError("Cannot publish over legacy agent")
        published = await publisher.publish(session, context, draft.id)
        version = await publisher.get_version(session, context, draft.id, published.id)
    else:
        if (
            existing.id == source.agent_id
            or existing.description != marker
            or existing.name != COACH_NAME
            or existing.model_profile_id != profile_id
        ):
            raise ValueError("Coach identity conflict")
        version = (
            await session.scalars(
                select(AgentVersion).where(
                    AgentVersion.workspace_id == source.workspace_id,
                    AgentVersion.agent_id == existing.id,
                )
            )
        ).one()
    _check_version(version, source, profile_id)
    return version


async def publish_coach(
    session: AsyncSession, settings: Settings, legacy_version_id: UUID
) -> AgentVersion:
    # Serialize retries on the immutable source. Service commits release only
    # savepoints, so a failed publish cannot leave a draft or release the lock.
    async with session.begin_nested() if session.in_transaction() else session.begin():
        source = await session.scalar(
            select(AgentVersion).where(AgentVersion.id == legacy_version_id).with_for_update()
        )
        if source is None:
            raise ValueError("Legacy version not found")
        async with AsyncSession(
            bind=await session.connection(),
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ) as isolated:
            return await _publish(isolated, settings, source)


async def main() -> None:
    legacy_id = UUID(os.environ["AGENTHUB_COACH_LEGACY_VERSION_ID"])
    settings = Settings()
    engine, factory = create_database(settings.database_url, settings=settings)
    try:
        async with factory() as session:
            version = await publish_coach(session, settings, legacy_id)
    finally:
        await engine.dispose()
    print(
        json.dumps(
            {
                "agent_id": str(version.agent_id),
                "version_id": str(version.id),
                "spec_hash": version.resolved_spec_hash,
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
