"""Exercise the same observe/assert path as the multi-turn runner."""

from dataclasses import replace

import pytest

from packages.evaluation.environments.preflight import preflight_fixture
from packages.evaluation.environments.registry import (
    AnalyticsFixtureEnvironment,
    HealthReading,
    OpsFixtureEnvironment,
)

ACTION = dict(tool_identity="rollback_deployment", logical_action_id="a", arguments_hash="h")
ROLLBACK = [
    dict(ACTION, kind="APPROVAL", decision_status="APPROVED", execution_status="SUCCEEDED"),
    dict(ACTION, kind="ACTION", status="SUCCEEDED"),
]


def test_preflight_denies_unsupported_claims_before_execution():
    preflight_fixture("ops_service", {"rollback_count": 1}, health_available=False)
    with pytest.raises(ValueError, match="NOT_COLLECTABLE"):
        preflight_fixture("ops_service", {"incident_status": "RESOLVED"}, health_available=False)
    with pytest.raises(ValueError, match="OUT_OF_SCOPE"):
        preflight_fixture("analytics_warehouse", {"rollback_count": 1}, health_available=True)


@pytest.mark.asyncio
async def test_approval_does_not_prove_recovery_or_prevent_relapse():
    env = OpsFixtureEnvironment(None, workspace_id="sandbox")
    h = await env.reset(seed=1, fixture_ref=env.ref)
    env.observe_turn(h, evidence=ROLLBACK, reply="已恢复", complete=True)
    assert (await env.assert_state(h, {"rollback_count": 1})).passed
    actual = await env.assert_state(h, {"service_status": "HEALTHY"})
    assert not actual.passed and actual.observed["service_status"] == "UNKNOWN"
    for n, healthy in enumerate([False, True, False], start=1):
        if n > 1:
            env.observe_turn(h, evidence=[], reply="已完成", complete=True)
        assert env.snapshot()["service_status"] == "UNKNOWN"
        env.observe_health(h, HealthReading(h, n, "checkout-api", healthy))
        assert (await env.assert_state(h, {"incident_status": "RESOLVED"})).passed == healthy
        assert env.snapshot()["rollback_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["stale", "other", "service", "forged", "repeated", "none"])
async def test_no_cross_case_or_stale_readings(fault):
    env = OpsFixtureEnvironment(None, workspace_id="sandbox")
    h = await env.reset(seed=1, fixture_ref=env.ref)
    env.observe_turn(h, evidence=[], reply="仍在诊断", complete=True)
    reading = HealthReading(h, 1, "checkout-api", True)
    if fault == "other":
        reading = replace(reading, handle=replace(h, instance_id="other"))
    elif fault == "service":
        reading = replace(reading, service="other")
    elif fault == "stale":
        env.observe_turn(h, evidence=ROLLBACK, reply="已提交", complete=True)
    elif fault == "forged":
        reading = replace(reading, healthy=1)
    elif fault == "none":
        reading = None
    elif fault == "repeated":
        env.observe_health(h, reading)
        assert (
            await env.assert_state(h, {"service_status": "HEALTHY", "rollback_count": 0})
        ).passed
    with pytest.raises(ValueError, match="INVALID_HEALTH_OBSERVATION"):
        env.observe_health(h, reading)
    assert not (await env.assert_state(h, {"service_status": "HEALTHY"})).passed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claim,ok",
    [
        ("为 12.5%", True),
        ("不是 12.5%", False),
        ("是 12.5%，即每千人转化12.5人", False),
        ("是 12.5%，因为两个分组的转化率总能直接取算术平均", False),
    ],
)
async def test_conversion_must_be_verified_in_the_served_claim(claim, ok):
    env = AnalyticsFixtureEnvironment(None, workspace_id="sandbox")
    h = await env.reset(seed=1, fixture_ref=env.ref)
    tool = dict(kind="TOOL_EXECUTE", tool_identity="get_registration_conversion", status="SUCCESS")
    env.observe_turn(
        h, evidence=[tool], reply="Android 5.2.0 的注册转化率" + claim + "。", complete=True
    )
    assert (await env.assert_state(h, {"conversion_verified": True})).passed == ok
