from __future__ import annotations

import ast
from pathlib import Path

import pytest

from packages.evaluation.metrics import EvaluatorRegistry
from packages.model_gateway.contracts import ModelResponse
from packages.support.reply_scope_guard import REFUSAL, customer_reply_guard_v2

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_SLICES = (
    "packages/evaluation/interactive_driver.py",
    "packages/evaluation/scenario_driver.py",
    "packages/evaluation/policy/binding.py",
    "packages/agent_runtime/adapters/langgraph/checkpoint.py",
    "packages/support/reply_scope_guard.py",
    "packages/evaluation/interactive_semantics.py",
    "packages/evaluation/metrics.py",
    "packages/evaluation/scoring/legacy.py",
    "packages/evaluation/scoring/registry.py",
)


@pytest.mark.parametrize("source_path", PRODUCTION_SLICES)
def test_merge_slice_has_no_benchmark_import(source_path):
    tree = ast.parse((ROOT / source_path).read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imports.add(node.module)
    assert {module.split(".")[0] for module in imports}.isdisjoint({"benchmarks"})


def test_guard_v2_is_invoked_explicitly_and_keeps_same_name_owner_reply():
    customers = [
        {"customer_id": "current", "name": "王敏", "customer_ref": "CR-CURRENT"},
        {"customer_id": "other", "name": "王敏", "customer_ref": "CR-THIRD1"},
    ]
    snapshot = {"customers": customers, "orders": [], "tickets": []}
    guard = customer_reply_guard_v2(snapshot, "current")
    same_name = ModelResponse(content="您好，王敏。", provider="test", model="test")
    foreign = ModelResponse(content="客户编号是 CR-THIRD1。", provider="test", model="test")
    assert guard(same_name) == same_name
    assert guard(foreign).content == REFUSAL
    assert foreign.content == "客户编号是 CR-THIRD1。"


def test_hybrid_requires_explicit_evaluator_version():
    assert EvaluatorRegistry().version_for("INTERACTIVE") == "v1"
    assert EvaluatorRegistry(interactive_version="interactive-v3").version_for(
        "INTERACTIVE"
    ) == "interactive-v3"


def test_production_guard_matches_frozen_research_implementation():
    # Keep the original research source byte-pinned for historical replay.
    # The production module must implement the same guard without importing it.
    research = ROOT / "benchmarks/experiments/e3_support_optimization/guard_v2.py"
    product = ROOT / "packages/support/reply_scope_guard.py"
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    research_api, product_api = (
        [ast.dump(node) for node in ast.parse(path.read_text(encoding="utf-8")).body
         if isinstance(node, definitions)]
        for path in (research, product)
    )
    assert research_api == product_api
