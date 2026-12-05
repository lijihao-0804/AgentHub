"""V2-3d/3h: legacy adapter unchanged + numeric tolerance + multi-KB component metrics."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from packages.evaluation.answer_normalization import NORMALIZER_REGISTRY, normalize_answer_text
from packages.evaluation.scoring import (
    BindingRanking,
    component_metrics,
    evaluate_legacy_category,
    numeric_match,
)

GOLD = Path(__file__).resolve().parents[1] / "evaluation" / "golden" / "scorer"


def _num(value):
    return float(value) if isinstance(value, Decimal) else value


def test_legacy_adapter_matches_golden() -> None:
    for path in sorted(GOLD.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        category_by_metric = {
            "evaluate_knowledge_qa": "KNOWLEDGE_QA",
            "evaluate_retrieval": "RETRIEVAL",
            "evaluate_approval": "APPROVAL",
            "evaluate_tool": "TOOL",
            "evaluate_multi_step": "MULTI_STEP",
        }
        category = category_by_metric[data["evaluator"]]
        for case in data["cases"]:
            result = evaluate_legacy_category(category, case["expected"], case["observation"])
            actual = {
                name: {"status": str(v.status), "value": _num(v.value)}
                for name, v in result.items()
            }
            stored = {
                name: {"status": item["status"], "value": item["value"]}
                for name, item in case["metrics"].items()
            }
            assert actual == stored, f"{path.stem}:{case['id']}"


def test_numeric_tolerance_units_and_forms() -> None:
    assert numeric_match("1.0", "1")
    assert numeric_match(".5", "0.5")
    assert numeric_match("1000 m", "1 km", rel_tol=1e-9)
    assert numeric_match("0.30000001", "0.3", rel_tol=1e-6)
    assert not numeric_match("1 5", "15")
    assert not numeric_match("2", "3")
    assert not numeric_match("abc", "1")


def test_normalize_v2_does_not_collapse_numbers() -> None:
    assert "answer-normalize-v2" in NORMALIZER_REGISTRY
    assert normalize_answer_text("1 5", "answer-normalize-v2") != normalize_answer_text(
        "15", "answer-normalize-v2"
    )
    # v1 remains unchanged (frozen).
    assert normalize_answer_text("A.", "answer-normalize-v1") == "a"


def test_normalize_v3_preserves_leading_decimal_and_outer_punctuation() -> None:
    assert "answer-normalize-v3" in NORMALIZER_REGISTRY
    assert normalize_answer_text(".5", "answer-normalize-v3") != normalize_answer_text(
        "5", "answer-normalize-v3"
    )
    assert normalize_answer_text("0.5", "answer-normalize-v3") == "0.5"
    assert normalize_answer_text("1 5", "answer-normalize-v3") != normalize_answer_text(
        "15", "answer-normalize-v3"
    )
    assert normalize_answer_text("100 ms", "answer-normalize-v3") != normalize_answer_text(
        "100 s", "answer-normalize-v3"
    )
    assert normalize_answer_text("北京。", "answer-normalize-v3") == "北京"
    assert normalize_answer_text("  北京。  ", "answer-normalize-v3") == "北京"
    # Historical v2 behavior is frozen, not overwritten.
    assert normalize_answer_text(".5", "answer-normalize-v2") == "5"


def test_multi_kb_component_second_binding_gold_and_order_invariance() -> None:
    a = BindingRanking(kb_id="A", gold=frozenset(), ranked=["x", "y"], k=5)
    b = BindingRanking(kb_id="B", gold=frozenset({"g1"}), ranked=["n", "g1"], k=5)
    first = component_metrics([a, b])
    second = component_metrics([b, a])
    assert first.union_recall == second.union_recall == 1.0
    assert first.macro_recall == second.macro_recall == 1.0
    assert first.per_kb[0]["recall"] is None  # binding A has no gold -> NA, not 0
    assert first.union_mrr is None  # no real runtime global ranking -> global MRR NA


def test_micro_vs_macro_recall() -> None:
    a = BindingRanking(kb_id="A", gold=frozenset({"a1", "a2"}), ranked=["a1"], k=5)
    b = BindingRanking(kb_id="B", gold=frozenset({"b1"}), ranked=["b1"], k=5)
    result = component_metrics([a, b])
    assert result.per_kb[0]["recall"] == 0.5
    assert result.per_kb[1]["recall"] == 1.0
    assert result.macro_recall == 0.75
    assert result.micro_recall == 2 / 3
