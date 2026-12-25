"""Offline checks of the native trial binder using synthetic rows and versions."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.experiments import ExperimentService, _freeze_interactive
from packages.evaluation.policy.policy import policy_version_hash
from scripts import eval41_experiment as trial
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_trials import trial_item
from tests.unit.test_e4_experiment import WORKSPACE, _version


def test_compiler_rows_with_shared_openings_keep_separate_five_turn_identities():
    items = [trial_item(case, ordinal=i) for i, case in enumerate(refund_cases())]
    snapshot = trial._trial_items(items)
    assert snapshot == items
    assert len({row["input"]["task"] for row in items}) == 1
    assert len({row["source_provenance"]["prompt_hash"] for row in items}) > 1
    items[0]["input"]["simulator"]["scripted_messages"].clear()
    assert len(snapshot[0]["input"]["simulator"]["scripted_messages"]) == 4


@pytest.mark.parametrize(
    "path,value",
    [
        ("split", "HOLDOUT"),
        ("category", "KNOWLEDGE_QA"),
        ("input.environment_ref", "support_customer"),
        ("input.simulator.scripted_messages", ["changed"] * 4),
        ("expected.assertions.effect_count", True),
        ("expected.assertions.sequence", ["execute"] * 5),
        ("source_provenance.source_kind", "eval4-experiment-b"),
        ("source_provenance.family_id", "renamed"),
        ("source_provenance.source_group_id", "renamed"),
        ("source_provenance.family_hash", "a" * 64),
        ("source_provenance.prompt_hash", "b" * 64),
    ],
)
def test_item_drift_is_refused(path, value):
    row = trial_item(refund_cases()[0])
    parent = row
    *fields, key = path.split(".")
    for field in fields:
        parent = parent[field]
    parent[key] = value
    with pytest.raises((ValueError, AgentHubError)):
        trial._trial_items([row])


@pytest.mark.parametrize(
    "section,changes",
    [
        ("model", {"retry_policy": {"max_attempts": 2}}),
        ("model", {"fallback_chain": ["other"]}),
        ("runtime", {"working_state_enabled": True}),
        ("runtime", {"memory": {"thread_history_search": True}}),
        ("runtime", {"memory": {"long_term_memory": True}}),
        (
            "retrieval",
            {"knowledge_bindings": [{"binding_mode": "LATEST", "knowledge_base_id": str(uuid4())}]},
        ),
    ],
)
def test_version_cannot_enable_auxiliary_calls_or_bindings(section, changes):
    version = _version("baseline")
    version.resolved_spec[section].update(changes)
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    with pytest.raises((ValueError, AgentHubError)):
        trial._model_route(version)


@pytest.fixture
def publication(monkeypatch):
    context = WorkspaceExecutionContext(
        workspace_id=str(WORKSPACE),
        permissions={"evaluation_manage", "evaluation_run"},
        organization={
            "principal": {"request_id": "unit", "trace_id": "unit", "user_id": str(uuid4())},
            "organization_id": str(uuid4()),
            "org_role": "OWNER",
        },
    )
    access = SimpleNamespace(context=context)
    monkeypatch.setattr(trial.TenantService, "get_workspace_access", AsyncMock(return_value=access))
    outer, work = MagicMock(spec=AsyncSession), MagicMock(spec=AsyncSession)
    outer.sync_session = None
    savepoint = MagicMock()
    connection = SimpleNamespace(
        dialect=dialect(),
        get_isolation_level=AsyncMock(return_value="READ COMMITTED"),
        begin_nested=lambda: savepoint,
    )
    outer.connection.return_value = connection
    child = MagicMock(return_value=nullcontext(work))
    monkeypatch.setattr(trial, "AsyncSession", child)
    datasets = create_autospec(trial.EvaluationDatasetService, instance=True)
    service = create_autospec(trial.ExperimentService, instance=True)
    monkeypatch.setattr(trial, "EvaluationDatasetService", lambda: datasets)
    monkeypatch.setattr(trial, "ExperimentService", lambda: service)
    versions = [_version("baseline"), _version("candidate")]
    service._load_agent_version.side_effect = versions
    dataset_id = uuid4()
    datasets.create_dataset.return_value = SimpleNamespace(id=dataset_id)
    datasets.create_version.return_value = datasets.publish_version.return_value = SimpleNamespace(
        id=uuid4()
    )
    # Exercise the real policy publication service with an in-memory row lookup.
    policy_id = uuid4()
    added = []

    def add(row):
        row.id = policy_id if added else uuid4()
        added.append(row)

    work.add.side_effect = add
    work.scalar.side_effect = lambda _: added[-1] if len(added) == 2 else None
    policy = {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
    binding = {
        "version_id": str(policy_id),
        "mode": "SANDBOX",
        "policy_hash": policy_version_hash(policy),
    }
    spec = {
        "runtime": {"execution_policy": binding},
        "evaluator_manifest": {
            "interactive_environments": {trial.REFUND: ENVIRONMENTS.binding(trial.REFUND)}
        },
    }
    experiment = SimpleNamespace(id=uuid4(), build_sha="b" * 40, spec_json=spec)
    service.create_experiment.return_value = service.finalize_experiment.return_value = experiment
    run = SimpleNamespace(id=uuid4(), execution_policy_version_id=policy_id)
    service.create_run.return_value = run, None
    args = dict(
        session=outer,
        context=context,
        items=[trial_item(refund_cases()[0])],
        baseline_version_id=uuid4(),
        candidate_version_id=uuid4(),
        pricing_snapshot_id=uuid4(),
        method_hash="c" * 64,
        build_sha=experiment.build_sha,
    )
    return SimpleNamespace(
        args=args,
        access=access,
        work=work,
        child=child,
        savepoint=savepoint,
        datasets=datasets,
        service=service,
        versions=versions,
        added=added,
        run=run,
        spec=spec,
    )


@pytest.mark.asyncio
async def test_published_sandbox_bound_to_both_arms_without_committing_caller(publication):
    p = publication
    assert await trial.create_trial_run(**p.args) == p.run.id
    assert p.child.call_args.kwargs["join_transaction_mode"] == "create_savepoint"
    p.args["session"].commit.assert_not_awaited()
    p.work.commit.assert_awaited_once()
    assert p.datasets.publish_version.await_args.kwargs["strict"] is True
    policy = p.added[-1]
    assert policy.status == "PUBLISHED" and policy.mode == "SANDBOX"
    assert policy.effect_allowlist == ["READ", "WRITE"]
    created = p.service.create_experiment.await_args.kwargs
    assert created["execution_policy_version_id"] == policy.id
    assert created["budget_policy"] == {"max_concurrency": 2, "case_timeout_seconds": 180}
    assert (created["purpose"], created["split"], created["repetitions"]) == (
        "DEVELOPMENT",
        "DEV",
        1,
    )
    assert created["evidence_level"] == "CONTROLLED_SIMULATION"
    # Cross-check the exact native projections used by create/finalize, without a DB.
    manifest = {}
    await _freeze_interactive(
        p.work,
        manifest,
        [row["input"] for row in p.args["items"]],
        workspace_id=WORKSPACE,
        purpose=created["purpose"],
        budget_policy=created["budget_policy"],
        profile=None,
        pricing_id=None,
        seed=None,
        max_turns=None,
    )
    assert (
        manifest["interactive_environments"]
        == p.spec["evaluator_manifest"]["interactive_environments"]
    )
    runtime = await ExperimentService()._runtime_binding_spec(
        p.work,
        SimpleNamespace(
            workspace_id=WORKSPACE,
            execution_policy_version_id=policy.id,
            profile_version_id=None,
            environment_profile_version_id=None,
            budget_policy=created["budget_policy"],
        ),
    )
    assert runtime["execution_policy"] == p.spec["runtime"]["execution_policy"]
    arms = [call.kwargs for call in p.service.add_variant.await_args_list]
    assert [arm["label"] for arm in arms] == ["baseline", "candidate"]
    for arm in arms:
        assert arm["agent_version_id"] == p.args[arm["label"] + "_version_id"]
        assert arm["pricing_snapshot_id"] == p.args["pricing_snapshot_id"]
        assert arm["variant_metadata"] == {"method_hash": p.args["method_hash"]}
    assert p.service.create_run.await_args.kwargs["commit"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("split", "HOLDOUT"),
        ("evidence_level", "REAL_PROVIDER"),
        ("build_sha", None),
        ("method_hash", "bad"),
        ("repetitions", True),
        ("repetitions", 6),
    ],
)
async def test_invalid_request_never_opens_transaction(publication, field, value):
    args = publication.args
    args[field] = value
    with pytest.raises(ValueError):
        await trial.create_trial_run(**args)
    args["session"].flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_overlap_uses_business_namespace_and_only_reads_ids(publication):
    p = publication
    p.work.scalar.side_effect = None
    p.work.scalar.return_value = uuid4()
    with pytest.raises(AgentHubError) as error:
        await trial.create_trial_run(**p.args)
    assert error.value.code == "EVAL4_PAPER_OVERLAP"
    assert p.work.execute.await_args.args[1] == {"key": f"eval41-business:{WORKSPACE}"}
    query = p.work.scalar.await_args.args[0]
    assert list(query.selected_columns.keys()) == ["id"]
    params = query.compile(dialect=dialect()).params.values()
    assert "eval41-business" in params and "HOLDOUT" in params and WORKSPACE in params
    for key in ("family_hash", "prompt_hash"):
        assert [p.args["items"][0]["source_provenance"][key]] in params
    p.datasets.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "revoked",
        "workspace",
        "route",
        "tools",
        "build",
        "policy",
        "policy_hash",
        "environment",
        "exposure",
        "run_policy",
    ],
)
async def test_failed_publication_exits_savepoint_with_error(publication, fault):
    p = publication
    if fault == "revoked":
        p.access.context = p.access.context.model_copy(update={"permissions": frozenset()})
    elif fault == "workspace":
        p.access.context = p.access.context.model_copy(update={"workspace_id": str(uuid4())})
    elif fault == "route":
        p.versions[1].resolved_spec["model"]["provider_egress"]["base_url"] = (
            "https://other.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        )
    elif fault == "tools":
        p.versions[1].resolved_spec["tools"] = [{"identity": "query_customer"}]
    elif fault == "build":
        p.args["build_sha"] = "d" * 40
    elif fault == "policy":
        p.spec["runtime"]["execution_policy"]["mode"] = "READ_ONLY"
    elif fault == "policy_hash":
        p.spec["runtime"]["execution_policy"]["policy_hash"] = policy_version_hash(
            {"mode": "SANDBOX", "effect_allowlist": ["READ"]}
        )
    elif fault == "environment":
        p.spec["evaluator_manifest"]["interactive_environments"] = {}
    elif fault == "exposure":
        p.service.create_run.return_value = p.run, 1
    elif fault == "run_policy":
        p.run.execution_policy_version_id = uuid4()
    p.versions[1].resolved_spec_hash = canonical_json_hash(p.versions[1].resolved_spec)
    with pytest.raises((AgentHubError, ValueError)) as error:
        await trial.create_trial_run(**p.args)
    assert p.savepoint.__aexit__.await_args.args[1] is error.value
    p.work.commit.assert_not_awaited()
    if fault in {"workspace", "revoked", "tools", "route"}:
        p.datasets.create_dataset.assert_not_awaited()
    if fault not in {"exposure", "run_policy"}:
        p.service.create_run.assert_not_awaited()
