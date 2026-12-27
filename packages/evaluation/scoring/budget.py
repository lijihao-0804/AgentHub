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
    currency: str | None = None


@dataclass
class BudgetSummary:
    totals: dict[str, Decimal | None] = field(default_factory=dict)
    total: Decimal | None = None
    currency: str | None = None
    # Known components remain inspectable even when the total is not comparable.
    by_currency: dict[str, dict[str, Decimal]] = field(default_factory=dict)
    unknown_categories: list[str] = field(default_factory=list)
    latency_ms: dict[str, float] = field(default_factory=dict)
    evaluation_wall_ms: float | None = None


def aggregate_budget(
    entries: list[CostEntry], *, evaluation_wall_ms: float | None = None
) -> BudgetSummary:
    summary = BudgetSummary(evaluation_wall_ms=evaluation_wall_ms)
    unknown: set[str] = set()
    for entry in entries:
        if entry.latency_ms is not None:
            summary.latency_ms[entry.category] = summary.latency_ms.get(
                entry.category, 0.0
            ) + float(entry.latency_ms)
        currency = entry.currency
        if (
            not isinstance(currency, str)
            or len(currency) != 3
            or not currency.isascii()
            or not currency.isalpha()
            or entry.amount is None
            or isinstance(entry.amount, bool)
        ):
            unknown.add(entry.category)
            continue
        amount = Decimal(str(entry.amount))
        if not amount.is_finite() or amount < 0:
            unknown.add(entry.category)
            continue
        group = summary.by_currency.setdefault(currency.upper(), {})
        group[entry.category] = group.get(entry.category, Decimal(0)) + amount

    summary.unknown_categories = sorted(unknown)
    for category in dict.fromkeys((*CATEGORIES, *(e.category for e in entries))):
        known = [g[category] for g in summary.by_currency.values() if category in g]
        summary.totals[category] = known[0] if len(known) == 1 and category not in unknown else None
    if not unknown and len(summary.by_currency) == 1:
        summary.currency, group = next(iter(summary.by_currency.items()))
        summary.total = sum(group.values(), Decimal(0))
    return summary
