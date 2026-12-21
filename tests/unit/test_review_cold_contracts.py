"""Exercise leaf contracts before application composition in fresh interpreters."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

_CONTRACT_FORBIDDEN = (
    "packages.tools.actions",
    "packages.tools.runtime",
    "packages.approvals.service",
    "packages.approvals.reconciliation",
    "packages.agent_runtime.runtime_service",
    "packages.agent_runtime.runtime_graph",
    "packages.evaluation.datasets",
    "packages.evaluation.experiments",
    "packages.evaluation.judge",
    "packages.evaluation.environments",
    "packages.evaluation.policy",
    "packages.evaluation.execution",
    "packages.observability.runs",
    "packages.observability.metrics",
    "packages.observability.safe",
    "packages.knowledge.retrieval",
    "packages.model_gateway.gateway",
    "packages.agent_runtime.context_budget",
)


@pytest.mark.parametrize(
    "leaf",
    [
        "tools.contracts",
        "approvals.contracts",
        "evaluation.build_identity",
        "evaluation.models",
        "observability.contracts",
        "knowledge.contracts",
        "model_gateway.contracts",
    ],
)
def test_contract_import_avoids_composition(leaf):
    _check_cold_import(leaf, _CONTRACT_FORBIDDEN)


def test_runtime_service_cold_import():
    # Phase A records evaluation imports without enforcing their removal.
    _check_cold_import("agent_runtime.runtime_service", ())


def _check_cold_import(leaf, forbidden):
    output = _run(
        f"""import importlib, json, sys
importlib.import_module("packages.{leaf}")
print(json.dumps(sorted(m for m in sys.modules if m.startswith(("packages.", "apps.")))))
"""
    )
    loaded = json.loads(output)
    print(f"{leaf} ({len(loaded)} modules)", *loaded, sep="\n")
    assert f"packages.{leaf}" in loaded
    roots = ("apps.api", "apps.worker", *forbidden)
    unexpected = [
        name
        for name in loaded
        if any(name == root or name.startswith(root + ".") for root in roots)
    ]
    assert not unexpected, (leaf, unexpected)


def test_library_classification_has_no_app_dependency():
    _run(
        """import sys
from packages.knowledge.literature_library import classify_paper_taxonomy
assert classify_paper_taxonomy({"title": "clinical study"}, research_profile="biomed")
assert "apps.literature_mcp.profiles" not in sys.modules
"""
    )


# Pin the original names independently of the current __all__ declarations.
_EXPORTS = {
    "tools": {
        "contracts": (
            "ToolApprovalPolicy ToolDefinition ToolEffect ToolExecutionContext "
            "ToolResult ToolResultStatus ToolRisk ToolSourceKind"
        ),
        "runtime": "ToolRuntime",
        "actions": "ActionExecutionResult ActionExecutionStatus ActionRegistry ActionRuntime",
    },
    "approvals": {
        "models": "Approval",
        "contracts": (
            "ApprovalDecisionStatus ApprovalExecutionStatus ApprovalTransitionError "
            "canonicalize_arguments compute_logical_action_id"
        ),
        "service": "ApprovalService",
        "reconciliation": "ApprovalReconciliationService",
    },
    "evaluation": {
        "build_identity": (
            "BuildIdentityProvider EnvironmentBuildIdentityProvider StaticBuildIdentityProvider"
        ),
        "models": (
            "EvaluationDataset EvaluationDatasetCategory EvaluationDatasetItem "
            "EvaluationDatasetSplit EvaluationDatasetVersion EvaluationDatasetVersionStatus "
            "EvaluationExperiment EvaluationCaseResultStatus EvaluationExperimentCaseResult "
            "EvaluationExperimentHoldoutExposure EvaluationExperimentPurpose "
            "EvaluationExperimentRun EvaluationExperimentRunStatus EvaluationExperimentStatus "
            "EvaluationExperimentVariant EvaluationExperimentComparison EvaluationMetricResult "
            "EvaluationMetricSnapshot PricingSnapshot"
        ),
        "datasets": "EvaluationDatasetService",
        "experiments": "ExperimentService",
        "judge": (
            "DEFAULT_ANSWER_QUALITY_RUBRIC AnswerQualityJudge AnswerQualityRubric "
            "FrozenJudgeProfile JudgeClient JudgeRequest ModelGatewayJudgeClient "
            "freeze_judge_profile"
        ),
    },
    "observability": {
        "noop": "NoopTraceSink NoopTraceSpan",
        "metrics": "MetricsQueryService normalize_window",
        "runs": "RunQueryService classify_failure",
        "safe": "ProductionTraceSink SafeTraceSpan",
    },
}


def test_package_exports_keep_original_owners():
    _run(
        f"""from importlib import import_module
for key, owners in {_EXPORTS!r}.items():
    package = import_module("packages." + key)
    for name in package.__all__:
        assert getattr(package, name) is not None, (key, name)
    for module, names in owners.items():
        owner = import_module(package.__name__ + "." + module)
        for name in names.split():
            assert name in package.__all__, (key, name)
            assert getattr(package, name) is getattr(owner, name), (key, module, name)
"""
    )


def _run(code):
    result = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout
