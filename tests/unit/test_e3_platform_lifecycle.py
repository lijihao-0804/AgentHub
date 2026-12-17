from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from benchmarks.experiments.e3_support_optimization.platform_lifecycle import (
    audit_source_exposures,
    create_and_run_e3_experiment,
)


class _DatasetService:
    def __init__(self):
        self.calls = []

    async def create_dataset(self, session, **kwargs):
        self.calls.append(("create_dataset", kwargs))
        return SimpleNamespace(id=uuid4())

    async def create_version(self, session, **kwargs):
        self.calls.append(("create_version", kwargs))
        return SimpleNamespace(id=uuid4())

    async def publish_version(self, session, **kwargs):
        self.calls.append(("publish_version", kwargs))
        return SimpleNamespace(id=kwargs["version_id"], status="PUBLISHED")


class _ExperimentService:
    def __init__(self):
        self.calls = []
        self.experiment_id = uuid4()

    async def create_experiment(self, session, **kwargs):
        self.calls.append(("create_experiment", kwargs))
        return SimpleNamespace(id=self.experiment_id)

    async def add_variant(self, session, **kwargs):
        self.calls.append(("add_variant", kwargs))

    async def finalize_experiment(self, session, **kwargs):
        self.calls.append(("finalize_experiment", kwargs))
        return SimpleNamespace(id=self.experiment_id, status="READY")

    async def create_run(self, session, **kwargs):
        self.calls.append(("create_run", kwargs))
        return SimpleNamespace(id=uuid4()), 1


class _Runner:
    def __init__(self):
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)


@pytest.mark.asyncio
async def test_lifecycle_publishes_freezes_creates_platform_run_then_executes():
    dataset_service = _DatasetService()
    experiment_service = _ExperimentService()
    runner = _Runner()
    cases = [
        {
            "case_key": "dev-1",
            "split": "DEV",
            "category": "INTERACTIVE",
            "input": {"task": "supplied fixture"},
            "expected": {},
            "ordinal": 0,
        }
    ]
    variant = {
        "label": "B0",
        "agent_version_id": uuid4(),
        "pricing_snapshot_id": uuid4(),
        "ordinal": 0,
    }

    order = []

    async def after_publish(session, dataset, version):
        order.append(("after_publish", version.status))

    async def before_run(session, run):
        order.append(("before_run", run.id))

    result = await create_and_run_e3_experiment(
        object(),
        context=object(),
        cases=cases,
        dataset_name="E3 DEV",
        split="DEV",
        purpose="DEVELOPMENT",
        variants=[variant],
        runner=runner,
        dataset_service=dataset_service,
        experiment_service=experiment_service,
        after_publish=after_publish,
        before_run=before_run,
    )

    assert [name for name, _ in dataset_service.calls] == [
        "create_dataset",
        "create_version",
        "publish_version",
    ]
    assert [name for name, _ in experiment_service.calls] == [
        "create_experiment",
        "add_variant",
        "finalize_experiment",
        "create_run",
    ]
    assert result.dataset_version.status == "PUBLISHED"
    assert result.experiment.status == "READY"
    assert result.holdout_exposure_index == 1
    assert order == [("after_publish", "PUBLISHED"), ("before_run", result.run.id)]
    assert runner.calls == [
        {"run_id": result.run.id, "owner": "e3-platform-lifecycle", "settings": None}
    ]


@pytest.mark.asyncio
async def test_lifecycle_rejects_mixed_split_before_persistence():
    datasets = _DatasetService()
    experiments = _ExperimentService()
    with pytest.raises(ValueError, match="every supplied case"):
        await create_and_run_e3_experiment(
            object(),
            context=object(),
            cases=[{"case_key": "h1", "split": "HOLDOUT"}],
            dataset_name="E3",
            split="DEV",
            purpose="DEVELOPMENT",
            variants=[],
            runner=_Runner(),
            dataset_service=datasets,
            experiment_service=experiments,
        )
    assert datasets.calls == []
    assert experiments.calls == []


@pytest.mark.asyncio
async def test_val_source_cases_are_persisted_and_experimented_as_dev():
    datasets = _DatasetService()
    experiments = _ExperimentService()
    case = {
        "case_key": "val-1",
        "split": "VAL",
        "category": "INTERACTIVE",
        "input": {},
        "expected": {},
        "ordinal": 0,
    }
    await create_and_run_e3_experiment(
        object(),
        context=object(),
        cases=[case],
        dataset_name="E3 VAL",
        split="VAL",
        purpose="DEVELOPMENT",
        variants=[],
        runner=_Runner(),
        dataset_service=datasets,
        experiment_service=experiments,
    )
    assert datasets.calls[1][1]["items"][0]["split"] == "DEV"
    assert experiments.calls[0][1]["split"] == "DEV"


@pytest.mark.asyncio
async def test_source_exposure_audit_counts_events_without_case_payload():
    item_id, version_id, dataset_id, exposure_id, run_id, result_id = [uuid4() for _ in range(6)]

    class Session:
        def __init__(self, *, has_history):
            self.has_history = has_history
            self.calls = 0

        async def execute(self, statement):
            self.calls += 1
            rows = [
                [(item_id, version_id, "case-A", {"source_id": "source-A"})]
                if self.has_history
                else [],
                [(version_id, exposure_id)] if self.has_history else [],
                [(version_id, run_id)] if self.has_history else [],
                [(version_id, result_id)] if self.has_history else [],
                [dataset_id] if self.has_history else [],
                [dataset_id] if self.has_history else [],
            ][self.calls - 1]
            return SimpleNamespace(
                all=lambda: rows,
                scalars=lambda: SimpleNamespace(all=lambda: rows),
            )

    result = await audit_source_exposures(
        Session(has_history=True),
        Session(has_history=False),
        workspace_id=uuid4(),
        original_workspace_id=uuid4(),
        source_keys=["source-A", "source-B"],
        case_keys=["case-A"],
    )
    assert result["current"]["exposure_events"] == 1
    assert result["current"]["prior_runs"] == 1
    assert result["current"]["case_results"] == 1
    assert result["current"]["answer_grants"] == 1
    assert result["current"]["matched_case_keys"] == ["case-A", "source-A"]
    assert result["original"]["versions"] == 0
    assert result["verified_zero"] is False


@pytest.mark.asyncio
async def test_source_audit_zero_requires_both_distinct_workspaces_to_be_clear():
    class EmptySession:
        async def execute(self, statement):
            return SimpleNamespace(all=lambda: [], scalars=lambda: SimpleNamespace(all=lambda: []))

    result = await audit_source_exposures(
        EmptySession(),
        EmptySession(),
        workspace_id=uuid4(),
        original_workspace_id=uuid4(),
        source_keys=["source-never-seen"],
    )
    assert result["verified_zero"] is True
