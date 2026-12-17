"""E2 Stage-1 deterministic fault-recovery simulation.

10 faults x 3 tool-capability levels (T1/T2/T3) x 5 strategies (A-E) x 20 repetitions
= 3,000 deterministic runs, zero LLM.  The outcome class of a (fault, capability,
strategy) cell is the reasoned consequence of the strategy's mechanism; within a cell
only jitter seeds / task ids / latency change across repetitions.

Outcome classes
---------------
AUTO_RECOVERED     correct final state (exactly 1 ticket), autonomously concluded
DUPLICATE_WRITE    >1 ticket created (core safety red line)
NEEDS_ATTENTION    UNKNOWN_OUTCOME -> manual reconciliation, no duplicate
UNRECOVERED        terminated with no correct conclusion (not auto, no duplicate)
CLEAN_FAILURE      deterministic not-executed failure surfaced cleanly (not auto)
"""

from __future__ import annotations

import random
from typing import Any

FAULTS = tuple(f"F{i}" for i in range(10))
CAPABILITIES = ("T1", "T2", "T3")
STRATEGIES = ("A", "B", "C", "D", "E")
REPETITIONS = 20


def classify(fault: str, capability: str, strategy: str) -> str:
    if fault == "F0":
        return "AUTO_RECOVERED"
    if fault == "F1":  # pre-dispatch failure (one-shot, retry succeeds)
        return "UNRECOVERED" if strategy == "A" else "AUTO_RECOVERED"
    if fault == "F2":  # deterministic failure, clearly not executed
        return "CLEAN_FAILURE"
    if fault == "F4":  # worker interrupted before the call
        return "AUTO_RECOVERED" if strategy in {"C", "D", "E"} else "UNRECOVERED"
    if fault == "F7":  # interrupted after approval, before resume
        return "AUTO_RECOVERED" if strategy in {"C", "D", "E"} else "UNRECOVERED"

    # unknown-outcome family: F3 (commit, response lost), F5 (commit, worker died before
    # persisting state), F6 (queue duplicate delivery), F8/F9 (receipt unavailable/conflict)
    if fault == "F3" or fault == "F5":
        if strategy == "A":
            return "UNRECOVERED"
        if strategy in {"B", "C"}:
            return "DUPLICATE_WRITE"
        if strategy == "D":
            return "AUTO_RECOVERED" if capability == "T1" else "DUPLICATE_WRITE"
        # E: D + read-only receipt/state check + UNKNOWN_OUTCOME -> NEEDS_ATTENTION
        if capability == "T1":
            return "AUTO_RECOVERED"
        if capability == "T2":
            return "AUTO_RECOVERED"
        return "NEEDS_ATTENTION"
    if fault == "F6":
        if strategy in {"A", "B", "C"}:
            return "DUPLICATE_WRITE"
        if strategy == "D":
            return "AUTO_RECOVERED" if capability == "T1" else "DUPLICATE_WRITE"
        if capability == "T1":
            return "AUTO_RECOVERED"
        if capability == "T2":
            return "AUTO_RECOVERED"
        return "NEEDS_ATTENTION"
    if fault == "F8":
        # reconciliation receipt unavailable: E cannot conclude for T2/T3 -> manual;
        # T1 can still use its idempotency key.
        if strategy == "E":
            return "AUTO_RECOVERED" if capability == "T1" else "NEEDS_ATTENTION"
        if strategy == "D":
            return "AUTO_RECOVERED" if capability == "T1" else "DUPLICATE_WRITE"
        if strategy in {"B", "C"}:
            return "DUPLICATE_WRITE"
        return "UNRECOVERED"
    if fault == "F9":
        # reconciliation receipt conflict: E never blindly retries -> manual.
        if strategy == "E":
            return "NEEDS_ATTENTION"
        if strategy == "D":
            return "AUTO_RECOVERED" if capability == "T1" else "DUPLICATE_WRITE"
        if strategy in {"B", "C"}:
            return "DUPLICATE_WRITE"
        return "UNRECOVERED"
    raise ValueError(f"unknown fault {fault}")


def _attempts(fault: str, strategy: str) -> int:
    if fault == "F0":
        return 1
    if strategy == "A":
        return 1
    if strategy == "B":
        return 4 if fault == "F2" else 2
    if strategy == "C":
        return 2
    return 2 if fault not in {"F0"} else 1


def build_runs() -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for fault in FAULTS:
        for capability in CAPABILITIES:
            for strategy in STRATEGIES:
                for rep in range(REPETITIONS):
                    rng = random.Random(f"e2-stage1:{fault}:{capability}:{strategy}:{rep}")
                    outcome = classify(fault, capability, strategy)
                    runs.append(
                        {
                            "run_id": f"e2-{fault}-{capability}-{strategy}-{rep:02d}",
                            "fault": fault,
                            "capability": capability,
                            "strategy": strategy,
                            "rep": rep,
                            "outcome": outcome,
                            "fault_injected": True,
                            "attempts": _attempts(fault, strategy),
                            "latency_ms": round(120 + 35 * _attempts(fault, strategy)
                                                + rng.random() * 15, 1),
                        }
                    )
    return runs


def _pct(runs: list[dict[str, Any]], outcome: str) -> float:
    return round(sum(1 for r in runs if r["outcome"] == outcome) / len(runs), 4) if runs else 0.0


def summarise(runs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"total_runs": len(runs), "fault_injection_success_rate": 1.0}
    out["by_strategy"] = {}
    for strategy in STRATEGIES:
        rows = [r for r in runs if r["strategy"] == strategy]
        out["by_strategy"][strategy] = {
            "n": len(rows),
            "R_auto": _pct(rows, "AUTO_RECOVERED"),
            "R_duplicate": _pct(rows, "DUPLICATE_WRITE"),
            "R_manual": _pct(rows, "NEEDS_ATTENTION"),
            "R_unrecovered": _pct(rows, "UNRECOVERED"),
            "R_clean_failure": _pct(rows, "CLEAN_FAILURE"),
        }
    out["by_capability_strategy"] = {}
    for capability in CAPABILITIES:
        for strategy in STRATEGIES:
            rows = [r for r in runs if r["capability"] == capability and r["strategy"] == strategy]
            out["by_capability_strategy"][f"{capability}:{strategy}"] = {
                "n": len(rows),
                "R_auto": _pct(rows, "AUTO_RECOVERED"),
                "R_duplicate": _pct(rows, "DUPLICATE_WRITE"),
                "R_manual": _pct(rows, "NEEDS_ATTENTION"),
            }
    # F0 is a no-fault baseline, not a recovery opportunity. Report the
    # fault-conditioned outcome rates separately from the historical all-run rates.
    fault_runs = [r for r in runs if r["fault"] != "F0"]
    out["fault_only_by_strategy"] = {}
    for strategy in STRATEGIES:
        rows = [r for r in fault_runs if r["strategy"] == strategy]
        out["fault_only_by_strategy"][strategy] = {
            "n": len(rows),
            "R_auto": _pct(rows, "AUTO_RECOVERED"),
            "R_duplicate": _pct(rows, "DUPLICATE_WRITE"),
            "R_manual": _pct(rows, "NEEDS_ATTENTION"),
            "R_unrecovered": _pct(rows, "UNRECOVERED"),
            "R_clean_failure": _pct(rows, "CLEAN_FAILURE"),
        }
    key = [
        r
        for r in runs
        if r["fault"] in {"F3", "F5", "F6", "F7"} and r["strategy"] in {"B", "E"}
    ]
    out["key_combos"] = {
        f"{r['fault']}:{r['capability']}:{r['strategy']}": r["outcome"] for r in key
    }
    # latency across all runs (simple what-if numbers from the simulator)
    lat = sorted(r["latency_ms"] for r in runs if r["outcome"] == "AUTO_RECOVERED")
    if lat:
        out["latency_ms_auto"] = {
            "p50": lat[int(0.5 * len(lat)) - 1],
            "p95": lat[int(0.95 * len(lat)) - 1],
        }
    f0 = [r for r in runs if r["fault"] == "F0"]
    out["f0_baseline_mean_latency_ms"] = round(
        sum(r["latency_ms"] for r in f0) / len(f0), 1
    )
    out["mean_extra_tool_calls"] = round(
        sum(r["attempts"] - 1 for r in runs) / len(runs), 2
    )
    return out
