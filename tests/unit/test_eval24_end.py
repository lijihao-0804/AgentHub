"""Offline exercise of the public experiment, worker persistence and pricing boundaries."""

import sqlite3
from contextlib import closing
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.routes import evaluation as api
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import runner
from packages.evaluation.dynamic_simulator import ALGORITHM, KEY, simulator_binding
from packages.evaluation.environment_registry import ENVIRONMENTS
from packages.evaluation.experiments import _freeze_interactive
from packages.evaluation.interactive_lifecycle import InteractiveLifecycle, _safe_turn_evidence
from packages.evaluation.judge import judge_profile_from_manifest
from packages.evaluation.models import InteractiveEpisode
from tests.unit.test_eval_p1c2 import args as args


def request_data():
    return dict(
        name="offline",
        dataset_version_id=uuid4(),
        split="DEV",
        purpose="DEVELOPMENT",
        execution_policy_version_id=uuid4(),
        interactive_simulator_profile_id=uuid4(),
        interactive_simulator_pricing_id=uuid4(),
        interactive_simulator_seed=77,
        interactive_simulator_max_turns=2,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"interactive_simulator_profile_id": None},
        {"interactive_simulator_pricing_id": None},
        {"interactive_simulator_seed": None},
        {"interactive_simulator_seed": False},
        {"interactive_simulator_max_turns": 1},
        {"interactive_simulator_max_turns": None},
        {"purpose": "RELEASE_GATE", "split": "HOLDOUT"},
    ],
)
def test_explicit_development_options(change):
    with pytest.raises(ValidationError):
        api.EvaluationExperimentCreateRequest(**(request_data() | change))


@pytest.mark.asyncio
async def test_api_freezes_per_ref_and_separate_simulator(args, monkeypatch):
    price = args["session_factory"].return_value.__aenter__.return_value.scalar.return_value
    data = request_data()
    data["interactive_simulator_pricing_id"] = price.id
    payload = api.EvaluationExperimentCreateRequest(**data)
    profile = judge_profile_from_manifest(args["config"]["model"])
    freeze = AsyncMock(
        side_effect=lambda s, c, p: (
            profile if p == payload.interactive_simulator_profile_id else None
        )
    )
    monkeypatch.setattr(api, "_freeze_judge_profile", freeze)
    build = MagicMock()
    build.get_build_sha.return_value = "a" * 40
    service = api.ExperimentService(build)
    monkeypatch.setattr(api, "ExperimentService", lambda: service)
    monkeypatch.setattr(api, "_experiment_responses", AsyncMock(return_value=["ok"]))
    context = SimpleNamespace(
        workspace_id=str(price.workspace_id), user_id=str(uuid4()), permissions={EVALUATION_MANAGE}
    )
    session = MagicMock(spec=AsyncSession)
    dataset = SimpleNamespace(
        id=payload.dataset_version_id,
        status="PUBLISHED",
        schema_version="v1",
        content_hash="b" * 64,
    )
    # Simulator pricing precedes the final unsupported-case EXISTS check.
    session.scalar.side_effect = [dataset, 3, False, False, None, price, False]
    refs = ["ops_service", "analytics_warehouse", "support_customer"]
    session.execute.return_value = [
        (
            dict(
                task="help",
                environment_ref=ref,
                simulator=args["raw"] if i == 0 else {"triggers": {}, "private_facts": {}},
            ),
            False,
            False,
        )
        for i, ref in enumerate(refs)
    ]
    assert await api.create_experiment(price.workspace_id, payload, context, session) == "ok"
    preflight = session.scalar.await_args.args[0].compile()
    assert "EXISTS" in str(preflight) and "FACT_VERIFICATION" in preflight.params.values()
    manifest = session.add.call_args.args[0].evaluator_manifest
    assert manifest[KEY] == args["config"]
    assert "judge_profile" not in manifest
    assert manifest["interactive_environments"] == {ref: ENVIRONMENTS.binding(ref) for ref in refs}
    assert manifest["interactive_environments"]["support_customer"]["version"] == "environment-v2"
    args["gateway_factory"].assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["purpose", "cap", "run_cap", "seed", "profile", "pricing", "turns", "scripted", "unknown"],
)
async def test_experiment_service_rejects_unsafe_binding(args, failure):
    price = args["session_factory"].return_value.__aenter__.return_value.scalar.return_value
    value = dict(task="help", environment_ref="ops_service", simulator=args["raw"])
    session = AsyncMock()
    session.scalar.return_value = price
    if failure == "cap":
        value["max_tokens"] = 10
    if failure == "scripted":
        value["simulator"] = {"triggers": {}}
    if failure == "turns":
        value["max_turns"] = 3
    if failure == "unknown":
        value["environment_ref"] = "unregistered"
    with pytest.raises(AgentHubError):
        await _freeze_interactive(
            session,
            {},
            [value],
            workspace_id=price.workspace_id,
            purpose="RELEASE_GATE" if failure == "purpose" else "DEVELOPMENT",
            budget_policy={"max_cost_amount": "0"} if failure == "run_cap" else {},
            profile=None
            if failure == "profile"
            else judge_profile_from_manifest(args["config"]["model"]),
            pricing_id=uuid4() if failure == "pricing" else price.id,
            seed=None if failure == "seed" else 77,
            max_turns=2,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["ops_service", "analytics_warehouse"])
@pytest.mark.parametrize("change", ["valid", "fixture", "seed", "binding", "plugin", "purpose"])
async def test_lifecycle_checks_published_identity(args, change, ref):
    assert ENVIRONMENTS.binding(ref)["version"] == "sandbox-v2"
    value = dict(task="help", environment_ref=ref, simulator=args["raw"], seed=5)
    manifest = {KEY: args["config"], "interactive_environments": {ref: ENVIRONMENTS.binding(ref)}}
    version = uuid4()
    case = SimpleNamespace(workspace_id=uuid4(), dataset_item_id=uuid4())
    run = SimpleNamespace(dataset_version_id=version, experiment_id=uuid4(), purpose="DEVELOPMENT")
    item = SimpleNamespace(
        input=value, category="INTERACTIVE", dataset_version_id=version, split="DEV"
    )
    session = AsyncMock()
    session.scalar.side_effect = [item, manifest]
    if change == "plugin":
        manifest["interactive_environments"][ref]["version"] = "sandbox-v1"
    if change == "purpose":
        run.purpose = "RELEASE_GATE"
    check = InteractiveLifecycle(MagicMock())._validate_frozen_item_hashes(
        session,
        case=case,
        run=run,
        fixture_ref="support_customer" if change == "fixture" else ref,
        seed=0 if change == "seed" else 5,
        input_hash=canonical_json_hash(value),
        policy_hash="0" * 64
        if change == "binding"
        else simulator_binding(args["config"], args["raw"]),
    )
    if change == "valid":
        assert await check == ALGORITHM
    else:
        with pytest.raises(AgentHubError):
            await check


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["ops_service", "analytics_warehouse"])
async def test_sandbox_fixture_no_customer_and_safe_partial_evidence(ref):
    factory = MagicMock()
    workspace = uuid4()
    session = factory.return_value.__aenter__.return_value
    lifecycle = InteractiveLifecycle(factory)
    episode = SimpleNamespace(
        fixture_ref=ref,
        fixture_created_at=None,
        execution_status="PREPARING",
        cleanup_status="PENDING",
    )
    lifecycle._lock_current_episode = AsyncMock(return_value=(None, None, episode))
    lifecycle._has_dispatched_turn = AsyncMock(return_value=False)
    await lifecycle.create_fixture(SimpleNamespace(workspace_id=workspace))
    assert episode.prepare_stage == "FIXTURE_READY"
    session.add.assert_not_called()
    env = ENVIRONMENTS.create(
        factory, workspace_id=workspace, environment_ref=ref, sandbox_workspace_ids={workspace}
    )
    handle = await env.reset(seed=0, fixture_ref=ref)
    assertion = await env.assert_state(handle, {})
    partial = dict(
        passed=False,
        reason=assertion.reason,
        observed=assertion.observed,
        source=f"{env.kind}.assert_state.partial",
    )
    assert _safe_turn_evidence({"business_assertion": partial})["business_assertion"] == partial
    partial["observed"]["extra"] = "private"
    with pytest.raises(ValueError):
        _safe_turn_evidence({"business_assertion": partial})


def test_migration_matches_episode_checks():
    historical = import_module("migrations.versions.0092_interactive_plugins")
    migration = import_module("migrations.versions.0107_sandbox_v2")
    assert migration._PREVIOUS == historical._CURRENT[migration._CHECK]
    checks = {
        c.name: str(c.sqltext)
        for c in InteractiveEpisode.__table__.constraints
        if c.name in historical._CURRENT
    }
    transactions = import_module("migrations.versions.0108_business_trials")
    previous = {**historical._CURRENT, migration._CHECK: migration._CURRENT}
    assert transactions._PREVIOUS == {k: previous[k] for k in transactions._PREVIOUS}
    assert checks == {**previous, **transactions._CURRENT}
    assert migration._TABLE == historical._TABLE == InteractiveEpisode.__tablename__


def test_sandbox_constraint_accepts_only_matching_fixture_versions():
    migration = import_module("migrations.versions.0107_sandbox_v2")
    fixtures = {
        "support_customer": "support_fixture",
        "ops_service": "ops_fixture",
        "analytics_warehouse": "analytics_fixture",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        for condition in (migration._PREVIOUS, migration._CURRENT):
            sql = f"SELECT ({condition}) FROM (SELECT ? fixture_ref, ? env_kind, ? env_version)"
            for ref, expected_kind in fixtures.items():
                versions = {"sandbox-v1"}
                if condition == migration._CURRENT:
                    versions.add("sandbox-v2")
                if ref == "support_customer":
                    versions = {"environment-v2"}
                for kind in fixtures.values():
                    for version in ("environment-v2", "sandbox-v1", "sandbox-v2", "sandbox-v3"):
                        allowed = db.execute(sql, (ref, kind, version)).fetchone()[0]
                        assert bool(allowed) == (kind == expected_kind and version in versions)


def test_downgrade_checks_retained_v2_before_replacing_constraint(monkeypatch):
    migration = import_module("migrations.versions.0107_sandbox_v2")
    operations = MagicMock()
    monkeypatch.setattr(migration, "op", operations)
    operations.execute.side_effect = RuntimeError("retained v2")
    with pytest.raises(RuntimeError, match="retained v2"):
        migration.downgrade()
    guard = operations.execute.call_args.args[0]
    assert f"IF EXISTS (SELECT 1 FROM {migration._TABLE} WHERE env_version = 'sandbox-v2')" in guard
    assert "RAISE EXCEPTION" in guard
    operations.drop_constraint.assert_not_called()
    operations.create_check_constraint.assert_not_called()
    operations.execute.side_effect = None
    migration.downgrade()
    operations.create_check_constraint.assert_called_once_with(
        migration._CHECK, migration._TABLE, migration._PREVIOUS
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["COMPLETED", "UNKNOWN_OUTCOME"])
async def test_runner_prices_agent_then_slot_then_simulator(monkeypatch, status):
    session = MagicMock(spec=AsyncSession)
    variant = MagicMock(id=uuid4())
    session.scalar.side_effect = [variant.id, variant, MagicMock()]
    session.execute.return_value.rowcount = 1
    plan = SimpleNamespace(chain=[object()], retry_policy=SimpleNamespace(max_attempts=1))
    monkeypatch.setattr(
        runner, "parse_frozen_agent_spec", MagicMock(return_value=SimpleNamespace(model_plan=plan))
    )
    monkeypatch.setattr(runner, "pricing_snapshot_ids_from_metadata", MagicMock())
    monkeypatch.setattr(runner, "validate_frozen_pricing_chain", MagicMock())
    price = SimpleNamespace(
        currency="CNY",
        input_price_per_1m=Decimal(10),
        cached_input_price_per_1m=Decimal(5),
        output_price_per_1m=Decimal(20),
    )
    monkeypatch.setattr(runner, "load_pricing_snapshots", AsyncMock(return_value=[price]))
    receipt = dict(
        status="COMPLETED",
        cost_amount="0.001",
        cost_currency="CNY",
        usage=dict(input_tokens=3, output_tokens=2, total_tokens=5, cached_tokens=1),
    )
    extra = receipt if status == "COMPLETED" else {"status": status}
    result = runner.CaseExecutionObservation(
        observation={"interactive_layer2": receipt, KEY: {"receipts": [receipt, extra]}},
        input_tokens=10,
        output_tokens=10,
        total_tokens=20,
        cached_tokens=2,
    )
    assert await runner.ExperimentRunner(MagicMock()).complete_case(
        session, case_id=uuid4(), observation=result
    )
    params = session.execute.await_args.args[0].compile().params
    assert result.total_tokens == 20
    if status == "COMPLETED":
        assert params["cost_amount"] == Decimal("0.00329000")
        assert params["total_tokens"] == 35 and params["cached_tokens"] == 5
    else:
        assert params["cost_amount"] is None and params["total_tokens"] is None
        assert params["observation"]["cost_status"] == "INTERACTIVE_SIMULATOR_COST_UNAVAILABLE"
        assert not params["observation"]["aggregate_billing_complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref,kind", [("ops_service", "ops_fixture"), ("analytics_warehouse", "analytics_fixture")]
)
@pytest.mark.parametrize("version", ["sandbox-v1", "sandbox-v2"])
@pytest.mark.parametrize("change", ["valid", "receipt", "handle", "version"])
async def test_retained_observation_must_match_reserved_episode(change, ref, kind, version):
    from packages.evaluation.interactive_observation import observation_envelope

    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.scalar = AsyncMock(return_value=0)
    lifecycle = InteractiveLifecycle(factory)
    identity = SimpleNamespace(workspace_id=uuid4(), case_id=uuid4())
    episode = SimpleNamespace(
        instance_id=identity.case_id,
        seed=4,
        fixture_hash="a" * 64,
        fixture_ref=ref,
        simulator_version=ALGORITHM,
        env_version=version,
        env_kind=kind,
        execution_status="RUNNING",
        cleanup_status="PENDING",
        observation_hash=None,
        assertion_hash="c" * 64,
        assertion={"passed": True},
        policy_hash="b" * 64,
    )
    lifecycle._lock_current_episode = AsyncMock(return_value=(None, None, episode))
    env = dict(
        handle=dict(
            workspace_id=str(identity.workspace_id),
            instance_id=identity.case_id.hex,
            seed=5 if change == "handle" else 4,
            fixture_hash=episode.fixture_hash,
        ),
        kind=episode.env_kind,
        version=("sandbox-v2" if version == "sandbox-v1" else "sandbox-v1")
        if change == "version"
        else episode.env_version,
        assertion=episode.assertion,
    )
    observation = {
        "environment": env,
        "simulator": {"algorithm": ALGORITHM},
        KEY: {
            "binding_hash": "e" * 64 if change == "receipt" else episode.policy_hash,
            "receipts": [],
        },
    }
    envelope = observation_envelope(runner.CaseExecutionObservation(observation=observation))
    call = lifecycle.retain_observation(identity, envelope=envelope)
    if change == "valid":
        await call
        assert episode.observation_envelope == envelope
    else:
        with pytest.raises(AgentHubError):
            await call
        session.commit.assert_not_called()
