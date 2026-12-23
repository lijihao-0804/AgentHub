"""Isolated PostgreSQL only. No inference or credential material is required."""

import asyncio
import json
from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import Agent, AgentVersion
from packages.agent_runtime.publish import AgentPublishService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.model_gateway.models import ModelProfile, ProviderCredential
from scripts import coach_budget_publish as budget
from scripts.coach_publish import publish_coach
from tests.integration.test_coach_http import TEST_DATABASE_URL, db_factory, migrated_database
from tests.integration.test_m4c_agent_runtime import _seed

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _baseline(factory):
    settings = Settings(testing=True)
    async with factory() as session:
        seed = await _seed(session, label=uuid4().hex)
        seed["profile"].capabilities = {"tool_calling": True, "max_context_tokens": 32768}
        await session.commit()
        source = await publish_coach(session, settings, seed["version"].id)
    return settings, source


def _pin(version):
    return version.agent_id, version.id, version.resolved_spec_hash


async def _state(factory, source):
    async with factory() as session:
        draft = await session.get(Agent, source.agent_id)
        profiles = (
            await session.scalars(
                select(ModelProfile).where(ModelProfile.workspace_id == source.workspace_id)
            )
        ).all()
        versions = (
            await session.scalars(
                select(AgentVersion).where(AgentVersion.agent_id == source.agent_id)
            )
        ).all()
        return (
            draft.model_profile_id,
            draft.system_prompt,
            draft.active_version_id,
            {
                p.id: {c.name: getattr(p, c.name) for c in ModelProfile.__table__.columns}
                for p in profiles
            },
            {v.id: (v.resolved_spec_hash, v.resolved_spec) for v in versions},
        )


async def test_concurrent_retries_only_change_budget_and_profile(db_factory):
    settings, source = await _baseline(db_factory)
    before = await _state(db_factory, source)

    async def upgrade(pin):
        async with db_factory() as session:
            return await budget.publish_coach_budget(session, settings, *pin)

    async with asyncio.timeout(20):
        a, b = await asyncio.gather(upgrade(_pin(source)), upgrade(_pin(source)))
    assert a.id == b.id == (await upgrade(_pin(a))).id
    assert a.agent_id == source.agent_id and a.version_number == 2
    assert a.created_by == source.created_by and a.workspace_id == source.workspace_id
    expected = deepcopy(source.resolved_spec)
    old_id = UUID(expected["model"]["profile_id"])
    new_id = UUID(a.resolved_spec["model"]["profile_id"])
    assert new_id != old_id and expected["model"]["max_tokens"] == 3072
    assert expected["model"]["timeout_seconds"] == 42
    expected["model"].update(profile_id=str(new_id), max_tokens=8192)
    assert canonical_json_hash(expected) == a.resolved_spec_hash
    assert canonical_json_hash(a.resolved_spec) == a.resolved_spec_hash
    after = await _state(db_factory, source)
    assert after[:3] == (new_id, *before[1:3])
    assert after[4] == {**before[4], a.id: (a.resolved_spec_hash, expected)}
    assert after[3].keys() - before[3].keys() == {new_id}
    assert all(after[3][key] == values for key, values in before[3].items())
    for key, value in before[3][old_id].items():
        if key not in {"id", "created_at", "updated_at", "max_tokens"}:
            assert after[3][new_id][key] == value
    assert after[3][new_id]["max_tokens"] == 8192


async def test_pin_mismatch_never_falls_back_to_latest(db_factory):
    settings, source = await _baseline(db_factory)
    before = await _state(db_factory, source)
    for index, bad in enumerate((uuid4(), uuid4(), "0" * 64)):
        pin = list(_pin(source))
        pin[index] = bad
        async with db_factory() as session:
            with pytest.raises(ValueError):
                await budget.publish_coach_budget(session, settings, *pin)
    assert await _state(db_factory, source) == before


@pytest.mark.parametrize("drift", ["draft", "profile", "provider", "retry"])
async def test_rejects_mutable_drift_even_on_replay(db_factory, drift):
    settings, source = await _baseline(db_factory)
    async with db_factory() as session:
        if drift == "retry":
            await budget.publish_coach_budget(session, settings, *_pin(source))
        model = source.resolved_spec["model"]
        if drift == "draft":
            agent = await session.get(Agent, source.agent_id)
            agent.system_prompt += " unexpected edit"
        elif drift == "provider":
            credential = await session.get(ProviderCredential, UUID(model["credential_ref"]))
            credential.provider = "other"
        else:
            profile = await session.get(ModelProfile, UUID(model["profile_id"]))
            profile.timeout_seconds = 43
        await session.commit()
    before = await _state(db_factory, source)
    async with db_factory() as session:
        with pytest.raises(ValueError):
            await budget.publish_coach_budget(session, settings, *_pin(source))
    assert await _state(db_factory, source) == before


async def test_bad_persisted_release_rolls_back_all_service_commits(db_factory, monkeypatch):
    settings, source = await _baseline(db_factory)
    before = await _state(db_factory, source)
    original = AgentPublishService.publish
    published = []

    async def publish_changed_prompt(self, session, context, agent_id):
        await self.update_draft(session, context, agent_id, {"system_prompt": "unexpected"})
        result = await original(self, session, context, agent_id)
        published.append(result.id)
        return result

    monkeypatch.setattr(AgentPublishService, "publish", publish_changed_prompt)
    async with db_factory() as session:
        with pytest.raises(ValueError, match="Unexpected Coach budget publication"):
            await budget.publish_coach_budget(session, settings, *_pin(source))
    assert len(published) == 1
    assert await _state(db_factory, source) == before


async def test_caller_transaction_retains_rollback_control(db_factory):
    settings, source = await _baseline(db_factory)
    before = await _state(db_factory, source)
    async with db_factory() as session:
        await session.begin()
        target = await budget.publish_coach_budget(session, settings, *_pin(source))
        assert await session.get(AgentVersion, target.id) is not None
        await session.rollback()
    assert await _state(db_factory, source) == before


async def test_cli_prints_only_committed_pin(db_factory, monkeypatch, capsys):
    settings, source = await _baseline(db_factory)
    engine = AsyncMock()
    monkeypatch.setattr(budget, "Settings", lambda: settings)
    monkeypatch.setattr(budget, "create_database", lambda *a, **kw: (engine, db_factory))
    for field, value in zip(("AGENT_ID", "VERSION_ID", "SPEC_HASH"), _pin(source), strict=True):
        monkeypatch.setenv("AGENTHUB_COACH_" + field, str(value))
    capsys.readouterr()
    await budget.main()
    output = capsys.readouterr().out
    engine.dispose.assert_awaited_once()
    async with db_factory() as session:
        target = await session.scalar(
            select(AgentVersion).where(
                AgentVersion.agent_id == source.agent_id, AgentVersion.version_number == 2
            )
        )
    assert len(output.splitlines()) == 1
    assert json.loads(output) == {
        "agent_id": str(source.agent_id),
        "version_id": str(target.id),
        "spec_hash": target.resolved_spec_hash,
    }
