"""Optional verification with the same disposable Redis fixture as PLAT-04."""

from uuid import uuid4

import pytest

from packages.core.http.quota import ModelLimits, QuotaError, RedisWorkspaceAdmission
from packages.model_gateway.model_admission import DispatchState, model_admission
from tests.integration.test_plat04_quota import client  # noqa: F401
from tests.unit.test_model_gateway_service import context_for

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "limits, expected",
    [
        (dict(rpm=1), "RATE_LIMITED"),
        (dict(tpm=5), "RATE_LIMITED"),
        (dict(daily_micros=10), "WORKSPACE_COST_LIMIT"),
        (dict(monthly_micros=10), "WORKSPACE_COST_LIMIT"),
        (dict(user_rpm=1), "RATE_LIMITED"),
        (dict(user_daily_micros=10), "WORKSPACE_COST_LIMIT"),
    ],
)
async def test_real_model_compensation_never_refunds_a_dispatch(client, limits, expected):  # noqa: F811
    ctx = context_for(uuid4())
    principal = ctx.organization.principal.model_copy(update={"user_id": str(uuid4())})
    org = ctx.organization.model_copy(update={"principal": principal})
    ctx = ctx.model_copy(update={"organization": org})
    base = dict(inflight=2, rpm=5, tpm=50, daily_micros=100, monthly_micros=100, currency="USD")
    admission = RedisWorkspaceAdmission(client, ModelLimits(**(base | limits)))
    try:
        for _ in range(2):
            with pytest.raises(ValueError, match="before adapter"):
                async with model_admission(admission, ctx, 5, 10, DispatchState()):
                    raise ValueError("before adapter")
        state = DispatchState()
        with pytest.raises(TimeoutError):
            async with model_admission(admission, ctx, 5, 10, state):
                state.started = True
                raise TimeoutError
        with pytest.raises(QuotaError) as failure:
            async with admission.admit(ctx, tokens=5, micros=10):
                pytest.fail("a dispatched attempt must consume its original quota")
        assert failure.value.code == expected
    finally:
        await admission.aclose()
