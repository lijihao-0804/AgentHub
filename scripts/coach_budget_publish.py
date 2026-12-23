"""Publish the pinned v3 Coach's output-budget upgrade. Never change the serving pin."""

import asyncio
import json
import os
import re
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.coach_version import _context_only
from packages.agent_runtime.models import Agent, AgentVersion
from packages.agent_runtime.publish import AgentPublishService
from packages.control_plane.product_control_plane import ProductControlPlaneService
from packages.control_plane.repositories import SqlAlchemyUserRepository
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.execution_context.models import PrincipalContext
from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.registry import default_adapter
from scripts.coach_publish import COACH_NAME, COACH_PROMPT_VERSION, _check_version

TARGET_TOKENS = 8192


def _published_capabilities(raw, published):
    # Compare against the publisher's effective policy only for releases which
    # actually include the new fields. Never infer them for a historical pin.
    caps = capabilities_from_mapping(raw)
    if "gateway_adapter" in published:
        from dataclasses import replace

        caps = replace(
            caps,
            gateway_adapter=caps.gateway_adapter or default_adapter(),
            reasoning_mode=caps.reasoning_mode or "default",
        )
    return caps


def _check_upgrade(source: AgentVersion, target: AgentVersion, profile_id: UUID) -> None:
    old = source.resolved_spec
    expected = {
        **old,
        "model": {**old["model"], "profile_id": str(profile_id), "max_tokens": TARGET_TOKENS},
    }
    # Compare the whole canonical snapshot, including provider egress, prompt,
    # context limits and retry policy. Python equality alone conflates True and 1.
    if (
        target.id == source.id
        or target.agent_id != source.agent_id
        or target.workspace_id != source.workspace_id
        or target.created_by != source.created_by
        or target.version_number != source.version_number + 1
        or str(profile_id) == old["model"]["profile_id"]
        or canonical_json_hash(expected) != target.resolved_spec_hash
        or not _context_only(target)
    ):
        raise ValueError("Unexpected Coach budget publication")


async def _publish(
    session: AsyncSession, settings: Settings, agent_id: UUID, version_id: UUID, spec_hash: str
) -> AgentVersion:
    # Serialize with both retried upgrades and ordinary draft edits/publications.
    agent = await session.get(Agent, agent_id, with_for_update=True)
    if agent is None or COACH_PROMPT_VERSION != 3 or agent.name != COACH_NAME:
        raise ValueError("Expected the dedicated v3 Coach")
    versions = (
        await session.scalars(
            select(AgentVersion)
            .where(
                AgentVersion.agent_id == agent_id, AgentVersion.workspace_id == agent.workspace_id
            )
            .order_by(AgentVersion.version_number)
            .limit(3)
            .with_for_update()
        )
    ).all()
    if len(versions) not in (1, 2) or not any(
        v.id == version_id and v.resolved_spec_hash == spec_hash for v in versions
    ):
        raise ValueError("Coach pin or version history mismatch")
    source, current = versions[0], versions[-1]
    marker = f"{COACH_NAME} from "
    legacy_id = UUID((agent.description or "").removeprefix(marker))
    legacy = await session.get(AgentVersion, legacy_id)
    if legacy is None or agent.description != marker + str(legacy_id):
        raise ValueError("Coach provenance mismatch")
    model = source.resolved_spec["model"]
    original_id = UUID(model["profile_id"])
    _check_version(source, legacy, original_id)
    if (
        not _context_only(source)
        or model["max_tokens"] != 3072
        or model["timeout_seconds"] != 42
        or model["retry_policy"] != {"max_attempts": 1}
        or model["fallback_chain"]
        or model["fallback_profiles"]
        or str(agent.model_profile_id) != current.resolved_spec["model"]["profile_id"]
    ):
        raise ValueError("Unexpected Coach baseline")

    actor = await SqlAlchemyUserRepository(session).get_by_id(source.created_by)
    if actor is None or not actor.is_active:
        raise ValueError("Inactive Coach publisher")
    request_id = str(uuid4())
    access = await TenantService().get_workspace_access(
        session,
        principal=PrincipalContext(
            user_id=str(source.created_by), request_id=request_id, trace_id=request_id
        ),
        workspace_id=source.workspace_id,
    )
    context = access.context
    if not {"agent_edit", "workspace_read"} <= context.permissions:
        raise PermissionError("Coach publisher permissions required")

    original = await session.get(ModelProfile, original_id, with_for_update=True)
    credential_id = UUID(model["credential_ref"])
    provider = await session.scalar(
        select(ProviderCredential.provider)
        .where(
            ProviderCredential.id == credential_id,
            ProviderCredential.workspace_id == source.workspace_id,
            ProviderCredential.enabled.is_(True),
        )
        .with_for_update()
    )
    if (
        original is None
        or original.workspace_id != source.workspace_id
        or not original.enabled
        or original.fallback_profile_id is not None
        or original.provider_credential_id != credential_id
        or provider != model["provider"]
        or original.model != model["model"]
        or float(original.temperature) != model["temperature"]
        or original.max_tokens != 3072
        or original.timeout_seconds != 42
        or _published_capabilities(original.capabilities, model["capabilities"])
        != capabilities_from_mapping(model["capabilities"])
    ):
        raise ValueError("Coach model or credential drift")

    publisher = AgentPublishService(settings=settings)
    if current.id != source.id:
        await session.get(ModelProfile, agent.model_profile_id, with_for_update=True)
        _check_upgrade(source, current, agent.model_profile_id)
    preview = await publisher.preflight(session, context, agent.id)
    if preview["resolved_spec_hash"] != current.resolved_spec_hash:
        raise ValueError("Coach draft drift")
    if current.id != source.id:
        return current

    profile = await ProductControlPlaneService().create_model_profile(
        session,
        context,
        {
            "provider_credential_id": credential_id,
            "model": model["model"],
            "temperature": original.temperature,
            "capabilities": dict(original.capabilities),
            "max_tokens": TARGET_TOKENS,
            "timeout_seconds": original.timeout_seconds,
            "fallback_profile_id": None,
            "enabled": True,
        },
    )
    await publisher.update_draft(session, context, agent.id, {"model_profile_id": profile.id})
    published = await publisher.publish(session, context, agent.id)
    target = await publisher.get_version(session, context, agent.id, published.id)
    _check_upgrade(source, target, profile.id)
    return target


async def publish_coach_budget(
    session: AsyncSession, settings: Settings, agent_id: UUID, version_id: UUID, spec_hash: str
) -> AgentVersion:
    """Accept the original pin or its verified upgrade. Never infer a pin from latest."""
    if not agent_id.int or not version_id.int or not re.fullmatch("[0-9a-f]{64}", spec_hash):
        raise ValueError("Invalid Coach pin")
    async with session.begin_nested() if session.in_transaction() else session.begin():
        # Service commits release savepoints only. The outer transaction owns
        # the row locks, profile, draft edit and immutable publication together.
        async with AsyncSession(
            bind=await session.connection(),
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ) as isolated:
            result = await _publish(isolated, settings, agent_id, version_id, spec_hash)
            await isolated.commit()
            return result


async def main() -> None:
    agent_id = UUID(os.environ["AGENTHUB_COACH_AGENT_ID"])
    version_id = UUID(os.environ["AGENTHUB_COACH_VERSION_ID"])
    spec_hash = os.environ["AGENTHUB_COACH_SPEC_HASH"]
    settings = Settings()
    engine, factory = create_database(settings.database_url, settings=settings)
    try:
        async with factory() as session:
            version = await publish_coach_budget(session, settings, agent_id, version_id, spec_hash)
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
    try:
        asyncio.run(main())
    except Exception:
        # Settings and database exception details may include credentials.
        raise SystemExit("Coach budget publication failed") from None
