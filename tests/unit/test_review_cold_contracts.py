"""Exercise leaf contracts before application composition in fresh interpreters.

From the repository root in PowerShell, print the sorted inventories with
$file = "tests/unit/test_review_cold_contracts.py"
.venv/Scripts/python.exe -B -m pytest --noconftest -q -s $file -k cold_import |
    Where-Object { $_.StartsWith('{"entry":') }
Each inventory is one JSON object after the D05 probe resolves the named exports
in a separate isolated interpreter. Counts are diagnostic only.
"""

import json
import subprocess
import sys
from importlib import import_module
from types import SimpleNamespace

import pytest

from tests.unit.test_arch_contract_exports import _COLD, ROOT

_CONTRACT_FORBIDDEN = (
    "packages.tools.actions",
    "packages.tools.runtime",
    "packages.approvals.service",
    "packages.approvals.reconciliation",
    "packages.agent_runtime.runtime_service",
    "packages.agent_runtime.runtime_graph",
    "packages.memory.store",
    "packages.memory.service",
    "packages.knowledge.service",
    "packages.observability.runs",
    "packages.observability.metrics",
    "packages.observability.safe",
    "packages.knowledge.retrieval",
    "packages.model_gateway.gateway",
    "packages.agent_runtime.context_budget",
)


_RUN_ENTRIES = ("agent_runtime.runtime_service", "agent_runtime.runtime")
_EVALUATION_LEAVES = {
    "packages.evaluation",
    "packages.evaluation.build_identity",
    "packages.evaluation.models",
    "packages.evaluation.case_budget_models",
}


@pytest.mark.parametrize(
    ("leaf", "exports"),
    [
        ("tools.contracts", ("ToolDefinition",)),
        ("approvals.contracts", ("ApprovalDecisionStatus", "compute_logical_action_id")),
        ("evaluation.build_identity", ("BuildIdentityProvider",)),
        ("evaluation.models", ("EvaluationDataset", "PricingSnapshot")),
        ("observability.contracts", ("TraceSink", "TraceSpan")),
        ("knowledge.contracts", ("RetrievedEvidence",)),
        ("model_gateway.contracts", ("ModelMessage",)),
        ("memory.contracts", ("MemorySelector", "MemoryWriteQueue")),
    ],
)
def test_contract_cold_import_avoids_composition(leaf, exports):
    _check_cold_import(leaf, exports)


def test_runtime_service_cold_import():
    _check_cold_import("agent_runtime.runtime_service", ("AgentRunService",))


def test_runtime_facade_cold_import():
    _check_cold_import("agent_runtime.runtime", ("AgentRunService",))


def _check_cold_import(leaf, exports):
    loaded = sorted(json.loads(_run(_COLD, str(ROOT), leaf, *exports)))
    print("\n" + json.dumps(dict(entry=leaf, exports=exports, count=len(loaded), modules=loaded)))
    _assert_inventory(leaf, loaded)


def _assert_inventory(leaf, loaded):
    assert f"packages.{leaf}" in loaded, leaf
    roots = ("apps", "packages.evaluation")
    if leaf not in _RUN_ENTRIES:
        roots += _CONTRACT_FORBIDDEN
    allowed = _EVALUATION_LEAVES if leaf.startswith("evaluation.") else set()
    unexpected = [
        name
        for name in loaded
        if name not in allowed
        and (
            any(name == root or name.startswith(root + ".") for root in roots)
            or (leaf not in _RUN_ENTRIES and "service" in name.split(".")[2:])
        )
    ]
    assert not unexpected, (leaf, unexpected)


@pytest.mark.parametrize(
    ("leaf", "forbidden"),
    [
        ("tools.contracts", "packages.tools.runtime"),
        ("tools.contracts", "packages.threads.service"),
        ("agent_runtime.runtime", "packages.evaluation.tool_adapter"),
        ("approvals.contracts", "packages.approvals.service.impl"),
        ("evaluation.models", "packages.evaluation.pricing_adapter"),
        ("knowledge.contracts", "apps.literature_mcp.profiles"),
        ("agent_runtime.runtime_service", "packages.evaluation"),
        ("agent_runtime.runtime_service", "packages.evaluation.models"),
    ],
)
def test_same_size_inventory_detects_forbidden_import(leaf, forbidden):
    loaded = [f"packages.{leaf}", "packages.core"]
    _assert_inventory(leaf, loaded)
    loaded[-1] = forbidden
    with pytest.raises(AssertionError) as failure:
        _assert_inventory(leaf, loaded)
    assert forbidden in str(failure.value)


def test_library_classification_has_no_app_dependency():
    _run(
        """import sys
sys.path.insert(0, sys.argv[1])
from packages.knowledge.literature_library import classify_paper_taxonomy
assert classify_paper_taxonomy({"title": "clinical study"}, research_profile="biomed")
assert not any(m == "apps" or m.startswith("apps.") for m in sys.modules)
""",
        str(ROOT),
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


def _assert_exports(package, expected):
    assert sorted(package.__all__) == sorted(expected), package.__name__
    for name, original in expected.items():
        assert original is not None and getattr(package, name) is original, (package.__name__, name)


def _check_original_owners(key):
    if key == "agent_runtime":
        facade = import_module("packages.agent_runtime.runtime")
        owner = import_module("packages.agent_runtime.runtime_service")
        assert facade.AgentRunService is owner.AgentRunService
        return
    owners = _EXPORTS[key]
    package = import_module("packages." + key)
    # Resolve public names before importing their owners can warm the facade.
    public = {name: getattr(package, name) for name in package.__all__}
    expected = {}
    for module, names in owners.items():
        owner = import_module(package.__name__ + "." + module)
        for name in names.split():
            expected[name] = getattr(owner, name)
    _assert_exports(package, expected)
    assert all(public[name] is obj for name, obj in expected.items())


@pytest.mark.parametrize("key", ["agent_runtime", *_EXPORTS])
def test_package_exports_keep_original_owners(key):
    _run(
        """import sys
sys.path.insert(0, sys.argv[1])
from tests.unit.test_review_cold_contracts import _check_original_owners
_check_original_owners(sys.argv[2])
""",
        str(ROOT),
        key,
    )


@pytest.mark.parametrize("change", ["missing", "replacement"])
def test_export_guard_rejects_changed_public_api(change):
    original = object()
    package = SimpleNamespace(__name__="tools", __all__=["ToolRuntime"], ToolRuntime=original)
    expected = {"ToolRuntime": original}
    _assert_exports(package, expected)
    if change == "missing":
        package.__all__.clear()
    else:
        package.ToolRuntime = object()
    with pytest.raises(AssertionError):
        _assert_exports(package, expected)


def _run(code, *args):
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout
