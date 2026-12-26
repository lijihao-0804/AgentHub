"""Confirm a preview across independent transactions and replay the stored version."""

from decimal import Decimal
from uuid import uuid4

import pytest

from apps.api.routes.agents import AgentPublishRequest, preflight_agent, publish_agent
from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.publish import AgentPublishService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.models import ModelProfile
from tests.integration.test_m4a_publish import (
    create_base,
    db_factory,
    migrated_database,
    pytestmark,
)

__all__ = ["db_factory", "migrated_database", "pytestmark"]


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["prompt", "profile"])
async def test_confirmed_preview_rejects_drift_and_replays_frozen_version(db_factory, drift):
    publisher = AgentPublishService()
    async with db_factory() as session:
        base = await create_base(session, f"preview-{uuid4().hex}", materialize_snapshot=False)
        context = base["context"]
        workspace_id = base["workspace_id"]
        profile_id = base["profile_id"]
        agent = await publisher.create_draft(
            session,
            context,
            name="Preview confirmation",
            system_prompt="Original prompt.",
            model_profile_id=profile_id,
        )
        agent_id = agent.id

    async def preview():
        async with db_factory() as session:
            return await preflight_agent(workspace_id, agent_id, context, session, publisher)

    async def confirm(report):
        payload = AgentPublishRequest(expected_resolved_spec_hash=report.resolved_spec_hash)
        async with db_factory() as session:
            return await publish_agent(
                workspace_id, agent_id, context, session, publisher, payload=payload
            )

    original = await preview()
    async with db_factory() as session:
        if drift == "prompt":
            await publisher.update_draft(
                session, context, agent_id, {"system_prompt": "Reviewed prompt."}
            )
        else:
            # This changes a resolved dependency without touching the agent row.
            profile = await session.get(ModelProfile, profile_id)
            assert profile is not None
            profile.timeout_seconds = Decimal("17")
            await session.commit()

    with pytest.raises(AgentHubError) as rejected:
        await confirm(original)
    assert (rejected.value.status_code, rejected.value.code) == (409, "AGENT_PREFLIGHT_STALE")
    async with db_factory() as session:
        assert await publisher.list_versions(session, context, agent_id) == []

    reviewed = await preview()
    if drift == "profile":
        assert reviewed.draft_updated_at == original.draft_updated_at
    assert reviewed.resolved_spec_hash != original.resolved_spec_hash
    assert reviewed.resolved_spec_hash == canonical_json_hash(reviewed.resolved_spec)
    first = await confirm(reviewed)
    assert first.version_number == 1
    assert first.resolved_spec_hash == reviewed.resolved_spec_hash

    async with db_factory() as session:
        profile = await session.get(ModelProfile, profile_id)
        assert profile is not None
        profile.timeout_seconds = Decimal("12")
        await session.commit()
        await publisher.update_draft(
            session, context, agent_id, {"system_prompt": "Subsequent prompt."}
        )
    latest = await preview()
    second = await confirm(latest)
    assert second.version_number == 2
    assert second.resolved_spec_hash == latest.resolved_spec_hash != first.resolved_spec_hash

    # Reload from PostgreSQL, outside both publishers' SQLAlchemy identity maps.
    async with db_factory() as session:
        version = await publisher.get_version(session, context, agent_id, first.agent_version_id)
        assert version.resolved_spec == reviewed.resolved_spec
        assert version.resolved_spec_hash == first.resolved_spec_hash
        replay = verified_agent_spec(version)
        expected_prompt = "Reviewed prompt." if drift == "prompt" else "Original prompt."
        assert replay.system_prompt == expected_prompt
        assert replay.model_plan.primary.timeout_seconds == (17 if drift == "profile" else 30)
        current = await publisher.get_version(session, context, agent_id, second.agent_version_id)
        assert current.resolved_spec == latest.resolved_spec
        current_plan = verified_agent_spec(current)
        assert current_plan.system_prompt == "Subsequent prompt."
        assert current_plan.model_plan.primary.timeout_seconds == 12
