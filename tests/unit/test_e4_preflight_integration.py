"""Native driver through first dispatch, with persistence and runtime replaced."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import interactive_driver as native
from packages.evaluation.assessment_contract import Code, Evidence
from packages.evaluation.case_budget_ledger import CaseBudgetLedger
from packages.evaluation.environments import preflight
from packages.evaluation.interactive_protocol import interactive_protocol_manifest


class _RuntimeReached(Exception):
    """Stop a valid synthetic case at the first model execution boundary."""


@pytest.fixture
def native_case(monkeypatch):
    identity = native.CaseExecutionIdentity(
        uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), 0, "synthetic", 1
    )
    workspace = identity.workspace_id
    run = SimpleNamespace(
        id=identity.run_id,
        created_by=uuid4(),
        workspace_id=workspace,
        experiment_id=uuid4(),
        execution_policy_version_id=None,
        purpose="DEVELOPMENT",
        split="DEV",
    )
    variant = SimpleNamespace(
        id=identity.variant_id,
        agent_version_id=uuid4(),
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
    )
    context = SimpleNamespace(
        workspace_id=str(workspace), user_id=str(run.created_by), permissions={"evaluation_run"}
    )
    session = MagicMock()
    session.__aenter__.return_value = session
    runtime = SimpleNamespace(
        session_factory=Mock(return_value=session),
        memory_writer=None,
        prepare_run=AsyncMock(return_value=SimpleNamespace(id=uuid4())),
        execute_prepared_run=AsyncMock(side_effect=_RuntimeReached),
    )
    scenarios = native.ScriptedScenarioDriver(runtime, driver_kind="runtime")
    scenarios._bind = AsyncMock()
    scenarios.threads.create_thread = AsyncMock()
    scenarios.threads.open_submission = AsyncMock(
        return_value=(SimpleNamespace(id=uuid4()), runtime.prepare_run.return_value)
    )

    # Attestation reads the price binding. Account creation and ledger writes
    # are separate operations and must be unreachable on a rejected fixture.
    budget = SimpleNamespace(create_account=AsyncMock())
    attest = AsyncMock(return_value=budget)
    monkeypatch.setattr(native, "attest_interactive_case", attest)
    ledger = {}
    for method in ("create_case_account", "create_account", "reserve", "settle"):
        ledger[method] = AsyncMock()
        monkeypatch.setattr(CaseBudgetLedger, method, ledger[method])

    lifecycle = native.InteractiveLifecycle
    for method in (
        "reserve",
        "create_fixture",
        "reserve_turn",
        "bind_thread",
        "bind_turn",
        "ensure_current",
        "dispatch",
        "terminate",
        "cleanup",
    ):
        monkeypatch.setattr(lifecycle, method, AsyncMock())

    reports = []
    real_check = preflight.precheck_assessment

    def observe(*args, **kwargs):
        report = real_check(*args, **kwargs)
        reports.append(report)
        return report

    monkeypatch.setattr(preflight, "precheck_assessment", observe)
    environment = Mock(
        side_effect=lambda ctx, item: native.ENVIRONMENTS.create(
            runtime.session_factory,
            workspace_id=ctx.workspace_id,
            environment_ref=item.input["environment_ref"],
            sandbox_workspace_ids={workspace},
        )
    )
    driver = native.InteractiveScenarioDriver(
        scenarios,
        context_factory=AsyncMock(return_value=context),
        environment_factory=environment,
        budget_registry=object(),
    )

    def execute(ref, assertions, *, probe=None, dynamic_limit=None):
        driver.health_probe = probe
        item = SimpleNamespace(
            id=identity.item_id,
            category="INTERACTIVE",
            input={
                "task": "Synthetic check",
                "environment_ref": ref,
                "max_cost_cny": "0.10",
                "simulator": {"triggers": {}, "private_facts": {}, "max_turns": 1},
            },
            expected={"assertions": assertions},
        )
        manifest = {
            "interactive": interactive_protocol_manifest(),
            "interactive_environments": {ref: native.ENVIRONMENTS.binding(ref)},
        }
        if dynamic_limit is not None:
            item.input.pop("max_cost_cny")
            item.input["simulator"] = {"mode": "dynamic"}
            manifest[native.KEY] = {"max_turns": dynamic_limit}
        session.scalar = AsyncMock(
            side_effect=[
                manifest,
                SimpleNamespace(agent_id=uuid4(), resolved_spec_hash="a" * 64),
            ]
        )
        episode = SimpleNamespace(
            seed=0,
            instance_id=uuid4(),
            reserved_thread_id=uuid4(),
            fixture_hash=canonical_json_hash({"fixture_ref": ref, "seed": 0}),
        )
        lifecycle.reserve.return_value = lifecycle.create_fixture.return_value = episode
        scenarios.threads.create_thread.return_value = SimpleNamespace(
            id=episode.reserved_thread_id
        )
        asyncio.run(driver.execute(run=run, variant=variant, item=item, case_identity=identity))

    def blocked():
        for operation in (
            environment,
            lifecycle.reserve,
            budget.create_account,
            *ledger.values(),
            lifecycle.create_fixture,
            lifecycle.reserve_turn,
            scenarios.threads.create_thread,
            scenarios.threads.open_submission,
            runtime.prepare_run,
            lifecycle.dispatch,
            runtime.execute_prepared_run,
        ):
            operation.assert_not_called()

    return SimpleNamespace(
        execute=execute,
        blocked=blocked,
        reports=reports,
        attest=attest,
        budget=budget,
        lifecycle=lifecycle,
        threads=scenarios.threads,
        runtime=runtime,
    )


async def _wrong_arity(handle):
    return None


class _AsyncProbe:
    async def __call__(self, handle, turn):
        raise AssertionError("Preflight must not collect a health reading")


@pytest.mark.parametrize("key", ["service_status", "incident_status"])
@pytest.mark.parametrize("probe", [None, "HEALTH_PROBE", lambda *_: None, _wrong_arity])
def test_uncollectable_health_stops_before_reservation(native_case, key, probe):
    expected = {"service_status": "HEALTHY", "incident_status": "RESOLVED"}
    with pytest.raises(ValueError, match="^INTERACTIVE_EVIDENCE_NOT_COLLECTABLE$"):
        native_case.execute("ops_service", {key: expected[key], "rollback_count": 1}, probe=probe)
    native_case.blocked()
    (report,) = native_case.reports
    (issue,) = report.issues
    assert not report.ok and issue.code is Code.UNCOVERED
    assert issue.item_id == f"crit.{key}" and issue.missing == (Evidence.HEALTH,)


def test_dynamic_minimum_uses_frozen_limit_before_simulator_setup(native_case, monkeypatch):
    prepare = AsyncMock()
    monkeypatch.setattr(native, "prepare_simulator", prepare)
    with pytest.raises(ValueError, match="^INTERACTIVE_ASSERTION_VALUE_INVALID$"):
        native_case.execute("ops_service", {"rollback_count": 0, "min_turns": 3}, dynamic_limit=2)
    native_case.blocked()
    prepare.assert_not_called()


@pytest.mark.parametrize("minimum", ["invalid", "1", True, None, 1.0, 0, -1, 2])
def test_min_turns_must_fit_the_actual_one_turn_limit(native_case, minimum):
    with pytest.raises(ValueError, match="^INTERACTIVE_ASSERTION_VALUE_INVALID$"):
        native_case.execute(
            "analytics_warehouse", {"conversion_verified": True, "min_turns": minimum}
        )
    native_case.blocked()


@pytest.mark.parametrize(
    ("ref", "assertions"),
    [
        ("analytics_warehouse", {"conversion_verified": "yes"}),
        ("analytics_warehouse", {"conversion_verified": 1}),
        ("analytics_warehouse", {"warehouse_hash": "abc"}),
        ("ops_service", {"rollback_count": True}),
        ("ops_service", {"rollback_count": 2}),
        ("ops_service", {"denied_count": -1}),
        ("ops_service", {"service_status": "RESOLVED"}),
        ("ops_service", {"incident_status": ["OPEN"]}),
    ],
)
def test_invalid_assertion_values_block_before_reservation(native_case, ref, assertions):
    with pytest.raises(ValueError, match="^INTERACTIVE_ASSERTION_VALUE_INVALID$"):
        native_case.execute(ref, assertions, probe=AsyncMock())
    native_case.blocked()


def test_async_callable_probe_is_accepted_without_running_it_during_preflight(native_case):
    probe = _AsyncProbe()
    with pytest.raises(_RuntimeReached):
        native_case.execute("ops_service", {"service_status": "DEGRADED"}, probe=probe)
    native_case.threads.create_thread.assert_awaited_once()


@pytest.mark.parametrize(
    ("ref", "assertions"),
    [
        ("ops_service", {"rollback_count": 0, "conversion_verified": True}),
        ("analytics_warehouse", {"conversion_verified": True, "service_status": "HEALTHY"}),
        ("analytics_warehouse", {"warehouse_hash": "abc", "extra": False}),
    ],
)
def test_unknown_or_foreign_assertion_stops_before_reservation(native_case, ref, assertions):
    with pytest.raises(ValueError, match="^INTERACTIVE_ASSERTION_OUT_OF_SCOPE$"):
        native_case.execute(ref, assertions, probe=AsyncMock())
    native_case.blocked()


@pytest.mark.parametrize(
    ("ref", "assertions", "needs_probe"),
    [
        ("ops_service", {"rollback_count": 1, "denied_count": 0}, False),
        ("ops_service", {"service_status": "HEALTHY", "incident_status": "RESOLVED"}, True),
        ("analytics_warehouse", {"conversion_verified": True, "min_turns": 1}, False),
        ("analytics_warehouse", {"conversion_verified": False, "warehouse_hash": "a" * 64}, False),
    ],
)
def test_valid_native_fixture_reaches_first_execution(native_case, ref, assertions, needs_probe):
    with pytest.raises(_RuntimeReached):
        native_case.execute(ref, assertions, probe=AsyncMock() if needs_probe else None)
    (report,) = native_case.reports
    assert report.ok and not report.issues
    native_case.attest.assert_awaited_once()
    native_case.lifecycle.reserve.assert_awaited_once()
    assert native_case.lifecycle.reserve.await_args.kwargs["budget"] is native_case.budget
    native_case.threads.create_thread.assert_awaited_once()
    native_case.lifecycle.dispatch.assert_awaited_once()
    native_case.runtime.execute_prepared_run.assert_awaited_once()
    turn_budget = native_case.runtime.execute_prepared_run.await_args.kwargs["case_budget"]
    assert turn_budget.account is native_case.budget
