"""Publish Coach v3 release 3 from its budget pin. Never switch the serving pin."""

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
from packages.control_plane.models import User
from packages.control_plane.product_control_plane import ProductControlPlaneService
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.execution_context.models import PrincipalContext
from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.egress import effective_provider_base_url
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.registry import default_adapter
from scripts.coach_budget_publish import _check_upgrade
from scripts.coach_publish import COACH_NAME, COACH_PROMPT_VERSION, _check_version

_POLICY = {
    "gateway_adapter": "native",
    "reasoning_mode": "auto",
    "reasoning_modes": ["off", "low", "high"],
    "max_output_tokens": 8192,
    "stream_usage": True,
    "explicit_prompt_cache": False,
}


def _preview_spec(version: AgentVersion) -> dict:
    """Only the whole pre-gateway projection may acquire publisher defaults."""
    spec = version.resolved_spec
    model = spec["model"]
    caps = model["capabilities"]
    if _POLICY.keys().isdisjoint(caps):
        caps = dict(
            caps,
            gateway_adapter=default_adapter(),
            reasoning_mode="default",
            reasoning_modes=[],
            max_output_tokens=None,
            stream_usage=True,
            explicit_prompt_cache=False,
        )
    elif not _POLICY.keys() <= caps.keys():
        raise ValueError("Incomplete Coach gateway policy")
    return {**spec, "model": {**model, "capabilities": caps}}


def _check_target(
    source: AgentVersion, target: AgentVersion, profile_id: UUID, *, rollback: bool = False
) -> None:
    spec = source.resolved_spec
    model = spec["model"]
    expected = {
        **spec,
        "model": {
            **model,
            "profile_id": str(profile_id),
            "timeout_seconds": 90.0,
            "capabilities": {
                **model["capabilities"],
                **_POLICY,
                "gateway_adapter": "litellm" if rollback else "native",
            },
        },
    }
    if (
        target.id == source.id
        or target.agent_id != source.agent_id
        or target.workspace_id != source.workspace_id
        or target.created_by != source.created_by
        or target.version_number != (4 if rollback else 3)
        or target.spec_schema_version != source.spec_schema_version
        or canonical_json_hash(expected) != target.resolved_spec_hash
        or canonical_json_hash(target.resolved_spec) != target.resolved_spec_hash
        or not _context_only(target)
    ):
        raise ValueError("Unexpected Coach gateway publication")


async def _locked_profile(session, version):
    model = version.resolved_spec["model"]
    profile = await session.get(ModelProfile, UUID(model["profile_id"]), with_for_update=True)
    if (
        profile is None
        or profile.workspace_id != version.workspace_id
        or not profile.enabled
        or profile.fallback_profile_id is not None
        or str(profile.provider_credential_id) != model["credential_ref"]
        or profile.model != model["model"]
        or float(profile.temperature) != model["temperature"]
        or profile.max_tokens != model["max_tokens"]
        or profile.timeout_seconds != model["timeout_seconds"]
        or capabilities_from_mapping(profile.capabilities).explicit_prompt_cache
    ):
        raise ValueError("Coach profile drift")
    return profile


async def _publish(session, settings, agent_id, version_id, spec_hash, *, rollback):
    agent = await session.get(Agent, agent_id, with_for_update=True)
    if agent is None or COACH_PROMPT_VERSION != 3 or agent.name != COACH_NAME:
        raise ValueError("Expected the dedicated v3 Coach")
    versions = (
        await session.scalars(
            select(AgentVersion)
            .where(AgentVersion.agent_id == agent_id)
            .order_by(AgentVersion.version_number)
            .limit(5)
            .with_for_update()
        )
    ).all()
    if (
        len(versions) not in ((3, 4) if rollback else (2, 3))
        or not any(
            v.id == version_id and v.resolved_spec_hash == spec_hash
            for v in versions[2 if rollback else 1 :]
        )
        or any(
            v.workspace_id != agent.workspace_id
            or canonical_json_hash(v.resolved_spec) != v.resolved_spec_hash
            or v.spec_schema_version != v.resolved_spec["spec_schema_version"]
            for v in versions
        )
    ):
        raise ValueError("Coach pin or history mismatch")

    first, source = versions[:2]
    current = versions[-1]
    marker = f"{COACH_NAME} from "
    legacy_id = UUID((agent.description or "").removeprefix(marker))
    legacy = await session.get(AgentVersion, legacy_id)
    if (
        legacy is None
        or agent.description != marker + str(legacy_id)
        or canonical_json_hash(legacy.resolved_spec) != legacy.resolved_spec_hash
    ):
        raise ValueError("Coach provenance mismatch")
    original = await _locked_profile(session, first)
    baseline = await _locked_profile(session, source)
    _check_version(first, legacy, original.id)
    _check_upgrade(first, source, baseline.id)
    model = source.resolved_spec["model"]
    if (
        not _context_only(first)
        or original.max_tokens != 3072
        or baseline.max_tokens != 8192
        or baseline.timeout_seconds != 42
        or model["provider"] != "deepseek"
        or model["model"] != "deepseek-flash"
        or canonical_json_hash(model["retry_policy"]) != canonical_json_hash({"max_attempts": 1})
        or model["fallback_chain"] != []
        or model["fallback_profiles"] != []
        or canonical_json_hash(original.capabilities) != canonical_json_hash(baseline.capabilities)
        or str(agent.model_profile_id) != current.resolved_spec["model"]["profile_id"]
    ):
        raise ValueError("Unexpected Coach baseline")

    active = await session.scalar(
        select(User.is_active).where(User.id == source.created_by).with_for_update()
    )
    if not active:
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

    credential_id = baseline.provider_credential_id
    route = (
        await session.execute(
            select(ProviderCredential.provider, ProviderCredential.base_url)
            .where(
                ProviderCredential.id == credential_id,
                ProviderCredential.workspace_id == source.workspace_id,
                ProviderCredential.enabled.is_(True),
            )
            .with_for_update()
        )
    ).one_or_none()
    if (
        route is None
        or route.provider != "deepseek"
        or effective_provider_base_url(route.provider, route.base_url)
        not in ("https://api.deepseek.com", "https://api.deepseek.com/v1")
    ):
        raise ValueError("Expected official DeepSeek Flash")

    capabilities = {**baseline.capabilities, **_POLICY}
    if len(versions) >= 3:
        target_profile = await _locked_profile(session, versions[2])
        if target_profile.id in (original.id, baseline.id) or canonical_json_hash(
            target_profile.capabilities
        ) != canonical_json_hash(capabilities):
            raise ValueError("Coach gateway profile drift")
        _check_target(source, versions[2], target_profile.id)
        if rollback:
            capabilities["gateway_adapter"] = "litellm"
            if len(versions) == 4:
                recovered = await _locked_profile(session, current)
                if recovered.id in (original.id, baseline.id, target_profile.id) or (
                    canonical_json_hash(recovered.capabilities) != canonical_json_hash(capabilities)
                ):
                    raise ValueError("Coach recovery profile drift")
                _check_target(source, current, recovered.id, rollback=True)

    # Lock the current profile before inspecting it, including on replay.
    publisher = AgentPublishService(settings=settings)
    preview = await publisher.preflight(session, context, agent.id)
    expected = _preview_spec(current)
    if (
        canonical_json_hash(expected) != preview["resolved_spec_hash"]
        or canonical_json_hash(preview["resolved_spec"]) != preview["resolved_spec_hash"]
    ):
        raise ValueError("Coach draft drift")
    if len(versions) == (4 if rollback else 3):
        return current

    profile = await ProductControlPlaneService().create_model_profile(
        session,
        context,
        {
            "provider_credential_id": credential_id,
            "model": baseline.model,
            "temperature": baseline.temperature,
            "capabilities": capabilities,
            "max_tokens": 8192,
            "timeout_seconds": 90,
            "fallback_profile_id": None,
            "enabled": True,
        },
    )
    await publisher.update_draft(session, context, agent.id, {"model_profile_id": profile.id})
    published = await publisher.publish(session, context, agent.id)
    target = await publisher.get_version(session, context, agent.id, published.id)
    _check_target(source, target, profile.id, rollback=rollback)
    return target


async def publish_coach_gateway(
    session: AsyncSession,
    settings: Settings,
    agent_id: UUID,
    version_id: UUID,
    spec_hash: str,
    *,
    rollback: bool = False,
) -> AgentVersion:
    """Publish a native upgrade, or an explicit append-only legacy recovery."""
    if type(rollback) is not bool:
        raise ValueError("Invalid recovery flag")
    if rollback:
        from importlib.util import find_spec

        if find_spec("litellm") is None:
            raise ValueError("Install the legacy gateway extra before recovery")
    if not agent_id.int or not version_id.int or not re.fullmatch("[0-9a-f]{64}", spec_hash):
        raise ValueError("Invalid Coach pin")
    # Inner service commits release savepoints only, retaining the agent lock.
    async with session.begin_nested() if session.in_transaction() else session.begin():
        async with AsyncSession(
            bind=await session.connection(),
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ) as isolated:
            result = await _publish(
                isolated, settings, agent_id, version_id, spec_hash, rollback=rollback
            )
            await isolated.commit()
            return result


async def main(*, rollback: bool = False) -> None:
    pin = (
        UUID(os.environ["AGENTHUB_COACH_AGENT_ID"]),
        UUID(os.environ["AGENTHUB_COACH_VERSION_ID"]),
        os.environ["AGENTHUB_COACH_SPEC_HASH"],
    )
    settings = Settings()
    engine, factory = create_database(settings.database_url, settings=settings)
    try:
        async with factory() as session:
            result = await publish_coach_gateway(session, settings, *pin, rollback=rollback)
    finally:
        await engine.dispose()
    print(
        json.dumps(
            {
                "agent_id": str(result.agent_id),
                "version_id": str(result.id),
                "spec_hash": result.resolved_spec_hash,
            }
        )
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recover-litellm", action="store_true")
    try:
        asyncio.run(main(rollback=parser.parse_args().recover_litellm))
    except Exception:
        raise SystemExit("Coach gateway publication failed") from None
