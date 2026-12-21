"""Compatibility contracts for the evaluation package split."""

import ast
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from uuid import uuid4

import pytest

from packages.core.database import Base
from packages.evaluation import datasets, environments, execution, governance, statistics
from packages.evaluation.interactive_observation import (
    observation_envelope,
    observation_from_envelope,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("legacy", "owner"),
    [
        ("service", datasets),
        ("validation", datasets),
        ("scenario_contracts", datasets),
        ("driver_router", execution),
        ("environment", environments),
        ("environment_registry", environments),
        ("user_simulator", environments),
        ("approval", governance),
        ("build_identity", governance),
    ],
)
def test_previous_exports_share_implementations(legacy, owner):
    module = import_module(f"packages.evaluation.{legacy}")
    assert module.__all__
    for name in module.__all__:
        assert name in owner.__all__
        assert getattr(module, name) is getattr(owner, name)


def test_driver_contracts_survive_old_imports_and_replay():
    from packages.evaluation import drivers, runner

    for name in ("CaseExecutionDriver", "PreparedCaseExecution", "CaseExecutionObservation"):
        assert getattr(drivers, name) is getattr(runner, name) is getattr(execution, name)
    original = runner.CaseExecutionObservation(
        observation={"category": "INTERACTIVE"},
        agent_run_id=uuid4(),
        cost_amount=Decimal("0.013"),
        model_attempts=({"status": "SUCCEEDED"},),
    )
    assert observation_from_envelope(observation_envelope(original)) == original


def test_operational_paths_share_single_owners():
    from apps.api.routes import evaluation as api
    from apps.worker.tasks import evaluation as worker
    from packages import evaluation
    from packages.evaluation import env_registry, models, statistics_service

    assert api.EvaluationDatasetService is evaluation.EvaluationDatasetService
    assert evaluation.EvaluationDatasetService is datasets.EvaluationDatasetService
    assert worker.EvaluationApprovalActorProvider is governance.EvaluationApprovalActorProvider
    assert worker.EvaluationDriverRouter is execution.EvaluationDriverRouter
    assert worker.ENVIRONMENTS is environments.ENVIRONMENTS
    assert statistics_service.TrialOutcome is statistics.TrialOutcome
    for model in (env_registry.EvaluationEnvironmentProfile, models.EvaluationDataset):
        assert Base.metadata.tables[model.__tablename__] is model.__table__


def test_production_has_no_offline_study_dependency():
    studies = {"budget_curve", "eval_agent", "kv_cache_eval", "pairwise", "prompt_sensitivity"}
    root = ROOT / "packages" / "evaluation"
    studies_dir = ROOT / "benchmarks" / "evaluation" / "studies"
    has_studies_branch = studies_dir.is_dir() and any(studies_dir.glob("*.py"))
    for name in studies:
        assert not (root / f"{name}.py").exists()
        if has_studies_branch:
            assert (studies_dir / f"{name}.py").is_file()
    paths = [
        *root.rglob("*.py"),
        ROOT / "apps/api/routes/evaluation.py",
        ROOT / "apps/worker/tasks/evaluation.py",
        ROOT / "migrations/env.py",
    ]
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    continue
                modules = [f"{node.module}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            else:
                continue
            for module in modules:
                assert module.split(".")[0] != "benchmarks", (path, module)
                assert not any(
                    module == f"packages.evaluation.{name}"
                    or module.startswith(f"packages.evaluation.{name}.")
                    for name in studies
                ), (path, module)
