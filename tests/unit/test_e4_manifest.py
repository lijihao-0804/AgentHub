"""Exercise native creation and worker admission with synthetic structural flags only."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from packages.control_plane.rbac import EVALUATION_MANAGE, EVALUATION_RUN
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import execution_contract
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.reproducibility import (
    CLOSED_EVIDENCE_MANIFEST_KEY,
    default_evaluator_manifest,
    experiment_spec_hash,
)
from packages.evaluation.runner import ExperimentRunner

BUILD = StaticBuildIdentityProvider("a" * 40)


@pytest.fixture
def plan(monkeypatch):
    # Exercise the actual SQL predicate. SQLite also understands PostgreSQL's ->> operator.
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE evaluation_dataset_items "
        "(id INTEGER PRIMARY KEY, workspace_id, dataset_version_id,"
        " split, category, expected, input)"
    )
    workspace = uuid4()
    dataset = SimpleNamespace(
        id=uuid4(), status="PUBLISHED", content_hash="b" * 64, schema_version=1
    )
    context = SimpleNamespace(
        workspace_id=str(workspace),
        user_id=str(uuid4()),
        permissions={EVALUATION_MANAGE, EVALUATION_RUN},
    )
    service = ExperimentService(BUILD)
    monkeypatch.setattr(service, "_validate_budget_policy", Mock())
    monkeypatch.setattr(
        ExperimentService, "_check_knowledge_exclusions", AsyncMock(return_value=None)
    )
    variant = SimpleNamespace(
        id=uuid4(),
        ordinal=0,
        label="synthetic",
        agent_version_id=uuid4(),
        resolved_spec_hash="c" * 64,
        effective_knowledge_snapshots=[],
        pricing_snapshot_id=uuid4(),
        pricing_snapshot_hash="d" * 64,
        variant_metadata={},
        variant_hash="e" * 64,
    )

    def add(
        split="DEV",
        category="KNOWLEDGE_QA",
        strategy=CLOSED_EVIDENCE_V1,
        workspace_id=workspace,
        version=dataset.id,
        expected=None,
    ):
        db.execute(
            "INSERT INTO evaluation_dataset_items VALUES (NULL, ?, ?, ?, ?, ?, '{}')",
            (
                str(workspace_id),
                str(version),
                split,
                category,
                json.dumps(expected if expected is not None else {"scoring_strategy": strategy}),
            ),
        )

    def session_for(*objects):
        pending = iter(objects)

        async def scalar(query):
            sql = str(
                query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
            )
            if sql.startswith("SELECT EXISTS"):
                return bool(db.execute(sql).fetchone()[0])
            if sql.startswith("SELECT count("):
                return db.execute(sql).fetchone()[0]
            return next(pending)

        session = MagicMock()
        session.scalar = AsyncMock(side_effect=scalar)
        session.scalars = AsyncMock(side_effect=[[variant], []])
        session.execute = AsyncMock(return_value=[])
        session.commit = AsyncMock()
        session.get = AsyncMock(return_value=None)
        return session

    def create(split="DEV", *, legacy=True):
        session = session_for(dataset, None)
        experiment = asyncio.run(
            service.create_experiment(
                session,
                context=context,
                name="synthetic",
                description=None,
                dataset_version_id=dataset.id,
                split=split,
                legacy_mode=legacy,
                purpose="DEVELOPMENT" if split == "DEV" else "HOLDOUT_VALIDATION",
                budget_policy={} if split == "DEV" else {"holdout_max_exposures": 1},
            )
        )
        session.commit.assert_awaited_once()
        experiment.id = uuid4()
        return experiment

    def ready(experiment):
        # Rehash even intentionally incorrect versions to isolate semantic admission.
        experiment.status = "READY"
        experiment.spec_json = service._project_definition(
            experiment, [variant], asyncio.run(service._runtime_binding_spec(None, experiment))
        )
        experiment.spec_hash = experiment_spec_hash(experiment.spec_json)
        return SimpleNamespace(
            id=uuid4(),
            workspace_id=workspace,
            experiment_id=experiment.id,
            dataset_version_id=dataset.id,
            dataset_hash=dataset.content_hash,
            experiment_spec_hash=experiment.spec_hash,
            git_commit=experiment.build_sha,
            split=experiment.split,
            purpose=experiment.purpose,
            repetitions=1,
            profile_version_id=None,
            environment_profile_version_id=None,
            execution_policy_version_id=None,
            evidence_level=experiment.evidence_level,
            budget_policy=experiment.budget_policy,
            status="RUNNING",
        )

    runner = ExperimentRunner(MagicMock(), build_identity_provider=BUILD)
    runner._validate_variant = AsyncMock()

    def dispatch(experiment):
        run = ready(experiment)
        session = session_for(run, experiment, dataset)
        asyncio.run(runner._validate_execution_plan(session, run_id=run.id))

    try:
        yield SimpleNamespace(
            add=add,
            create=create,
            ready=ready,
            dispatch=dispatch,
            runner=runner,
            session_for=session_for,
            service=service,
            context=context,
        )
    finally:
        db.close()


def test_only_selected_workspace_version_split_and_category_enable_closed(plan):
    plan.add(strategy="EXACT_MATCH")
    plan.add(category="TOOL")
    plan.add(version=uuid4())
    plan.add(workspace_id=uuid4())
    plan.add(split="HOLDOUT")
    dev = plan.create()
    assert dev.evaluator_manifest == {
        **default_evaluator_manifest(),
        "legacy_runtime_semantics": True,
    }
    plan.dispatch(dev)
    held = plan.create("HOLDOUT")
    assert (
        held.evaluator_manifest["evaluator_versions"][CLOSED_EVIDENCE_MANIFEST_KEY]
        == CLOSED_EVIDENCE_V1
    )
    plan.dispatch(held)
    assert plan.runner._validate_variant.await_count == 2


def _requirement():
    return {
        "execution_contract": {
            "version": execution_contract.VERSION,
            "required": [{"tool": "read", "arguments_hash": "0" * 64}],
        }
    }


@pytest.mark.parametrize("category", ["TOOL", "INTERACTIVE", "MULTI_STEP"])
def test_only_selected_split_pins_execution_outcomes(plan, category):
    plan.add(strategy="EXACT_MATCH")
    plan.add(category=category, expected=_requirement(), workspace_id=uuid4())
    plan.add(category=category, expected=_requirement(), version=uuid4())
    plan.add(category=category, expected=_requirement(), split="HOLDOUT")
    plan.add(split="HOLDOUT")  # A mixed split freezes both independent evaluators.
    dev = plan.create()
    assert execution_contract.MANIFEST_KEY not in dev.evaluator_manifest["evaluator_versions"]
    plan.dispatch(dev)
    held = plan.create("HOLDOUT")
    assert held.evaluator_manifest == {
        **default_evaluator_manifest(closed_evidence=True, execution_outcomes=True),
        "legacy_runtime_semantics": True,
    }
    plan.dispatch(held)


@pytest.mark.parametrize("replacement", [None, False, "execution-outcome-v2"])
def test_unbound_execution_requirements_prevent_worker_dispatch(plan, replacement):
    plan.add(category="TOOL", expected=_requirement())
    experiment = plan.create()
    versions = experiment.evaluator_manifest["evaluator_versions"]
    if replacement is None:
        del versions[execution_contract.MANIFEST_KEY]
    else:
        versions[execution_contract.MANIFEST_KEY] = replacement
    with pytest.raises(AgentHubError) as error:
        plan.dispatch(experiment)
    assert error.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"
    plan.runner._validate_variant.assert_not_called()


def test_unbound_execution_requirements_prevent_holdout_exposure(plan):
    plan.add(category="TOOL", split="HOLDOUT", expected=_requirement())
    experiment = plan.create("HOLDOUT")
    del experiment.evaluator_manifest["evaluator_versions"][execution_contract.MANIFEST_KEY]
    plan.ready(experiment)
    session = plan.session_for(experiment)
    with pytest.raises(AgentHubError) as error:
        asyncio.run(
            plan.service.create_run(session, context=plan.context, experiment_id=experiment.id)
        )
    assert error.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"
    session.add.assert_not_called()
    session.execute.assert_not_called()
    session.commit.assert_not_called()


def test_unrequested_execution_binding_does_not_upgrade_legacy_split(plan):
    plan.add(strategy="EXACT_MATCH")
    experiment = plan.create()
    experiment.evaluator_manifest["evaluator_versions"][execution_contract.MANIFEST_KEY] = (
        execution_contract.VERSION
    )
    with pytest.raises(AgentHubError) as error:
        plan.dispatch(experiment)
    assert error.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"


def test_default_policy_creation_freezes_closed_identity(plan, monkeypatch):
    policy_id = uuid4()
    monkeypatch.setattr(
        plan.service, "_default_read_only_policy", AsyncMock(return_value=policy_id)
    )
    plan.add()
    experiment = plan.create(legacy=False)
    assert experiment.execution_policy_version_id == policy_id
    assert experiment.evaluator_manifest == default_evaluator_manifest(closed_evidence=True)


def test_one_closed_row_in_mixed_split_freezes_identity(plan):
    plan.add(strategy="NORMALIZED_MATCH")
    plan.add()
    experiment = plan.create()
    assert experiment.evaluator_manifest == {
        **default_evaluator_manifest(closed_evidence=True),
        "legacy_runtime_semantics": True,
    }
    plan.dispatch(experiment)
    plan.runner._validate_variant.assert_awaited_once()


@pytest.mark.parametrize("version", [None, "CLOSED_EVIDENCE_V2", False])
def test_worker_rejects_missing_or_invalid_identity_even_with_matching_spec_hash(plan, version):
    plan.add()
    experiment = plan.create()
    versions = experiment.evaluator_manifest["evaluator_versions"]
    if version is None:
        del versions[CLOSED_EVIDENCE_MANIFEST_KEY]
    else:
        versions[CLOSED_EVIDENCE_MANIFEST_KEY] = version
    with pytest.raises(AgentHubError) as error:
        plan.dispatch(experiment)
    assert error.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"
    plan.runner._validate_variant.assert_not_called()


def test_missing_binding_blocks_run_before_exposure(plan):
    plan.add(split="HOLDOUT")
    experiment = plan.create("HOLDOUT")
    del experiment.evaluator_manifest["evaluator_versions"][CLOSED_EVIDENCE_MANIFEST_KEY]
    plan.ready(experiment)
    session = plan.session_for(experiment)
    with pytest.raises(AgentHubError) as error:
        asyncio.run(
            plan.service.create_run(session, context=plan.context, experiment_id=experiment.id)
        )
    assert error.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"
    session.add.assert_not_called()
    session.execute.assert_not_called()
    session.commit.assert_not_called()


def test_worker_rejects_unrelated_closed_identity(plan):
    plan.add(strategy="EXACT_MATCH")
    experiment = plan.create()
    experiment.evaluator_manifest["evaluator_versions"][CLOSED_EVIDENCE_MANIFEST_KEY] = (
        CLOSED_EVIDENCE_V1
    )
    with pytest.raises(AgentHubError) as error:
        plan.dispatch(experiment)
    assert error.value.code == "EXPERIMENT_EVALUATOR_VERSION_MISMATCH"


@pytest.mark.parametrize("wrong_split", [True, False])
@pytest.mark.parametrize("execution", [True, False])
def test_wrong_closed_case_binding_cannot_reach_driver(plan, wrong_split, execution):
    plan.add()
    run = plan.ready(plan.create())
    item = SimpleNamespace(
        id=uuid4(),
        category="TOOL" if execution else "KNOWLEDGE_QA",
        expected=_requirement() if execution else {"scoring_strategy": CLOSED_EVIDENCE_V1},
        split="HOLDOUT" if wrong_split else run.split,
        dataset_version_id=run.dataset_version_id if wrong_split else uuid4(),
    )
    case = SimpleNamespace(dataset_item_id=item.id, experiment_variant_id=uuid4())
    session = plan.session_for(SimpleNamespace(id=case.experiment_variant_id), item)
    plan.runner.session_factory.return_value.__aenter__.return_value = session
    plan.runner._active_case = AsyncMock(return_value=case)
    plan.runner._prepare_driver = AsyncMock()
    with pytest.raises(AgentHubError) as error:
        asyncio.run(plan.runner._drive_case(run, case, asyncio.Event()))
    assert error.value.code == "EVALUATION_PLAN_INVALID"
    plan.runner._prepare_driver.assert_not_called()
