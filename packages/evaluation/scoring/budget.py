"""Unified evaluation budget view across drivers/scorers (V2-4h, D11 slice).

Reports Agent / Judge / Simulator / Embedding / Reranker / External / Environment costs and the
total separately. Unknown cost is counted as unknown, never silently zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

CATEGORIES = (
    "agent",
    "judge",
    "simulator",
    "embedding",
    "reranker",
    "external_tool",
    "environment",
)


@dataclass(frozen=True)
class CostEntry:
    category: str
    amount: Decimal | float | None
    latency_ms: float | None = None


@dataclass
class BudgetSummary:
    totals: dict[str, float] = field(default_factory=dict)
    total: float | None = None
    unknown_categories: list[str] = field(default_factory=list)
    latency_ms: dict[str, float] = field(default_factory=dict)
    evaluation_wall_ms: float | None = None


def aggregate_budget(
    entries: list[CostEntry], *, evaluation_wall_ms: float | None = None
) -> BudgetSummary:
    summary = BudgetSummary()
    for category in CATEGORIES:
        summary.totals[category] = 0.0
    known_total = 0.0
    unknown = set()
    for entry in entries:
        if entry.category not in summary.totals:
            summary.totals[entry.category] = 0.0
        if entry.amount is None:
            unknown.add(entry.category)
            summary.unknown_categories = sorted(unknown)
            continue
        summary.totals[entry.category] += float(entry.amount)
        known_total += float(entry.amount)
        if entry.latency_ms is not None:
            summary.latency_ms[entry.category] = (
                summary.latency_ms.get(entry.category, 0.0) + float(entry.latency_ms)
            )
    summary.total = None if unknown else known_total
    summary.evaluation_wall_ms = evaluation_wall_ms
    return summary
