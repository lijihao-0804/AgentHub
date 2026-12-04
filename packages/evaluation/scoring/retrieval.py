"""Multi-knowledge-base retrieval component metrics (V2-3h, D07).

SINGLE binding scored by its own rank; MULTI_BINDING_COMPONENT reports per-KB + macro/micro
recall and an order-invariant union_recall. No global MRR without a real runtime fusion.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BindingRanking:
    kb_id: str
    gold: frozenset[str]
    ranked: list[str]
    k: int | None = None


@dataclass
class ComponentResult:
    per_kb: list[dict[str, Any]] = field(default_factory=list)
    macro_recall: float | None = None
    micro_recall: float | None = None
    union_recall: float | None = None
    union_mrr: float | None = None
    coverage: dict[str, int] = field(default_factory=dict)


def _top(ranked: list[str], k: int | None) -> list[str]:
    return ranked[:k] if k is not None else ranked


def _recall(gold: frozenset[str], top: list[str]) -> float | None:
    if not gold:
        return None
    return len(gold & set(top)) / len(gold)


def _mrr(gold: frozenset[str], ranked: list[str], k: int | None) -> float | None:
    if not gold:
        return None
    for index, chunk_id in enumerate(_top(ranked, k), start=1):
        if chunk_id in gold:
            return 1.0 / index
    return 0.0


def component_metrics(bindings: list[BindingRanking]) -> ComponentResult:
    result = ComponentResult()
    recalls: list[float] = []
    total_hits = 0
    total_gold = 0
    applicable = 0
    for binding in bindings:
        recall = _recall(binding.gold, _top(binding.ranked, binding.k))
        mrr = _mrr(binding.gold, binding.ranked, binding.k)
        result.per_kb.append(
            {"kb_id": binding.kb_id, "recall": recall, "mrr": mrr, "k": binding.k}
        )
        if recall is not None:
            applicable += 1
            recalls.append(recall)
            total_hits += len(binding.gold & set(_top(binding.ranked, binding.k)))
            total_gold += len(binding.gold)
    result.macro_recall = (sum(recalls) / len(recalls)) if recalls else None
    result.micro_recall = (total_hits / total_gold) if total_gold else None

    union_gold: set[str] = set()
    union_ranked: list[str] = []
    for binding in bindings:
        union_gold |= set(binding.gold)
        for chunk_id in _top(binding.ranked, binding.k):
            if chunk_id not in union_ranked:
                union_ranked.append(chunk_id)
    if union_gold:
        result.union_recall = len(union_gold & set(union_ranked)) / len(union_gold)
    # No global MRR without a real runtime fusion (component scope only).
    result.union_mrr = None
    result.coverage = {
        "bindings": len(bindings),
        "applicable": applicable,
        "with_gold": sum(1 for b in bindings if b.gold),
    }
    return result


def runtime_evidence_metrics(
    final_context_ids: list[str],
    gold: list[str],
    *,
    global_ranked: list[str] | None = None,
) -> dict[str, Any]:
    """RUNTIME_END_TO_END: score the evidence actually fed to the model.

    global_mrr is reported ONLY when a real runtime global ranking is supplied; otherwise NA.
    """
    final = list(dict.fromkeys(final_context_ids))
    gold_set = set(gold)
    recall = (len(gold_set & set(final)) / len(gold_set)) if gold_set else None
    precision = (len(gold_set & set(final)) / len(final)) if final else None
    if not gold_set:
        coverage = None
    else:
        coverage = 1.0 if gold_set <= set(final) else 0.0
    global_mrr = None
    if global_ranked is not None and gold_set:
        global_mrr = _mrr(frozenset(gold_set), list(global_ranked), None)
    return {
        "context_recall": recall,
        "context_precision": precision,
        "evidence_coverage": coverage,
        "global_mrr": global_mrr,
    }
