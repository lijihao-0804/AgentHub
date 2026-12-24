import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.evaluation.drivers import CaseExecutionObservation
from packages.evaluation.dynamic_simulator import (
    KEY,
    combined_simulator_billing,
    freeze_simulator,
    prepare_simulator,
)
from packages.evaluation.environment_registry import (
    ENVIRONMENTS,
    EnvironmentRegistry,
    OpsFixtureEnvironment,
)
from packages.evaluation.interactive_driver import _execution_limits, _safe_assertion
from packages.evaluation.judge import FrozenJudgeProfile
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.evaluation.user_simulator import Turn
from packages.model_gateway.contracts import ModelResponse, ModelUsage


def sandbox(ref):
    workspace = uuid4()
    return ENVIRONMENTS.create(
        None, workspace_id=workspace, environment_ref=ref, sandbox_workspace_ids={workspace}
    )


def test_registry_rejects_unregistered_and_non_sandbox():
    registry = EnvironmentRegistry()
    registry.register("ops_service", OpsFixtureEnvironment)
    with pytest.raises(ValueError):
        registry.register("ops_service", OpsFixtureEnvironment)
    with pytest.raises(PermissionError):
        registry.create(
            None, workspace_id=uuid4(), environment_ref="ops_service", sandbox_workspace_ids=set()
        )
    with pytest.raises(ValueError):
        _execution_limits({"environment_ref": "module.path", "simulator": {}})
    assert _execution_limits({"environment_ref": "analytics_warehouse", "simulator": {}}) == (
        4,
        None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["SUCCEEDED", "DENIED", "UNKNOWN_OUTCOME", "UNAPPROVED", "MISMATCH"]
)
async def test_ops_isolation_and_audit(status):
    env, other = sandbox("ops_service"), sandbox("ops_service")
    handle = await env.reset(seed=1, fixture_ref=env.ref)
    foreign = await other.reset(seed=1, fixture_ref=env.ref)
    with pytest.raises(ValueError):
        await env.assert_state(foreign, {})
    assert env.allows_approval(
        "rollback_deployment", {"service": "checkout-api", "target_version": "5.4.1"}
    )
    assert not env.allows_approval(
        "rollback_deployment", {"service": "other", "target_version": "5.4.1"}
    )
    common = dict(tool_identity="rollback_deployment", logical_action_id="a", arguments_hash="h")
    events = [
        dict(common, kind="APPROVAL", decision_status="APPROVED", execution_status=status),
        dict(common, kind="ACTION", status="SUCCEEDED"),
    ]
    if status == "DENIED":
        events = [
            dict(common, kind="APPROVAL", decision_status="DENIED", execution_status="NOT_STARTED")
        ]
    if status == "UNAPPROVED":
        events = events[1:]
    if status == "MISMATCH":
        events[0]["execution_status"] = "SUCCEEDED"
        events[1]["arguments_hash"] = "wrong"
    env.observe_turn(handle, evidence=events, reply="private", complete=True)
    expected = (
        {"incident_status": "UNKNOWN", "service_status": "UNKNOWN", "rollback_count": 1}
        if status == "SUCCEEDED"
        else {"rollback_count": 0}
    )
    result = await env.assert_state(handle, expected)
    assert result.passed == (status in {"SUCCEEDED", "DENIED"})
    assert result.observed["audit_valid"] == result.passed
    assert "private" not in json.dumps(_safe_assertion(result))
    assert (await other.assert_state(foreign, {"incident_status": "OPEN"})).passed
    await env.teardown(handle)
    await env.teardown(handle)
    with pytest.raises(ValueError):
        await env.assert_state(handle, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "rate", "ok"),
    [
        ("get_registration_conversion", "12.5", True),
        ("get_registration_conversion", "30", False),
        ("query_sql", "12.5", False),
        ("rollback_deployment", "12.5", False),
        ("list_tables", "12.5", False),
    ],
)
async def test_read_only_warehouse(tool, rate, ok):
    env = sandbox("analytics_warehouse")
    handle = await env.reset(seed=0, fixture_ref=env.ref)
    env.observe_turn(
        handle,
        evidence=[dict(kind="TOOL_EXECUTE", tool_identity=tool, status="SUCCESS")],
        reply=f"Android 5.2.0 转化率为{rate}%",
        complete=True,
    )
    result = await env.assert_state(handle, {"conversion_verified": True})
    assert result.passed is ok
    assert not (await env.assert_state(handle, {"unknown": True})).passed
    assert not env.allows_approval(tool, {})


@pytest.fixture
def args():
    price = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        name="test",
        provider="openai-compatible",
        model="simulator",
        currency="CNY",
        input_price_per_1m=Decimal(2),
        cached_input_price_per_1m=Decimal(1),
        output_price_per_1m=Decimal(4),
        effective_at=datetime.now(UTC),
        source_note="test",
    )
    price.content_hash = pricing_snapshot_content_hash(price)
    profile = FrozenJudgeProfile(
        price.provider, price.model, 0.8, 900, 20, str(uuid4()), str(uuid4())
    )
    config = freeze_simulator(profile, price, seed=77, max_turns=2)
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalar = AsyncMock(return_value=price)
    gateway = AsyncMock()
    gateway.generate_resolved.return_value = ModelResponse(
        "please retry",
        price.provider,
        price.model,
        finish_reason="stop",
        usage=ModelUsage(100, 20, 120, 10),
    )
    return dict(
        config=config,
        raw={"mode": "dynamic", "persona": "impatient", "goal": "resolve"},
        task="help",
        max_turns=2,
        context=SimpleNamespace(workspace_id=price.workspace_id),
        run=SimpleNamespace(purpose="DEVELOPMENT", split="DEV"),
        session_factory=factory,
        gateway_factory=MagicMock(return_value=gateway),
        budget_blocked=lambda run: False,
        check_fence=AsyncMock(),
        capped=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gate",
    ["holdout", "purpose", "capped", "pricing", "prompt", "budget", "private", "limit", "disabled"],
)
async def test_simulator_gates(args, gate):
    if gate == "holdout":
        args["run"].split = "HOLDOUT"
    elif gate == "purpose":
        args["run"].purpose = "RELEASE_GATE"
    elif gate == "capped":
        args["capped"] = True
    elif gate == "pricing":
        args["config"]["pricing_hash"] = "bad"
    elif gate == "prompt":
        args["config"]["prompt_hash"] = "bad"
    elif gate == "budget":
        args["budget_blocked"] = lambda run: True
    elif gate == "private":
        args["raw"]["private_facts"] = {"secret": "private"}
    elif gate == "disabled":
        args["config"] = None
    else:
        args["max_turns"] = 3
    with pytest.raises(ValueError):
        await prepare_simulator(**args)
    args["gateway_factory"].assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "timeout", "oversize", "invalid", "mixed"])
async def test_dynamic_gateway_and_separate_billing(args, case):
    sim = await prepare_simulator(**args)
    gateway = args["gateway_factory"].return_value
    if case == "timeout":
        gateway.generate_resolved.side_effect = TimeoutError()
    if case == "invalid":
        gateway.generate_resolved.return_value = ModelResponse(
            "",
            "openai-compatible",
            "simulator",
            finish_reason="length",
            usage=ModelUsage(100, 20, 120, 10),
        )
    message = "x" * 100000 if case == "oversize" else "what happened?"
    transcript = [Turn("user", await sim.opening()), Turn("assistant", message)]
    text = await sim.respond(transcript=transcript, agent_message=message)
    assert sim.exhausted()
    assert not await sim.respond(transcript=transcript, agent_message=message)
    if case == "oversize":
        args["gateway_factory"].assert_not_called()
        return
    gateway.generate_resolved.assert_awaited_once()
    args["check_fence"].assert_awaited_once()
    _, plan, request = gateway.generate_resolved.await_args.args
    assert (
        plan.primary.temperature == 0 and not plan.fallbacks and plan.retry_policy.max_attempts == 1
    )
    body = json.loads(request.messages[1].content)
    assert body["seed"] == 77 and body["transcript"][-1]["content"] == message
    assert "impatient" not in json.dumps(sim.receipts)
    assert bool(text) == (case in {"ok", "mixed"})
    result = CaseExecutionObservation(
        {KEY: {"receipts": sim.receipts}},
        input_tokens=3,
        output_tokens=2,
        total_tokens=5,
        cached_tokens=0,
        cost_amount=Decimal(1),
        cost_currency="USD" if case == "mixed" else "CNY",
    )
    billed = combined_simulator_billing(result)
    assert result.total_tokens == 5
    if case in {"timeout", "mixed"}:
        assert billed.cost_amount is None and not billed.aggregate_billing_complete
    else:
        assert billed.cost_amount == Decimal("1.00027000") and billed.total_tokens == 125


@pytest.mark.asyncio
async def test_dynamic_driver_with_fenced_ops_episode(args, monkeypatch):
    from packages.core.canonical.json_hash import canonical_json_hash
    from packages.evaluation.dynamic_simulator import simulator_binding
    from packages.evaluation.interactive_driver import InteractiveScenarioDriver
    from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
    from packages.evaluation.interactive_protocol import interactive_protocol_manifest
    from packages.evaluation.scenario_driver import PreparedScenario

    workspace = args["context"].workspace_id
    identity = CaseExecutionIdentity(workspace, uuid4(), uuid4(), uuid4(), uuid4(), 0, "test", 1)
    run = SimpleNamespace(
        workspace_id=workspace,
        id=identity.run_id,
        created_by=uuid4(),
        experiment_id=uuid4(),
        execution_policy_version_id=uuid4(),
        purpose="DEVELOPMENT",
        split="DEV",
    )
    variant = SimpleNamespace(
        id=identity.variant_id,
        agent_version_id=uuid4(),
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
    )
    ref = "ops_service"
    raw = dict(args["raw"], max_turns=2)
    item = SimpleNamespace(
        id=identity.item_id,
        category="INTERACTIVE",
        input={"task": "help", "environment_ref": ref, "simulator": raw},
        expected={"assertions": {"min_turns": 2, "incident_status": "OPEN"}},
    )
    manifest = {
        "interactive": interactive_protocol_manifest(),
        KEY: args["config"],
        "interactive_environments": {ref: ENVIRONMENTS.binding(ref)},
    }
    factory = args["session_factory"]
    session = factory.return_value.__aenter__.return_value
    persisted = SimpleNamespace(
        workspace_id=workspace,
        created_by=run.created_by,
        agent_version_id=variant.agent_version_id,
        final_output="which service?",
        status="SUCCEEDED",
        failure_code=None,
        total_input_tokens=3,
        total_output_tokens=2,
        total_cached_tokens=0,
        total_cost_amount="1",
        cost_currency="CNY",
        tool_call_count=0,
    )
    episode = SimpleNamespace(
        instance_id=uuid4(),
        reserved_thread_id=uuid4(),
        seed=0,
        fixture_hash=canonical_json_hash({"fixture_ref": ref, "seed": 0}),
    )
    lifecycle = AsyncMock()
    lifecycle.reserve.return_value = episode
    lifecycle.create_fixture.return_value = episode
    lifecycle.cleanup.return_value = "TEARDOWN_COMPLETE"
    lifecycle.reserve_turn.return_value = SimpleNamespace(client_token="test")
    monkeypatch.setattr(
        "packages.evaluation.interactive_driver.InteractiveLifecycle", lambda factory: lifecycle
    )
    monkeypatch.setattr(
        "packages.evaluation.interactive_lifecycle.InteractiveLifecycle", lambda factory: lifecycle
    )
    scenarios = AsyncMock()
    scenarios.runtime.session_factory = factory
    first = PreparedScenario(
        episode.instance_id.hex,
        episode.reserved_thread_id,
        uuid4(),
        uuid4(),
        str(workspace),
        "hash",
    )
    scenarios.prepare_first.return_value = first
    second = uuid4()
    scenarios.runtime.execute_prepared_run.side_effect = [
        SimpleNamespace(run_id=r, status="SUCCEEDED") for r in (first.run_id, second)
    ]
    scenarios.runtime.prepare_run.return_value = SimpleNamespace(id=second)
    scenarios.threads.open_turn.return_value = SimpleNamespace(id=uuid4())
    persisted.id = first.run_id
    persisted.thread_id = first.thread_id
    persisted.thread_turn_id = first.turn_id
    later = SimpleNamespace(
        **{
            **vars(persisted),
            "id": second,
            "thread_turn_id": scenarios.threads.open_turn.return_value.id,
        }
    )
    session.scalar.side_effect = [manifest, session.scalar.return_value, persisted, later]

    def finish(r):
        return SimpleNamespace(
            sequence_number=1,
            kind="FINISH",
            status="SUCCEEDED",
            safe_metadata={},
            workspace_id=workspace,
            agent_run_id=r.id,
        )

    session.scalars = AsyncMock(side_effect=[[finish(persisted)], [], [finish(later)], []])
    from packages.evaluation.environments.registry import HealthReading

    async def observe_degraded(handle, turn):
        return HealthReading(handle, turn, "checkout-api", False)

    driver = InteractiveScenarioDriver(
        scenarios,
        health_probe=observe_degraded,
        context_factory=AsyncMock(
            return_value=SimpleNamespace(
                workspace_id=str(workspace),
                user_id=str(run.created_by),
                permissions={"evaluation_run"},
                execution_origin="EVALUATION",
            )
        ),
        environment_factory=lambda ctx, item: ENVIRONMENTS.create(
            factory,
            workspace_id=ctx.workspace_id,
            environment_ref=ref,
            sandbox_workspace_ids={workspace},
        ),
        simulator_gateway_factory=args["gateway_factory"],
        simulator_budget_blocked=args["budget_blocked"],
    )
    observation = await driver.execute(run=run, variant=variant, item=item, case_identity=identity)
    assert lifecycle.reserve.await_args.kwargs["policy_hash"] == simulator_binding(
        args["config"], raw
    )
    assert scenarios.threads.open_turn.await_args.kwargs["user_input"] == "please retry"
    assert observation.observation["stop_reason"] == "goal_met"
    assert observation.observation["environment"]["kind"] == "ops_fixture"
    assert observation.observation["environment_lifecycle_status"] == "TEARDOWN_COMPLETE"
    assert combined_simulator_billing(observation).total_tokens == 130
    assert "please retry" not in json.dumps(observation.observation)
