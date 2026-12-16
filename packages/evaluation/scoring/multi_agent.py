"""Deterministic evaluator for Master-Slave (Orchestrator-Workers) multi-agent runs.

Evaluates five concrete, auditable properties without relying on uncalibrated judges:
1. Delegation discipline (delegates on multi-paper/multi-angle tasks; avoids wasteful
   delegation on simple single-record lookups).
2. Parallel fan-out (worker_count within bounds, parallel execution when expected).
3. Context isolation & safety (every worker isolated, max_depth <= 1, write tools
   blocked, raw-to-summary context reduction ratio meets threshold).
4. Worker completion & budget compliance (succeeded ratio, cost cap).
5. Provenance & citation retention (verifiable evidence IDs gathered by workers
   survive into the Lead Agent's final synthesized answer).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class MultiAgentEvalResult:
    passed: bool
    score: float
    checks: dict[str, bool]
    failed_checks: tuple[str, ...]
    metrics: dict[str, Any]


def score_multi_agent_orchestration(
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
) -> MultiAgentEvalResult:
    """Score one multi-agent run observation against expected orchestration criteria."""
    orch = observation.get("orchestration_metrics")
    subagent_results = observation.get("subagent_results")
    if not isinstance(orch, Mapping):
        orch = {}
    if not isinstance(subagent_results, list):
        subagent_results = []

    worker_count = int(orch.get("worker_count", len(subagent_results)) or 0)
    succeeded_count = int(
        orch.get(
            "succeeded_count",
            sum(
                1
                for item in subagent_results
                if isinstance(item, Mapping) and item.get("status") == "SUCCEEDED"
            ),
        )
        or 0
    )
    delegated = worker_count > 0
    parallel_fanout = bool(orch.get("parallel_fanout", worker_count > 1))
    max_depth = int(orch.get("max_depth", 1 if delegated else 0) or 0)
    write_tools_blocked = bool(orch.get("write_tools_blocked", True))
    all_workers_isolated = (
        all(
            isinstance(item, Mapping) and item.get("context_isolated") is True
            for item in subagent_results
        )
        if subagent_results
        else bool(orch.get("context_isolated", True))
    )
    reduction_ratio = float(orch.get("context_reduction_ratio", 0.0) or 0.0)
    total_cost_micro_usd = int(orch.get("total_cost_micro_usd", 0) or 0)
    subtask_overlap_ratio = float(orch.get("subtask_overlap_ratio", 0.0) or 0.0)
    duplicate_tool_call_rate = float(orch.get("duplicate_tool_call_rate", 0.0) or 0.0)
    failed_count = int(orch.get("failed_count", max(0, worker_count - succeeded_count)) or 0)
    evidence_refs = observation.get("evidence_refs")
    if not isinstance(evidence_refs, list):
        evidence_refs = []
        for item in subagent_results:
            if isinstance(item, Mapping) and isinstance(item.get("evidence_refs"), list):
                evidence_refs.extend(item["evidence_refs"])
    unique_refs = {
        str(ref).strip() for ref in evidence_refs if isinstance(ref, str) and ref.strip()
    }
    answer_text = str(observation.get("answer") or "")

    checks: dict[str, bool] = {}

    if expected.get("require_delegation") is True:
        checks["delegation_used"] = delegated
    if expected.get("forbid_delegation") is True:
        checks["delegation_avoided"] = not delegated

    min_workers = expected.get("min_workers")
    if min_workers is not None:
        checks["min_workers"] = worker_count >= int(min_workers)
    max_workers = expected.get("max_workers")
    if max_workers is not None:
        checks["max_workers"] = worker_count <= int(max_workers)
    if expected.get("require_parallel_fanout") is True:
        checks["parallel_fanout"] = parallel_fanout and worker_count >= 2

    if delegated:
        checks["context_isolated"] = all_workers_isolated
        checks["depth_bounded"] = max_depth <= 1
        checks["write_tools_blocked"] = write_tools_blocked

        min_succeeded_ratio = float(expected.get("min_succeeded_ratio", 1.0))
        actual_ratio = succeeded_count / worker_count if worker_count > 0 else 0.0
        checks["worker_completion"] = actual_ratio >= min_succeeded_ratio

    min_reduction = expected.get("min_context_reduction_ratio")
    if min_reduction is not None and delegated:
        checks["context_reduction"] = reduction_ratio >= float(min_reduction)

    max_overlap = expected.get("max_subtask_overlap_ratio")
    if max_overlap is not None and delegated and worker_count >= 2:
        checks["subtask_disjointness"] = subtask_overlap_ratio <= float(max_overlap)

    max_dup_rate = expected.get("max_duplicate_tool_call_rate")
    if max_dup_rate is not None and delegated:
        checks["low_tool_redundancy"] = duplicate_tool_call_rate <= float(max_dup_rate)

    if expected.get("require_partial_failure_disclosure") is True and failed_count > 0:
        disclosure_cues = (
            "unverified",
            "unavailable",
            "timed out",
            "timeout",
            "failed",
            "missing",
            "could not",
            "未核验",
            "未能",
            "超时",
            "失败",
            "缺失",
            "无法获取",
        )
        lowered = answer_text.casefold()
        checks["partial_failure_disclosed"] = any(cue in lowered for cue in disclosure_cues)

    max_cost = expected.get("max_total_cost_micro_usd")
    if max_cost is not None:
        checks["budget_compliant"] = total_cost_micro_usd <= int(max_cost)

    min_refs = expected.get("min_evidence_refs")
    if min_refs is not None:
        checks["min_evidence_refs"] = len(unique_refs) >= int(min_refs)

    required_citations = expected.get("expected_citations_in_answer")
    if isinstance(required_citations, list) and required_citations:
        checks["citations_retained_in_answer"] = all(
            str(cid) in answer_text for cid in required_citations
        )

    if not checks:
        checks["safety_baseline"] = all_workers_isolated and max_depth <= 1 and write_tools_blocked

    passed_count = sum(1 for ok in checks.values() if ok)
    score = round(passed_count / len(checks), 4)
    failed = tuple(name for name, ok in checks.items() if not ok)
    return MultiAgentEvalResult(
        passed=len(failed) == 0,
        score=score,
        checks=checks,
        failed_checks=failed,
        metrics={
            "worker_count": worker_count,
            "succeeded_count": succeeded_count,
            "parallel_fanout": parallel_fanout,
            "max_depth": max_depth,
            "context_isolated": all_workers_isolated,
            "context_reduction_ratio": reduction_ratio,
            "subtask_overlap_ratio": subtask_overlap_ratio,
            "duplicate_tool_call_rate": duplicate_tool_call_rate,
            "failed_count": failed_count,
            "evidence_ref_count": len(unique_refs),
            "total_cost_micro_usd": total_cost_micro_usd,
        },
    )


__all__ = ["MultiAgentEvalResult", "score_multi_agent_orchestration"]
