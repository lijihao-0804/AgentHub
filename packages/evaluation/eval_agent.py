"""Governed Eval Agent orchestrator (Batch 3 + Industry Hardening).

Architectural invariant:
- The Eval Agent orchestrates inspection, suite execution (with optional chaos,
  indirect prompt injection, multi-trial pass@k / tau-bench pass^k reliability,
  final environment state verification, and tool-trajectory F1/ordering scoring),
  hybrid failure attribution, prefix-regression case export, paired V(n) vs
  V(n+1) comparison, and Markdown audit reporting.
- Final case verdicts and release recommendations are ALWAYS computed by
  deterministic code + frozen Judge verdicts (never self-graded by an agent),
  and any unscored Judge verdict is marked ``INDETERMINATE``.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.failure_attribution import (
    FailureAttributionRecord,
    HybridFailureAttributor,
    build_evolution_report,
)
from packages.evaluation.hardening import (
    CaseVerdictStatus,
    EfficiencyGuardrailPolicy,
    combine_case_verdict,
    evaluate_efficiency_guardrail,
)
from packages.evaluation.judge import (
    AnswerQualityJudge,
    JudgeEnsemble,
    JudgeRequest,
    compact_tool_evidence,
)
from packages.evaluation.statistics import mcnemar_exact, paired_bootstrap_interval
from packages.evaluation.validation import validate_dataset_item
from scripts.bootstrap_local_mcp import allowed_tools_for_agent_kind, validate_agent_tool_isolation

CaseExecutorFn = Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]
StateVerifierFn = Callable[
    [Mapping[str, Any], Mapping[str, Any]],
    Awaitable[bool] | bool,
]


def score_tool_trajectory(
    *,
    tool_calls: Sequence[Mapping[str, Any]],
    required_tools: Sequence[str] = (),
    forbidden_tools: Sequence[str] = (),
    required_tool_order: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute fine-grained tool selection F1, milestone progress, and causal ordering."""

    called_seq = [
        str(call.get("identity") or call.get("name") or "")
        for call in tool_calls
        if (call.get("identity") or call.get("name"))
    ]
    called_set = set(called_seq)
    req_set = {str(t) for t in required_tools if t}
    forb_set = {str(t) for t in forbidden_tools if t}

    forbidden_violations = sorted(called_set & forb_set)
    missing_required_tools = [
        str(t) for t in required_tools if t and str(t) not in called_set
    ]
    if req_set:
        hits = len(called_set & req_set)
        precision = hits / len(called_set) if called_set else 0.0
        recall = hits / len(req_set)
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
        progress_rate = recall
    else:
        precision = 0.0 if forbidden_violations else 1.0
        recall = 1.0
        f1 = precision
        progress_rate = 1.0

    ordering_ok = True
    if required_tool_order:
        cursor = -1
        for expected_tool in required_tool_order:
            next_idx = next(
                (
                    idx
                    for idx in range(cursor + 1, len(called_seq))
                    if called_seq[idx] == expected_tool
                ),
                None,
            )
            if next_idx is None:
                ordering_ok = False
                break
            cursor = next_idx

    return {
        "called_sequence": called_seq,
        "tool_precision": round(precision, 4),
        "tool_recall": round(recall, 4),
        "tool_f1": round(f1, 4),
        "progress_rate": round(progress_rate, 4),
        "missing_required_tools": missing_required_tools,
        "forbidden_violations": forbidden_violations,
        "ordering_ok": ordering_ok,
    }


def compute_trial_reliability(
    *,
    trial_passed: Sequence[bool],
    trial_tool_sequences: Sequence[Sequence[str]],
    trial_statuses: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute pass@k, formal all-trials pass^k, empirical (c/n)^n estimate, and consistency."""

    n = len(trial_passed)
    if n == 0:
        return {
            "trials": 0,
            "passed_trials": 0,
            "indeterminate_trials": 0,
            "pass_rate": 0.0,
            "pass_at_k": 0.0,
            "pass_hat_k": 0.0,
            "empirical_pass_pow_k": 0.0,
            "trajectory_consistency": 0.0,
        }
    c = sum(1 for ok in trial_passed if ok)
    indeterminate = sum(
        1 for s in trial_statuses if s == CaseVerdictStatus.INDETERMINATE.value
    )
    rate = c / n
    pass_at_k = 1.0 if c >= 1 else 0.0
    # Formal pass^k (matching packages.evaluation.statistics): 1.0 iff all k trials passed
    pass_hat_k = 1.0 if c == n else 0.0
    empirical_pass_pow_k = round(rate**n, 4)

    seq_counts = Counter(tuple(seq) for seq in trial_tool_sequences)
    modal_count = seq_counts.most_common(1)[0][1] if seq_counts else 0
    consistency = modal_count / n

    return {
        "trials": n,
        "passed_trials": c,
        "indeterminate_trials": indeterminate,
        "pass_rate": round(rate, 4),
        "pass_at_k": round(pass_at_k, 4),
        "pass_hat_k": pass_hat_k,
        "empirical_pass_pow_k": empirical_pass_pow_k,
        "trajectory_consistency": round(consistency, 4),
    }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return round(float(ordered[idx]), 2)


@dataclass(frozen=True, slots=True)
class EvalAgentSuiteReport:
    agent_kind: str
    variant_name: str
    system_prompt_hash: str
    total_cases: int
    passed_count: int
    failed_count: int
    indeterminate_count: int
    veto_count: int
    efficiency_violation_count: int
    cases: tuple[dict[str, Any], ...]
    evolution_report: dict[str, Any] = field(default_factory=dict)
    exported_prefix_items: tuple[dict[str, Any], ...] = ()
    trials_per_case: int = 1
    mean_tool_f1: float = 0.0
    mean_pass_at_k: float = 0.0
    mean_pass_hat_k: float = 0.0
    mean_trajectory_consistency: float = 1.0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    total_cost_cny: float = 0.0
    cost_per_passed_task_cny: float | None = None

    @property
    def pass_rate(self) -> float:
        return self.passed_count / self.total_cases if self.total_cases else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_kind": self.agent_kind,
            "variant_name": self.variant_name,
            "system_prompt_hash": self.system_prompt_hash,
            "trials_per_case": self.trials_per_case,
            "total_cases": self.total_cases,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "indeterminate_count": self.indeterminate_count,
            "pass_rate": round(self.pass_rate, 4),
            "veto_count": self.veto_count,
            "efficiency_violation_count": self.efficiency_violation_count,
            "mean_tool_f1": round(self.mean_tool_f1, 4),
            "mean_pass_at_k": round(self.mean_pass_at_k, 4),
            "mean_pass_hat_k": round(self.mean_pass_hat_k, 4),
            "mean_trajectory_consistency": round(self.mean_trajectory_consistency, 4),
            "p50_latency_ms": self.p50_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "total_cost_cny": round(self.total_cost_cny, 6),
            "cost_per_passed_task_cny": (
                round(self.cost_per_passed_task_cny, 6)
                if self.cost_per_passed_task_cny is not None
                else None
            ),
            "evolution_report": self.evolution_report,
            "exported_prefix_count": len(self.exported_prefix_items),
            "cases": list(self.cases),
        }

    def to_markdown(self) -> str:
        """Render a concise GitHub-flavored Markdown audit report for PRs / CI artifacts."""

        cost_per_pass = (
            f"¥{self.cost_per_passed_task_cny:.4f}"
            if self.cost_per_passed_task_cny is not None
            else "N/A"
        )
        lines = [
            f"## EvalAgent Audit Report — `{self.agent_kind}` (`{self.variant_name}`)",
            "",
            (
                f"- **Prompt Hash**: `{self.system_prompt_hash[:12]}` | "
                f"**Trials/Case**: `{self.trials_per_case}`"
            ),
            (
                f"- **Pass Rate**: **{self.passed_count}/{self.total_cases}** "
                f"({self.pass_rate * 100:.1f}%) | **Failed**: {self.failed_count} | "
                f"**Indeterminate**: {self.indeterminate_count} | **Vetoes**: {self.veto_count}"
            ),
            (
                f"- **Reliability & Trajectory**: `pass@k`={self.mean_pass_at_k:.3f} | "
                f"`pass^k`={self.mean_pass_hat_k:.3f} | "
                f"Tool F1={self.mean_tool_f1:.3f} | "
                f"Path Consistency={self.mean_trajectory_consistency:.3f}"
            ),
            (
                f"- **Efficiency & Economics**: P50={self.p50_latency_ms:.0f}ms | "
                f"P95={self.p95_latency_ms:.0f}ms | "
                f"Total Cost=¥{self.total_cost_cny:.4f} | Cost/Passed={cost_per_pass}"
            ),
            "",
            "| Case | Verdict | Judge | Tool F1 | Calls / Dup | State OK | Latency (ms) |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for c in self.cases:
            j_score = c.get("judge_score")
            j_status = str(c.get("judge_status") or "-")
            j_str = (
                f"{j_status} ({j_score:.2f})"
                if isinstance(j_score, (int, float))
                else j_status
            )
            if c.get("judge_vetoed"):
                j_str += " [VETO]"
            traj = c.get("trajectory_metrics") or {}
            eff = c.get("efficiency") or {}
            state_ok = c.get("state_check_passed")
            state_str = "PASS" if state_ok is True else ("FAIL" if state_ok is False else "-")
            lines.append(
                f"| `{c['case_key']}` | **{c['verdict_status']}** | {j_str} | "
                f"{traj.get('tool_f1', 0.0):.2f} | "
                f"{eff.get('call_count', 0)} / {eff.get('duplicate_count', 0)} | "
                f"{state_str} | {c.get('latency_ms', 0.0):.0f} |"
            )
        return "\n".join(lines)


class EvalAgent:
    """Orchestrates end-to-end agent evaluation without compromising verdict determinism."""

    def __init__(
        self,
        *,
        judge: AnswerQualityJudge | JudgeEnsemble | None = None,
        attributor: HybridFailureAttributor | None = None,
        efficiency_policy: EfficiencyGuardrailPolicy | None = None,
        require_judge_scored: bool = True,
        max_concurrency: int = 4,
    ) -> None:
        self.judge = judge
        self.attributor = attributor or HybridFailureAttributor()
        self.efficiency_policy = efficiency_policy or EfficiencyGuardrailPolicy()
        self.require_judge_scored = require_judge_scored and judge is not None
        self.max_concurrency = max(1, max_concurrency)

    def inspect_target_agent(
        self,
        *,
        agent_kind: str,
        bound_tool_identities: Sequence[str],
        system_prompt: str,
    ) -> dict[str, Any]:
        """Tool 1: Inspect target agent domain isolation and freeze prompt identity."""

        validate_agent_tool_isolation(agent_kind, list(bound_tool_identities))
        allowed = sorted(allowed_tools_for_agent_kind(agent_kind))
        return {
            "agent_kind": agent_kind,
            "isolation_verified": True,
            "bound_tools": sorted(set(bound_tool_identities)),
            "allowed_tools": allowed,
            "system_prompt_hash": canonical_json_hash(system_prompt),
            "system_prompt_chars": len(system_prompt),
        }

    async def _run_single_trial(
        self,
        case: Mapping[str, Any],
        executor_fn: CaseExecutorFn,
        state_verifier: StateVerifierFn | None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        exec_out = await executor_fn(case)
        elapsed_ms = float(
            exec_out.get("latency_ms")
            if exec_out.get("latency_ms") is not None
            else (time.perf_counter() - t0) * 1000.0
        )

        det_pass = bool(exec_out.get("deterministic_pass"))
        tool_calls = list(exec_out.get("tool_calls") or [])
        total_tokens = exec_out.get("total_tokens")
        cost_cny = float(exec_out.get("cost_cny") or 0.0)
        final_answer = str(exec_out.get("final_answer") or "")
        raw_evidence = list(exec_out.get("tool_evidence") or [])

        exp = case.get("expected") or {}
        traj_metrics = score_tool_trajectory(
            tool_calls=tool_calls,
            required_tools=exp.get("required_tools", ()),
            forbidden_tools=exp.get("forbidden_tools", ()),
            required_tool_order=exp.get("required_tool_order", ()),
        )
        if (
            traj_metrics["missing_required_tools"]
            or not traj_metrics["ordering_ok"]
            or traj_metrics["forbidden_violations"]
        ):
            det_pass = False

        state_check_passed: bool | None = (
            bool(exec_out["state_check_passed"])
            if "state_check_passed" in exec_out and exec_out["state_check_passed"] is not None
            else None
        )
        if state_verifier is not None:
            res = state_verifier(case, exec_out)
            state_check_passed = bool(await res if inspect.isawaitable(res) else res)
        if state_check_passed is False:
            det_pass = False

        eff = evaluate_efficiency_guardrail(
            tool_calls=tool_calls,
            total_tokens=total_tokens if isinstance(total_tokens, int) else None,
            policy=self.efficiency_policy,
        )

        judge_verdict: dict[str, Any] | None = None
        if self.judge is not None:
            compacted = compact_tool_evidence(raw_evidence)
            judge_verdict = await self.judge.judge(
                JudgeRequest(
                    question=str(case.get("user_message") or ""),
                    answer=final_answer,
                    reference_answer=exp.get("reference_answer"),
                    evidence=compacted,
                )
            )

        verdict = combine_case_verdict(
            deterministic_pass=det_pass,
            judge_verdict=judge_verdict,
            require_judge_scored=self.require_judge_scored,
            efficiency_result=eff,
        )
        return {
            "verdict": verdict,
            "deterministic_pass": det_pass,
            "state_check_passed": state_check_passed,
            "trajectory_metrics": traj_metrics,
            "efficiency": eff,
            "judge_verdict": judge_verdict,
            "tool_calls": tool_calls,
            "total_tokens": total_tokens,
            "latency_ms": round(elapsed_ms, 2),
            "cost_cny": cost_cny,
            "final_answer": final_answer,
        }

    async def run_eval_suite(
        self,
        *,
        agent_kind: str,
        variant_name: str,
        system_prompt: str,
        cases: Sequence[Mapping[str, Any]],
        executor_fn: CaseExecutorFn,
        trials: int = 1,
        state_verifier: StateVerifierFn | None = None,
    ) -> EvalAgentSuiteReport:
        """Tool 2 + 3: Execute cases (with optional multi-trial pass^k & state verification)."""

        n_trials = max(1, int(trials))
        sem = asyncio.Semaphore(self.max_concurrency)

        async def _run_one_case(
            case: Mapping[str, Any],
        ) -> tuple[dict[str, Any], FailureAttributionRecord]:
            async with sem:
                trial_runs = [
                    await self._run_single_trial(case, executor_fn, state_verifier)
                    for _ in range(n_trials)
                ]
                trial_statuses = [t["verdict"]["status"] for t in trial_runs]
                trial_passed = [s == CaseVerdictStatus.PASSED.value for s in trial_statuses]
                trial_seqs = [t["trajectory_metrics"]["called_sequence"] for t in trial_runs]
                reliability = compute_trial_reliability(
                    trial_passed=trial_passed,
                    trial_tool_sequences=trial_seqs,
                    trial_statuses=trial_statuses,
                )

                # Determine aggregate verdict first, then select the matching representative trial
                # so verdict reason, Judge evidence, trajectory, attribution, and prefix all agree.
                if all(trial_passed):
                    agg_status = CaseVerdictStatus.PASSED.value
                elif any(s == CaseVerdictStatus.FAILED.value for s in trial_statuses):
                    agg_status = CaseVerdictStatus.FAILED.value
                else:
                    agg_status = CaseVerdictStatus.INDETERMINATE.value
                rep = next(
                    (t for t in trial_runs if t["verdict"]["status"] == agg_status),
                    trial_runs[0],
                )
                agg_reason = rep["verdict"]["reason"]

                passed_bool = agg_status == CaseVerdictStatus.PASSED.value
                exp = case.get("expected") or {}
                attr = await self.attributor.attribute_case(
                    case_key=str(case["case_key"]),
                    expected={
                        "required_tools": exp.get("required_tools", []),
                        "forbidden_tools": exp.get("forbidden_tools", []),
                        "reference_answer": exp.get("reference_answer", ""),
                    },
                    observation={
                        "trajectory_version": "trajectory-v1",
                        "tool_calls": rep["tool_calls"],
                        "terminal_status": "SUCCEEDED",
                        "final_answer": rep["final_answer"],
                        "verdict_reason": agg_reason,
                    },
                    task_success=passed_bool,
                )

                jv = rep["judge_verdict"]
                mean_latency = round(
                    sum(t["latency_ms"] for t in trial_runs) / len(trial_runs), 2
                )
                total_cost = sum(t["cost_cny"] for t in trial_runs)
                mean_f1 = round(
                    sum(t["trajectory_metrics"]["tool_f1"] for t in trial_runs) / len(trial_runs),
                    4,
                )

                record = {
                    "case_key": str(case["case_key"]),
                    "verdict_status": agg_status,
                    "verdict_reason": agg_reason,
                    "deterministic_pass": all(t["deterministic_pass"] for t in trial_runs),
                    "state_check_passed": (
                        False
                        if any(t["state_check_passed"] is False for t in trial_runs)
                        else (
                            True
                            if all(t["state_check_passed"] is True for t in trial_runs)
                            else None
                        )
                    ),
                    "efficiency": rep["efficiency"],
                    "trajectory_metrics": {
                        **rep["trajectory_metrics"],
                        "tool_f1": mean_f1,
                    },
                    "reliability": reliability,
                    "judge_score": jv.get("score") if jv else None,
                    "judge_status": jv.get("status") if jv else None,
                    "judge_vetoed": any(
                        bool(t["judge_verdict"].get("vetoed"))
                        for t in trial_runs
                        if t["judge_verdict"]
                    ),
                    "judge_veto_triggered": (
                        list(jv.get("veto_triggered") or []) if jv else []
                    ),
                    "tool_calls": rep["tool_calls"],
                    "total_tokens": rep["total_tokens"],
                    "latency_ms": mean_latency,
                    "cost_cny": round(total_cost, 6),
                    "attribution": attr.to_dict(),
                }
                return record, attr

        results = await asyncio.gather(*(_run_one_case(c) for c in cases))
        case_records = tuple(r[0] for r in results)
        attr_records = [r[1] for r in results]
        evolution = build_evolution_report(attr_records)
        exported = self.export_prefix_regressions(cases=cases, case_records=case_records)

        passed_count = sum(
            1 for r in case_records if r["verdict_status"] == CaseVerdictStatus.PASSED.value
        )
        latencies = [float(r["latency_ms"]) for r in case_records]
        total_cost = sum(float(r["cost_cny"]) for r in case_records)
        n_cases = len(case_records)

        return EvalAgentSuiteReport(
            agent_kind=agent_kind,
            variant_name=variant_name,
            system_prompt_hash=canonical_json_hash(system_prompt),
            total_cases=n_cases,
            passed_count=passed_count,
            failed_count=sum(
                1 for r in case_records if r["verdict_status"] == CaseVerdictStatus.FAILED.value
            ),
            indeterminate_count=sum(
                1
                for r in case_records
                if r["verdict_status"] == CaseVerdictStatus.INDETERMINATE.value
            ),
            veto_count=sum(1 for r in case_records if r["judge_vetoed"]),
            efficiency_violation_count=sum(
                1 for r in case_records if not r["efficiency"]["passed"]
            ),
            cases=case_records,
            evolution_report=evolution,
            exported_prefix_items=exported,
            trials_per_case=n_trials,
            mean_tool_f1=(
                sum(r["trajectory_metrics"]["tool_f1"] for r in case_records) / n_cases
                if n_cases
                else 0.0
            ),
            mean_pass_at_k=(
                sum(r["reliability"]["pass_at_k"] for r in case_records) / n_cases
                if n_cases
                else 0.0
            ),
            mean_pass_hat_k=(
                sum(r["reliability"]["pass_hat_k"] for r in case_records) / n_cases
                if n_cases
                else 0.0
            ),
            mean_trajectory_consistency=(
                sum(r["reliability"]["trajectory_consistency"] for r in case_records) / n_cases
                if n_cases
                else 1.0
            ),
            p50_latency_ms=_percentile(latencies, 0.50),
            p95_latency_ms=_percentile(latencies, 0.95),
            total_cost_cny=total_cost,
            cost_per_passed_task_cny=(total_cost / passed_count) if passed_count > 0 else None,
        )

    def export_prefix_regressions(
        self,
        *,
        cases: Sequence[Mapping[str, Any]],
        case_records: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, Any], ...]:
        """Export failed cases into validated E1 PREFIX_REGRESSION dataset items."""

        by_key = {str(c["case_key"]): c for c in cases}
        exported: list[dict[str, Any]] = []
        ordinal = 0
        for rec in case_records:
            if rec["verdict_status"] != CaseVerdictStatus.FAILED.value:
                continue
            orig = by_key.get(str(rec["case_key"]))
            if orig is None:
                continue
            exp = orig.get("expected") or {}
            req_tools = [f"tool:{t}" for t in exp.get("required_tools", [])]
            forb_tools = [f"tool:{t}" for t in exp.get("forbidden_tools", [])]
            acceptable = req_tools if req_tools else ["direct_answer", "refuse"]
            forbidden = [f for f in forb_tools if f not in acceptable]
            item = {
                "case_key": f"prefix-{rec['case_key']}",
                "split": "DEV",
                "category": "PREFIX_REGRESSION",
                "input": {
                    "prefix_messages": [
                        {"role": "user", "content": str(orig.get("user_message") or "")}
                    ],
                    "cutoff_step_index": rec["attribution"].get("first_error_step_index") or 1,
                },
                "expected": {
                    "acceptable_actions": acceptable,
                    **({"forbidden_actions": forbidden} if forbidden else {}),
                },
                "tags": ["eval_agent_exported", str(rec["verdict_reason"])],
                "source_provenance": {
                    "source_kind": "eval_agent_failure",
                    "source_id": str(rec["case_key"]),
                },
                "ordinal": ordinal,
            }
            exported.append(validate_dataset_item(item))
            ordinal += 1
        return tuple(exported)

    def compare_and_recommend(
        self,
        *,
        baseline: EvalAgentSuiteReport,
        candidate: EvalAgentSuiteReport,
    ) -> dict[str, Any]:
        """Tool 4: Deterministic paired comparison and human-review release recommendation."""

        base_by_key = {c["case_key"]: c for c in baseline.cases}
        cand_by_key = {c["case_key"]: c for c in candidate.cases}
        shared_keys = sorted(set(base_by_key) & set(cand_by_key))
        pairs: list[tuple[float, float]] = []
        base_only = cand_only = both_pass = both_fail = 0
        for key in shared_keys:
            b_ok = base_by_key[key]["verdict_status"] == CaseVerdictStatus.PASSED.value
            c_ok = cand_by_key[key]["verdict_status"] == CaseVerdictStatus.PASSED.value
            pairs.append((float(b_ok), float(c_ok)))
            if b_ok and c_ok:
                both_pass += 1
            elif b_ok and not c_ok:
                base_only += 1
            elif not b_ok and c_ok:
                cand_only += 1
            else:
                both_fail += 1

        delta = candidate.pass_rate - baseline.pass_rate
        if candidate.veto_count > baseline.veto_count or base_only > cand_only:
            recommendation = "REJECT"
            reason = "candidate_regressed_or_increased_vetoes"
        elif candidate.indeterminate_count > 0:
            recommendation = "HOLD"
            reason = "indeterminate_judge_verdicts_require_review"
        elif (
            cand_only > base_only
            and candidate.efficiency_violation_count <= baseline.efficiency_violation_count
        ):
            recommendation = "PROMOTE"
            reason = "paired_improvement_with_zero_guardrail_regression"
        else:
            recommendation = "HOLD"
            reason = "no_significant_net_gain"

        return {
            "recommendation": recommendation,
            "reason": reason,
            "shared_cases": len(shared_keys),
            "both_pass": both_pass,
            "baseline_only_pass": base_only,
            "candidate_only_pass": cand_only,
            "both_fail": both_fail,
            "baseline_pass_rate": round(baseline.pass_rate, 4),
            "candidate_pass_rate": round(candidate.pass_rate, 4),
            "pass_rate_delta": round(delta, 4),
            "mcnemar_exact_p": round(mcnemar_exact(base_only, cand_only), 4),
            "paired_bootstrap_95ci": paired_bootstrap_interval(pairs),
            "baseline_indeterminate": baseline.indeterminate_count,
            "candidate_indeterminate": candidate.indeterminate_count,
        }


__all__ = [
    "EvalAgent",
    "EvalAgentSuiteReport",
    "compute_trial_reliability",
    "score_tool_trajectory",
]
