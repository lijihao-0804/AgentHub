"""Offline CE-06 report. Run periodically on a fresh, time-bounded export:

    python -m scripts.calibrate_context_allocation trace.jsonl

One private agent.context_budget trace payload per admission (no start/end
duplicates). Group only comparable windows. Thresholds are review triggers,
not quality guarantees. Nothing is persisted, promoted or reconfigured.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packages.agent_runtime.context_allocation import validate_profile
from packages.agent_runtime.context_budget import ContextCategory

# The production redactor removes SYSTEM_PROMPT even for numeric values.
# Mandatory fields cannot be truncated. Require every optional category.
_REQUIRED = {"CONVERSATION", "WORKING_STATE", "RAG_EVIDENCE", "TOOL_RESULT", "MEMORY"}


@dataclass
class _Sample:
    count: int = 0
    utilization: float = 0
    clipped: int = 0
    events: Counter[str] = field(default_factory=Counter)
    tokens: Counter[str] = field(default_factory=Counter)

    def add(self, utilization: float, losses: dict[str, int]) -> None:
        self.count += 1
        self.utilization += utilization
        self.clipped += int(any(losses.values()))
        self.events.update(key for key, n in losses.items() if n)
        self.tokens.update(losses)

    def report(self, minimum: int, target: float, pressure: float) -> dict[str, Any]:
        mean = self.utilization / self.count
        rates = {key: self.events[key] / self.count for key in sorted(self.tokens)}
        if self.count < minimum:
            review = "insufficient_sample"
        elif self.clipped / self.count <= target:
            review = "monitor"
        elif mean >= pressure:
            review = "review_window_pressure"
        else:
            review = "review_pool_balance_and_atomic_groups"
        return {
            "samples": self.count,
            "mean_window_utilization": mean,
            "truncation_rate": self.clipped / self.count,
            "truncated_tokens_by_category": dict(self.tokens),
            "truncation_rate_by_category": rates,
            "above_target": [key for key, rate in rates.items() if rate > target],
            "review": review,
        }


def calibration_report(
    lines: Iterable[str], *, minimum: int = 30, target: float = 0.10, pressure: float = 0.80
) -> dict[str, Any]:
    """Rates count admissions with positive estimated token loss, not token totals."""
    if minimum < 1 or not 0 <= target <= 1 or not 0 < pressure <= 1:
        raise ValueError("invalid review thresholds")
    samples: dict[tuple[str, str, int], _Sample] = {}
    rejected = 0
    for line in lines:
        try:
            row = json.loads(line)
            if isinstance(row, dict) and "trace_span" in row:
                row = row["trace_span"]
            if (
                not isinstance(row, dict)
                or row.get("span", "agent.context_budget") != "agent.context_budget"
            ):
                raise ValueError
            profile = validate_profile(row["allocation_profile"])
            basis = row["window_utilization_basis"]
            # Accept older exports and the numeric production metric. Never
            # infer a missing denominator or combine conflicting measurements.
            limit = row.get("window_capacity_tokens", row.get("available_input"))
            if "available_input" in row and (
                type(row["available_input"]) is not int or row["available_input"] != limit
            ):
                raise ValueError
            utilization = row["window_utilization"]
            losses = row["truncated_by_category"]
            if (
                basis not in ("CONTEXT_LIMIT", "WORKING_INPUT_LIMIT")
                or type(limit) is not int
                or limit <= 0
                or type(utilization) not in (float, int)
                or not 0 <= utilization <= 1
                or not isinstance(losses, dict)
                or not _REQUIRED.issubset(losses)
                or any(
                    k not in ContextCategory or type(v) is not int or v < 0
                    for k, v in losses.items()
                )
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            rejected += 1
            continue
        samples.setdefault((profile, basis, limit), _Sample()).add(utilization, losses)
    return {
        "rejected_rows": rejected,
        "minimum_samples": minimum,
        "target_truncation_rate": target,
        "pressure_threshold": pressure,
        "groups": [
            {
                "allocation_profile": profile,
                "window_utilization_basis": basis,
                "available_input": limit,
                **sample.report(minimum, target, pressure),
            }
            for (profile, basis, limit), sample in sorted(samples.items())
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--minimum", type=int, default=30)
    parser.add_argument("--target", type=float, default=0.10)
    parser.add_argument("--pressure", type=float, default=0.80)
    args = parser.parse_args()
    with args.trace.open(encoding="utf-8-sig") as stream:
        result = calibration_report(
            stream, minimum=args.minimum, target=args.target, pressure=args.pressure
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["groups"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
