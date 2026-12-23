"""Synthetic isolated PostgreSQL releases only. No inference."""

import asyncio
import json
from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from packages.agent_runtime import publish
from packages.agent_runtime.models import Agent
from packages.control_plane.models import OrganizationMembership, User
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.models import ModelProfile, ProviderCredential
from scripts import coach_gateway_publish as gateway
from scripts.coach_budget_publish import publish_coach_budget
from scripts.coach_publish import publish_coach
from tests.integration.test_coach_budget_publish import _pin, _state
from tests.integration.test_coach_http import TEST_DATABASE_URL, db_factory, migrated_database
from tests.integration.test_m4c_agent_runtime import _seed

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

POLICY = dict(
    gateway_adapter="native",
    reasoning_mode="auto",
    reasoning_modes=["off", "low", "high"],
    max_output_tokens=8192,
    stream_usage=True,
    explicit_prompt_cache=False,
)


async def _baseline(factory, historical=False, url="https://api.deepseek.com"):
    settings = Settings(testing=True)
    original = publish._profile_projection

    def old_projection(*args, **kwargs):
        result = original(*args, **kwargs)
        for key in POLICY:
            result["capabilities"].pop(key, None)
        return result

    with pytest.MonkeyPatch.context() as patch:
        if historical:
            patch.setattr(publish, "_profile_projection", old_projection)
        async with factory() as session:
            seed = await _seed(session, label=uuid4().hex, model="deepseek-flash")
            seed["credential"].provider = "deepseek"
            seed["credential"].base_url = url
            seed["profile"].capabilities = dict(
                tool_calling=True, streaming=True, max_context_tokens=32768
            )
            await session.commit()
            first = await publish_coach(session, settings, seed["version"].id)
            second = await publish_coach_budget(session, settings, *_pin(first))
    return settings, first, second


async def _upgrade(factory, settings, pin):
    async with factory() as session:
        return await gateway.publish_coach_gateway(session, settings, *pin)


@pytest.mark.parametrize("historical", [True, False])
async def test_only_policy_changes_concurrent_replay(db_factory, historical):
    settings, first, second = await _baseline(db_factory, historical)
    before = await _state(db_factory, second)
    assert ("gateway_adapter" not in second.resolved_spec["model"]["capabilities"]) is historical
    async with asyncio.timeout(20):
        a, b = await asyncio.gather(
            *(_upgrade(db_factory, settings, _pin(second)) for _ in range(2))
        )
    assert a.id == b.id == (await _upgrade(db_factory, settings, _pin(a))).id
    assert a.version_number == 3 and a.created_by == first.created_by
    expected = deepcopy(second.resolved_spec)
    new_id = UUID(a.resolved_spec["model"]["profile_id"])
    expected["model"].update(profile_id=str(new_id), timeout_seconds=90.0)
    expected["model"]["capabilities"].update(POLICY)
    assert (
        canonical_json_hash(expected)
        == a.resolved_spec_hash
        == canonical_json_hash(a.resolved_spec)
    )
    after = await _state(db_factory, second)
    assert after[:3] == (new_id, *before[1:3])
    assert after[4] == {**before[4], a.id: (a.resolved_spec_hash, expected)}
    assert after[3].keys() - before[3].keys() == {new_id}
    assert all(after[3][key] == value for key, value in before[3].items())
    assert after[3][new_id]["max_tokens"] == 8192
    assert after[3][new_id]["timeout_seconds"] == 90
    assert after[3][new_id]["capabilities"] == {**before[3][before[0]]["capabilities"], **POLICY}


async def test_requires_exact_second_pin(db_factory):
    settings, first, second = await _baseline(db_factory)
    before = await _state(db_factory, second)
    for pin in (
        _pin(first),
        (second.agent_id, second.id, "0" * 64),
        (second.agent_id, uuid4(), second.resolved_spec_hash),
        (uuid4(), second.id, second.resolved_spec_hash),
    ):
        with pytest.raises(ValueError):
            await _upgrade(db_factory, settings, pin)
    assert await _state(db_factory, second) == before


async def test_recover_adapter_appends_once_without_changing_prior_turns(db_factory):
    settings, _, second = await _baseline(db_factory, historical=True)
    third = await _upgrade(db_factory, settings, _pin(second))
    before = await _state(db_factory, second)

    async def recover(version):
        async with db_factory() as session:
            return await gateway.publish_coach_gateway(
                session, settings, *_pin(version), rollback=True
            )

    with pytest.raises(ValueError):
        await recover(second)
    fourth = await recover(third)
    assert (await recover(third)).id == (await recover(fourth)).id == fourth.id
    assert fourth.version_number == 4
    expected = deepcopy(third.resolved_spec)
    expected["model"]["profile_id"] = fourth.resolved_spec["model"]["profile_id"]
    expected["model"]["capabilities"]["gateway_adapter"] = "litellm"
    assert fourth.resolved_spec == expected
    with pytest.raises(ValueError):
        await _upgrade(db_factory, settings, _pin(third))
    assert (await _state(db_factory, second))[4] == {
        **before[4],
        fourth.id: (fourth.resolved_spec_hash, expected),
    }


@pytest.mark.parametrize(
    "change", ["inactive", "permission", "draft", "profile", "endpoint", "replay"]
)
async def test_refuse_drift(db_factory, change):
    settings, _, second = await _baseline(db_factory, historical=True)
    if change == "replay":
        await _upgrade(db_factory, settings, _pin(second))
    async with db_factory() as session:
        if change == "inactive":
            actor = await session.get(User, second.created_by)
            actor.is_active = False
        elif change == "permission":
            await session.execute(
                delete(OrganizationMembership).where(
                    OrganizationMembership.user_id == second.created_by
                )
            )
        elif change == "draft":
            agent = await session.get(Agent, second.agent_id)
            agent.system_prompt += " drift"
        elif change == "endpoint":
            credential = await session.get(
                ProviderCredential, UUID(second.resolved_spec["model"]["credential_ref"])
            )
            credential.base_url = "https://api.deepseek.com/v1"
        else:
            agent = await session.get(Agent, second.agent_id)
            profile = await session.get(ModelProfile, agent.model_profile_id)
            profile.timeout_seconds = 43
        await session.commit()
    before = await _state(db_factory, second)
    with pytest.raises((ValueError, PermissionError, AgentHubError)):
        await _upgrade(db_factory, settings, _pin(second))
    assert await _state(db_factory, second) == before


async def test_reject_even_pinned_proxy(db_factory):
    settings, _, second = await _baseline(db_factory, url="https://api.deepseek.com.example.org")
    with pytest.raises(ValueError, match="official"):
        await _upgrade(db_factory, settings, _pin(second))


@pytest.mark.parametrize("change", ["budget", "reasoning", "usage"])
async def test_historical_preview_rejects_rehashed_drift(db_factory, monkeypatch, change):
    settings, _, second = await _baseline(db_factory, historical=True)
    before = await _state(db_factory, second)
    original = publish.AgentPublishService.preflight

    async def drift(self, session, context, agent_id):
        preview = await original(self, session, context, agent_id)
        spec = preview["resolved_spec"]
        if change == "budget":
            spec["runtime"]["context_budget"]["reserved_output_tokens"] = 1
        elif change == "reasoning":
            spec["model"]["capabilities"]["reasoning_mode"] = "auto"
        else:
            spec["model"]["capabilities"]["stream_usage"] = 1
        preview["resolved_spec_hash"] = canonical_json_hash(spec)
        return preview

    monkeypatch.setattr(publish.AgentPublishService, "preflight", drift)
    with pytest.raises(ValueError, match="Coach draft drift"):
        await _upgrade(db_factory, settings, _pin(second))
    assert await _state(db_factory, second) == before


async def test_outer_transaction_can_undo_release(db_factory):
    settings, _, second = await _baseline(db_factory, url=None)
    before = await _state(db_factory, second)
    async with db_factory() as session:
        await session.begin()
        result = await gateway.publish_coach_gateway(session, settings, *_pin(second))
        assert result.version_number == 3
        await session.rollback()
    assert await _state(db_factory, second) == before


async def test_rollback_after_publish_commit(db_factory, monkeypatch):
    settings, _, second = await _baseline(db_factory)
    before = await _state(db_factory, second)
    original = publish.AgentPublishService.publish
    completed = []

    async def drift(self, session, context, agent_id):
        await self.update_draft(session, context, agent_id, {"system_prompt": "changed"})
        result = await original(self, session, context, agent_id)
        completed.append(result.id)
        return result

    monkeypatch.setattr(publish.AgentPublishService, "publish", drift)
    with pytest.raises(ValueError, match="Unexpected Coach gateway publication"):
        await _upgrade(db_factory, settings, _pin(second))
    assert len(completed) == 1
    assert await _state(db_factory, second) == before


async def test_cli_outputs_only_committed_pin(db_factory, monkeypatch, capsys):
    settings, _, second = await _baseline(db_factory, historical=True)
    engine = AsyncMock()
    monkeypatch.setattr(gateway, "Settings", lambda: settings)
    monkeypatch.setattr(gateway, "create_database", lambda *a, **kw: (engine, db_factory))
    for key, value in zip(("AGENT_ID", "VERSION_ID", "SPEC_HASH"), _pin(second), strict=True):
        monkeypatch.setenv("AGENTHUB_COACH_" + key, str(value))
    capsys.readouterr()
    await gateway.main()
    output = capsys.readouterr()
    engine.dispose.assert_awaited_once()
    target = await _upgrade(db_factory, settings, _pin(second))
    assert output.err == "" and len(output.out.splitlines()) == 1
    assert json.loads(output.out) == dict(
        agent_id=str(second.agent_id),
        version_id=str(target.id),
        spec_hash=target.resolved_spec_hash,
    )
