"""Use the opt-in disposable PLAT-04 Redis fixture with a synthetic ASR adapter."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api import voice_service
from apps.api.voice_quota import VoiceQuota
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.quota import WorkspaceQuotas
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.voice.contracts import Usage
from tests.integration.test_plat04_quota import client as client
from tests.unit.test_model_gateway_service import context_for
from tests.unit.test_review27_team5_voice import _state

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_voice_refusals_restore_one_dispatch_but_an_unknown_reply_consumes_it(
    client, monkeypatch
):
    ctx = context_for(uuid4())
    state, _ = _state(ctx)
    await state.workspace_model_quota.aclose()
    (policy,) = state.settings.workspace_quotas
    state.settings.workspace_quotas = (policy.model_copy(update={"daily_micros": 600_000}),)
    state.workspace_model_quota = WorkspaceQuotas(client, state.settings)
    adapter = SimpleNamespace(recognize=AsyncMock(side_effect=TimeoutError("lost reply")))
    check = AsyncMock(side_effect=AgentHubError("FORBIDDEN", "denied", 403))
    monkeypatch.setattr(voice_service, "recheck_voice", check)

    async def recognize():
        quota = VoiceQuota(state, ctx)
        guarded = voice_service.AuthorizedProvider(
            adapter, None, None, asyncio.Event(), quota=quota
        )
        await guarded.recognize(None, Usage())

    try:
        for _ in range(2):
            with pytest.raises(AgentHubError, match="denied"):
                await recognize()
        adapter.recognize.assert_not_awaited()
        check.side_effect = None
        with pytest.raises(TimeoutError):
            await recognize()
        with pytest.raises(ModelAttemptBudgetError) as denied:
            await recognize()
        assert denied.value.code == "WORKSPACE_COST_LIMIT"
        adapter.recognize.assert_awaited_once()
    finally:
        await state.workspace_model_quota.aclose()
