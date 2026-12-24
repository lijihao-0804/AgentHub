"""Synthetic binding through the real external register and CLI, with no database."""

from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import external
from scripts import external_evaluation as cli
from scripts import voice_platform_bind as voice

pytestmark = pytest.mark.asyncio


@pytest.fixture
def lab(monkeypatch):
    workspace, actor, version = uuid4(), uuid4(), uuid4()
    identity = dict(
        workspace_id=str(workspace),
        actor_id=str(actor),
        version_id=str(version),
        spec_hash="b" * 64,
    )
    rows = [dict(id="private-key", question="synthetic question")]
    build = "a" * 40
    plan = dict(
        request_id=str(uuid4()),
        channel="VOICE",
        client_build="c" * 40,
        method_hash="d" * 64,
        max_cost_cny="0",
    )
    factory = MagicMock()
    engine = MagicMock()
    factory.kw = {"bind": engine}
    engine.url.get_backend_name.return_value = "postgresql"
    engine.url.host = "127.0.0.1"
    session = factory.return_value.__aenter__.return_value
    session.scalar = AsyncMock(return_value=None)
    session.add = MagicMock()
    ctx = Obj(user_id=str(actor), permissions={"evaluation_manage", "evaluation_run"})
    monkeypatch.setattr(
        voice.TenantService, "get_workspace_access", AsyncMock(return_value=Obj(context=ctx))
    )
    datasets = AsyncMock()
    for method in (
        "create_dataset",
        "create_version",
        "publish_version",
        "create_pricing_snapshot",
    ):
        getattr(datasets, method).return_value = Obj(id=uuid4())
    monkeypatch.setattr(voice, "EvaluationDatasetService", lambda: datasets)
    exp = Obj(
        id=uuid4(),
        workspace_id=workspace,
        dataset_version_id=uuid4(),
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        budget_policy={"holdout_max_exposures": 1},
        repetitions=1,
    )
    variant = Obj(
        id=uuid4(),
        experiment_id=exp.id,
        agent_version_id=version,
        resolved_spec_hash=identity["spec_hash"],
    )
    run = Obj(
        id=uuid4(),
        experiment_id=exp.id,
        workspace_id=workspace,
        created_by=actor,
        dataset_version_id=exp.dataset_version_id,
        split=exp.split,
        purpose=exp.purpose,
        git_commit=build,
        experiment_spec_hash="e" * 64,
        dataset_hash="f" * 64,
        profile_version_id=None,
        repetitions=1,
    )
    service = external.ExperimentService
    for method, result in dict(
        create_experiment=exp,
        add_variant=variant,
        finalize_experiment=exp,
        get_experiment=exp,
        list_variants=[variant],
        create_run=(run, 1),
        request_run_cancel=None,
    ).items():
        monkeypatch.setattr(service, method, AsyncMock(return_value=result))
    session.execute = AsyncMock(side_effect=[None, Obj(all=lambda: [(uuid4(), rows[0]["id"])])])
    return Obj(
        args=(factory, identity, "1" * 64, rows, build),
        plan=plan,
        engine=engine,
        session=session,
        variant=variant,
        run=run,
        service=service,
        datasets=datasets,
    )


async def test_external_register_and_recover_once(lab, tmp_path):
    binding = await voice.bind_external(*lab.args, plan=lab.plan)
    assert lab.args[0].call_args.kwargs["join_transaction_mode"] == "create_savepoint"
    assert lab.run.status == "RUNNING" and lab.run.external_request_id == UUID(
        lab.plan["request_id"]
    )
    assert lab.run.external_execution["exposure_index"] == 1
    assert lab.service.create_run.call_args.kwargs["commit"] is False
    assert lab.service.create_experiment.call_args.kwargs["budget_policy"] == {
        "holdout_max_exposures": 1
    }
    path = tmp_path / "manifest.json"
    cli.save(path, binding)
    assert cli.Manifest.model_validate(cli.read_json(path)) == binding
    assert binding.plan.channel == "VOICE"
    assert binding.trials[0].case_key_hash == canonical_json_hash("private-key")
    assert all(value not in path.read_text() for value in lab.args[3][0].values())
    case = lab.session.add.call_args.args[0]
    assert case.status == "PENDING"
    lab.variant.variant_metadata = lab.service.add_variant.call_args.kwargs["variant_metadata"]
    lab.session.scalar.side_effect = [lab.variant, lab.run.id, lab.run]
    trial = (case, "private-key", lab.variant.agent_version_id, lab.variant.resolved_spec_hash)
    lab.session.execute.side_effect = [None, Obj(all=lambda: [trial])]
    assert await voice.bind_external(*lab.args, plan=binding.plan) == binding
    lab.service.create_run.assert_awaited_once()
    lab.service.request_run_cancel.assert_not_awaited()
    lab.datasets.create_dataset.assert_awaited_once()


async def test_same_seal_different_request_does_not_republish(lab):
    lab.variant.variant_metadata = voice._metadata(*lab.args[1:], None)
    lab.session.scalar.side_effect = [lab.variant, None]
    with pytest.raises(ValueError):
        await voice.bind_external(*lab.args, plan=lab.plan)
    lab.datasets.create_dataset.assert_not_awaited()
    lab.service.create_run.assert_not_awaited()


@pytest.mark.parametrize("legacy", [True, False])
async def test_bound_manifest_blocks_republication_even_with_changed_rows(lab, legacy):
    lab.session.scalar.side_effect = [uuid4()] if legacy else [None, uuid4()]
    if legacy:
        with pytest.raises(ValueError, match="already bound"):
            await voice.bind(*lab.args)
    else:
        with pytest.raises(ValueError, match="already bound"):
            await voice.bind_external(*lab.args, plan=lab.plan)
    lab.datasets.create_dataset.assert_not_awaited()
    lab.service.create_run.assert_not_awaited()


async def test_invalid_trial_rolls_back_outer_transaction(lab):
    lab.variant.agent_version_id = uuid4()
    with pytest.raises(ValueError):
        await voice.bind_external(*lab.args, plan=lab.plan)
    lab.session.commit.assert_awaited_once()
    assert lab.engine.begin.return_value.__aexit__.call_args.args[0] is ValueError


@pytest.mark.parametrize("change", [{"channel": "COACH"}, {"max_cost_cny": None}])
async def test_invalid_plan_before_publication(lab, change):
    with pytest.raises(ValueError):
        await voice.bind_external(*lab.args, plan=lab.plan | change)
    lab.engine.begin.assert_not_called()
