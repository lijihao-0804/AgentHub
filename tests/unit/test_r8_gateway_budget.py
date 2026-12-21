"""Distinguish unknown spend, retryable model timeout and a terminal dispatch error."""

from unittest.mock import AsyncMock

import pytest

from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from tests.unit.test_model_gateway_run_budget import (
    RecordingAttemptBudget,
    RecordingProvider,
    request,
    response,
    setup_chain,
)
from tests.unit.test_plat04_quota import configured


async def invoke(gateway, context, pid, stream):
    req = request(retry_attempts=2)
    if stream:
        events = [e async for e in gateway.stream(context, pid, req)]
        return events[-1].response
    return await gateway.generate(context, pid, req)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("explicit_unknown", [False, True])
async def test_no_workspace_quota_distinguishes_timeout_from_unknown(stream, explicit_unknown):
    ctx, repo, profiles = setup_chain()
    budget = RecordingAttemptBudget([])
    provider = RecordingProvider([])
    failure = (
        ModelAttemptBudgetError("UNKNOWN_OUTCOME", "lost") if explicit_unknown else TimeoutError()
    )
    dispatch = AsyncMock(side_effect=[failure, response("primary")])

    async def events(*args):
        from packages.model_gateway.contracts import ModelStreamEvent, ModelStreamEventType

        yield ModelStreamEvent(
            event_type=ModelStreamEventType.COMPLETED, response=await dispatch(*args)
        )

    provider.complete = dispatch
    provider.stream = events
    gateway = ModelGatewayService(repo, provider, attempt_budget=budget)
    if explicit_unknown:
        with pytest.raises(ModelAttemptBudgetError) as exc:
            await invoke(gateway, ctx, profiles[0].id, stream)
        assert exc.value.code == "UNKNOWN_OUTCOME"
        assert dispatch.await_count == len(budget.reservations) == 1
    else:
        assert (await invoke(gateway, ctx, profiles[0].id, stream)).content == "primary"
        assert dispatch.await_count == len(budget.reservations) == 2
        assert budget.reservations[1].attempt_kind.value == "RETRY"
    assert budget.unknown == [budget.reservations[0]]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_unpriced_completion_releases_only_concurrency(stream):
    gateway, ctx, pid, redis, _ = configured()
    provider = RecordingProvider([])
    provider.complete_outcomes = {"primary": [response("primary")]}
    provider.stream_outcomes = {"primary": [response("primary")]}
    gateway.adapter = provider
    gateway.attempt_budget = budget = RecordingAttemptBudget([])
    redis.eval.side_effect = [0, 3]
    result = await invoke(gateway, ctx, pid, stream)
    assert result.usage is None and result.cost_estimate is None
    assert budget.unknown == []
    take = redis.eval.await_args.args
    assert take[10:13] == (250, 2000, 2)
    redis.zrem.assert_awaited_once_with(take[2], take[6])
    assert [call[0] for call in redis.method_calls] == ["time", "eval", "zrem"]
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await invoke(gateway, ctx, pid, stream)
    assert exc.value.code == "WORKSPACE_COST_LIMIT"
    assert len(budget.reservations) == 1
