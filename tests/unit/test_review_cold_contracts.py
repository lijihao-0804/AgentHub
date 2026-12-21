"""Exercise leaf contracts before application composition in fresh interpreters."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("leaf", "disallowed"),
    [
        ("tools.contracts", ("tools.actions", "tools.runtime", "agent_runtime.runtime_service")),
        (
            "approvals.contracts",
            ("approvals.service", "tools.runtime", "agent_runtime.runtime_graph"),
        ),
        (
            "evaluation.build_identity",
            ("evaluation.datasets", "evaluation.experiments", "evaluation.judge"),
        ),
        (
            "observability.contracts",
            ("observability.runs", "observability.metrics", "observability.safe"),
        ),
        ("knowledge.contracts", ("knowledge.retrieval", "agent_runtime.runtime_service")),
        ("model_gateway.contracts", ("model_gateway.gateway", "agent_runtime.context_budget")),
    ],
)
def test_contract_import_avoids_composition(leaf, disallowed):
    _run(
        f"""import importlib, sys
importlib.import_module("packages.{leaf}")
loaded = [m for m in {disallowed!r} if "packages." + m in sys.modules]
assert not loaded, loaded
"""
    )


def test_library_classification_has_no_app_dependency():
    _run(
        """import sys
from packages.knowledge.literature_library import classify_paper_taxonomy
assert classify_paper_taxonomy({"title": "clinical study"}, research_profile="biomed")
assert "apps.literature_mcp.profiles" not in sys.modules
"""
    )


def test_package_exports_keep_original_owners():
    _run(
        """from packages import tools, approvals, evaluation, observability
from packages.tools import ToolRuntime, ActionRuntime
from packages.approvals import ApprovalService
from packages.evaluation import ExperimentService
from packages.observability import RunQueryService
for package in tools, approvals, evaluation, observability:
    for name in package.__all__:
        assert getattr(package, name) is not None, name
assert ToolRuntime is tools.runtime.ToolRuntime
assert ActionRuntime is tools.actions.ActionRuntime
assert ApprovalService is approvals.service.ApprovalService
assert ExperimentService is evaluation.experiments.ExperimentService
assert RunQueryService is observability.runs.RunQueryService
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
