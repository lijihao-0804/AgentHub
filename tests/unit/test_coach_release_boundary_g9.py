"""Offline release checks for the two deployed snapshot shapes and the new Coach."""

import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation, requires_deep_answer
from apps.api.coach_version import require_coach_version
from packages.agent_runtime.context_budget import ContextBudgetPolicy
from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.presentation import PresentationParser
from packages.agent_runtime.publish import _resolved_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota_policy import ProfileBound
from packages.model_gateway import timing
from packages.model_gateway.adapters.openai_compatible.request import build_request
from packages.model_gateway.adapters.openai_compatible.response import parse_choice
from packages.model_gateway.adapters.openai_compatible.streaming import stream_response
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.quota import _price_source
from scripts.coach_budget_publish import _check_upgrade
from scripts.coach_gateway_publish import _check_target, _preview_spec
from tests.unit.test_provider_egress_binding import (
    _agent,
    _context,
    _credential,
    _egress,
    _resolved_profile,
)


@pytest.fixture
def releases(monkeypatch):
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "native")
    workspace, actor = uuid4(), uuid4()
    base = _resolved_profile(workspace_id=workspace, credential_id=uuid4(), model="deepseek-flash")
    agent = _agent(workspace_id=workspace, model_profile_id=base.id)
    versions = []
    for number, limit, timeout in ((1, 3072, 42), (2, 8192, 42), (3, 8192, 90)):
        caps = base.capabilities
        if number == 3:
            caps = replace(
                caps,
                gateway_adapter="native",
                reasoning_mode="auto",
                reasoning_modes=("off", "low", "high"),
                max_output_tokens=8192,
            )
        profile = replace(
            base, id=uuid4(), max_tokens=limit, timeout_seconds=Decimal(timeout), capabilities=caps
        )
        spec = _resolved_spec(
            agent=agent,
            settings=Settings.model_construct(),
            bindings=(),
            tools=(),
            model=(
                (profile,),
                {profile.id: "deepseek"},
                {profile.id: _egress("https://api.deepseek.com/v1")},
            ),
        )
        if number < 3:
            # a9411664 projected only these five fields for this non-adaptive profile.
            raw = spec["model"]["capabilities"]
            spec["model"]["capabilities"] = {
                k: raw[k]
                for k in (
                    "tool_calling",
                    "streaming",
                    "structured_output",
                    "vision",
                    "max_context_tokens",
                )
            }
        versions.append(
            AgentVersion(
                id=uuid4(),
                agent_id=agent.id,
                workspace_id=workspace,
                created_by=actor,
                version_number=number,
                resolved_spec=spec,
                resolved_spec_hash=canonical_json_hash(spec),
                spec_schema_version=spec["spec_schema_version"],
            )
        )
    return versions


def test_release_preserves_budget_history_and_context(releases):
    first, old, new = releases
    specs = [verified_agent_spec(v) for v in releases]
    profiles = [s.model_plan.primary for s in specs]
    _check_upgrade(first, old, profiles[1].id)
    _check_target(old, new, profiles[2].id)
    assert [ContextBudgetPolicy(s).effective_reserved_output_tokens for s in specs] == [
        3072,
        8192,
        8192,
    ]
    assert [p.timeout_seconds for p in profiles] == [42, 42, 90]
    assert canonical_json_hash(_preview_spec(old)) != old.resolved_spec_hash
    assert canonical_json_hash(_preview_spec(new)) == new.resolved_spec_hash
    assert all(canonical_json_hash(v.resolved_spec) == v.resolved_spec_hash for v in releases)


@pytest.mark.asyncio
async def test_pin_cutover_requires_explicit_replay_for_both_older_releases(releases, monkeypatch):
    first, old, new = releases
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    access = SimpleNamespace(context=_context(new.workspace_id), agent_id=new.agent_id)

    def pin(version, prefix=""):
        monkeypatch.setenv(f"AGENTHUB_COACH_{prefix}VERSION_ID", str(version.id))
        monkeypatch.setenv(f"AGENTHUB_COACH_{prefix}SPEC_HASH", version.resolved_spec_hash)

    pin(old)
    pin(first, "REPLAY_")
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_PINS", "")
    with pytest.raises(AgentHubError) as caught:
        await require_coach_version(factory, access, new.id)
    assert caught.value.code == "COACH_NOT_CONFIGURED"
    pin(new)
    pin(old, "REPLAY_")
    with pytest.raises(AgentHubError):
        await require_coach_version(factory, access, first.id, attached_replay=True)
    monkeypatch.setenv("AGENTHUB_COACH_REPLAY_PINS", f"{first.id}:{first.resolved_spec_hash}")
    for version in releases:
        session.scalar = AsyncMock(return_value=version)
        if version is not new:
            with pytest.raises(AgentHubError):
                await require_coach_version(factory, access, version.id)
        await require_coach_version(factory, access, version.id, attached_replay=version is not new)


@pytest.mark.asyncio
async def test_old_price_attestation_cannot_cover_new_stream_even_with_same_output(releases):
    old, new = [verified_agent_spec(v).model_plan.primary for v in releases[1:]]
    bound = ProfileBound(
        profile_id=old.id,
        credential_id=old.provider_credential_id,
        provider=old.provider,
        model=old.model,
        max_tokens=old.max_tokens,
        max_context_tokens=64000,
        temperature=old.temperature,
        timeout_seconds=old.timeout_seconds,
        operation="stream",
        tokens=64000,
        cost_micros=100,
        basis_identity="synthetic",
    )
    request = ModelRequest((ModelMessage("user", "synthetic"),))

    async def check(attestation, profile):
        resolve = _price_source(SimpleNamespace(bounds=[attestation], currency="USD"))
        return await resolve(_context(profile.workspace_id), profile, request, "deepseek", "stream")

    assert await check(bound, old) is not None
    assert await check(bound, new) is None
    moved = bound.model_copy(update={"profile_id": new.id})
    assert await check(moved, new) is None
    assert await check(moved.model_copy(update={"timeout_seconds": Decimal(90)}), new) is not None


@pytest.mark.asyncio
async def test_wire_content_timestamp_cannot_stand_in_for_visible_answer(monkeypatch):
    clock = iter((0.0, 0.1, 0.2, 0.8))
    monkeypatch.setattr(timing, "time", SimpleNamespace(perf_counter=lambda: next(clock)))
    metrics = timing.GatewayTiming(None, 0.0, operation="stream")
    metrics.begin("native")
    parser = PresentationParser(("binary_search",))
    delivered = []

    async def source():
        for chunk in (
            {"reasoning_content": "hidden"},
            {"content": "[[view:binary_search]]\n"},
            {"content": "answer"},
        ):
            data = json.dumps({"choices": [{"delta": chunk}]})
            yield f"data: {data}\n\n".encode()
        yield b"data: [DONE]\n\n"

    # Only the native stream has validated a complete delta and can stamp it.
    credential = _credential(workspace_id=uuid4(), base_url=None)
    profile = _resolved_profile(workspace_id=credential.workspace_id, credential_id=credential.id)
    response = httpx.Response(200, content=source())
    with metrics.bind():
        async for event in stream_response(response, profile, credential):
            if event.message_delta:
                delivered.append(parser.feed(event.message_delta))
    assert delivered == ["", "answer"]
    assert metrics.values["first_reasoning_ms"] == 100
    # This is a provider metric. Only the third chunk actually reaches IF.
    assert metrics.values["first_content_ms"] == 200


@pytest.mark.parametrize("operation", [None, "generate"])
def test_non_streaming_or_unknown_operation_has_no_delta_timestamps(operation):
    metrics = timing.GatewayTiming(None, 0.0, operation=operation)
    metrics.begin("native")
    message = {"reasoning_content": "hidden", "content": "answer"}
    with metrics.bind():
        parse_choice({"choices": [{"message": message}]}, stream=False)
    assert "first_reasoning_ms" not in metrics.values
    assert "first_content_ms" not in metrics.values


@pytest.mark.parametrize("separator", [" ", "\n\n"])
def test_explicit_depth_survives_coach_wrapping_and_paragraph_breaks(releases, separator):
    question = separator.join(("请用图解演示一个数组。", "请严格证明并给出反例。"))
    turn = CoachTurn(input_text=question, client_token="a" * 32, presentation="interactive-v1")
    assert requires_deep_answer(turn)
    plan = plan_presentation(turn)
    assert plan and question in plan.model_task
    profile = verified_agent_spec(releases[-1]).model_plan.primary
    credential = _credential(
        workspace_id=profile.workspace_id,
        provider="deepseek",
        base_url=profile.provider_egress.base_url,
    )
    credential.id = profile.provider_credential_id
    request = ModelRequest((ModelMessage("user", plan.model_task),))
    body = build_request(profile, credential, request, stream=True)
    assert body["max_tokens"] == 8192
    assert question in body["messages"][-1]["content"]
    assert body.get("reasoning_effort") == "high"
