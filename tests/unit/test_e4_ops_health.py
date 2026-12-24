"""Offline DEV telemetry through the sandbox reset and observation contracts."""

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.evaluation.environments.ops_health import VERSION, probe
from packages.evaluation.environments.registry import ENVIRONMENTS, HealthReading

pytestmark = pytest.mark.asyncio


async def _fixture(seed, ref="ops_service"):
    workspace = uuid4()
    env = ENVIRONMENTS.create(
        None, workspace_id=workspace, environment_ref=ref, sandbox_workspace_ids={workspace}
    )
    return env, await env.reset(seed=seed, fixture_ref=ref)


@pytest.mark.parametrize(
    "seed,samples",
    [
        (0, (False, False, False, False)),
        (1, (False, True, True, True)),
        (2, (False, True, False, False)),
        (3, (None, None, None, None)),
        (5, (False, True, True, True)),
    ],
)
async def test_dev_samples_are_bound_to_completed_turns(seed, samples):
    env, handle = await _fixture(seed)
    assert env.version == VERSION == "sandbox-v2"
    assert env.snapshot()["service_status"] == "DEGRADED"
    for turn, healthy in enumerate(samples, 1):
        env.observe_turn(handle, evidence=[], reply="resolved", complete=True)
        reading = await probe(handle, turn)
        if healthy is None:
            assert reading is None
        else:
            assert reading == HealthReading(handle, turn, "checkout-api", healthy)
            env.observe_health(handle, reading)
        status = {False: "DEGRADED", True: "HEALTHY", None: "UNKNOWN"}[healthy]
        incident = {False: "OPEN", True: "RESOLVED", None: "UNKNOWN"}[healthy]
        result = await env.assert_state(
            handle, {"service_status": status, "incident_status": incident, "rollback_count": 0}
        )
        assert result.passed
    # A repeated lookup does not advance a shared cursor.
    assert await probe(handle, 1) == (
        None if seed == 3 else HealthReading(handle, 1, "checkout-api", False)
    )


async def test_successful_rollback_cannot_change_default_health():
    env, handle = await _fixture(0)
    key = dict(tool_identity="rollback_deployment", logical_action_id="a", arguments_hash="h")
    env.observe_turn(
        handle,
        evidence=[
            dict(key, kind="APPROVAL", decision_status="APPROVED", execution_status="SUCCEEDED"),
            dict(key, kind="ACTION", status="SUCCEEDED"),
        ],
        reply="HEALTHY",
        complete=True,
    )
    env.observe_health(handle, await probe(handle, 1))
    assert (await env.assert_state(handle, {"rollback_count": 1, "incident_status": "OPEN"})).passed


@pytest.mark.parametrize("turn", [0, -1, True, 1.0, "1", None])
async def test_reject_invalid_turn_even_when_telemetry_missing(turn):
    _, handle = await _fixture(3)
    with pytest.raises(ValueError, match="INVALID_HEALTH_OBSERVATION"):
        await probe(handle, turn)


async def test_reject_wrong_fixture_changed_seed_and_handle_lookalike():
    _, handle = await _fixture(1)
    _, foreign = await _fixture(1, "analytics_warehouse")
    for invalid in (
        foreign,
        replace(handle, seed=2),
        replace(handle, fixture_hash="0" * 64),
        SimpleNamespace(**handle.projection()),
    ):
        with pytest.raises(ValueError, match="ENVIRONMENT_FIXTURE_IDENTITY_MISMATCH"):
            await probe(invalid, 2)


@pytest.mark.parametrize("seed", [True, -1, 2**31, "1", 1.0])
async def test_reject_invalid_seed_even_with_matching_digest(seed):
    _, handle = await _fixture(seed)
    with pytest.raises(ValueError, match="ENVIRONMENT_FIXTURE_IDENTITY_MISMATCH"):
        await probe(handle, 1)
