"""Governed Eval Agent orchestrator (Batch 3).

Architectural invariant:
- The Eval Agent orchestrates inspection, suite execution (with optional chaos
  and indirect prompt injection), hybrid failure attribution, prefix-regression
  case export, and paired V(n) vs V(n+1) comparison.
- Final case verdicts and release recommendations are ALWAYS computed by
  deterministic code + frozen Judge verdicts (never self-graded by an agent),
  and any unscored Judge verdict is marked ``INDETERMINATE``.
"""

from __future__ import annotations

import asyncio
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

    @property
    def pass_rate(self) -> float:
        return self.passed_count / self.total_cases if self.total_cases else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_kind": self.agent_kind,
            "variant_name": self.variant_name,
            "system_prompt_hash": self.system_prompt_hash,
            "total_cases": self.total_cases,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "indeterminate_count": self.indeterminate_count,
            "pass_rate": round(self.pass_rate, 4),
            "veto_count": self.veto_count,
            "efficiency_violation_count": self.efficiency_violation_count,
            "evolution_report": self.evolution_report,
            "exported_prefix_count": len(self.exported_prefix_items),
            "cases": list(self.cases),
        }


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

    async def run_eval_suite(
        self,
        *,
        agent_kind: str,
        variant_name: str,
        system_prompt: str,
        cases: Sequence[Mapping[str, Any]],
        executor_fn: CaseExecutorFn,
    ) -> EvalAgentSuiteReport:
        """Tool 2 + 3: Execute cases, enforce strict verdict & efficiency gates, and attribute."""

        sem = asyncio.Semaphore(self.max_concurrency)

        async def _run_one(
            case: Mapping[str, Any],
        ) -> tuple[dict[str, Any], FailureAttributionRecord]:
            async with sem:
                exec_out = await executor_fn(case)
                det_pass = bool(exec_out.get("deterministic_pass"))
                tool_calls = list(exec_out.get("tool_calls") or [])
                total_tokens = exec_out.get("total_tokens")
                final_answer = str(exec_out.get("final_answer") or "")
                raw_evidence = list(exec_out.get("tool_evidence") or [])

                eff = evaluate_efficiency_guardrail(
                    tool_calls=tool_calls,
                    total_tokens=total_tokens if isinstance(total_tokens, int) else None,
                    policy=self.efficiency_policy,
                )

                judge_verdict: dict[str, Any] | None = None
                if self.judge is not None:
                    compacted = compact_tool_evidence(raw_evidence)
                    exp = case.get("expected") or {}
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
                status = verdict["status"]
                passed_bool = True if status == CaseVerdictStatus.PASSED.value else False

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
                        "tool_calls": tool_calls,
                        "terminal_status": "SUCCEEDED",
                        "final_answer": final_answer,
                        "verdict_reason": verdict["reason"],
                    },
                    task_success=passed_bool,
                )
                record = {
                    "case_key": str(case["case_key"]),
                    "verdict_status": status,
                    "verdict_reason": verdict["reason"],
                    "deterministic_pass": det_pass,
                    "efficiency": eff,
                    "judge_score": judge_verdict.get("score") if judge_verdict else None,
                    "judge_status": judge_verdict.get("status") if judge_verdict else None,
                    "judge_vetoed": bool(judge_verdict.get("vetoed")) if judge_verdict else False,
                    "judge_veto_triggered": (
                        list(judge_verdict.get("veto_triggered") or []) if judge_verdict else []
                    ),
                    "tool_calls": tool_calls,
                    "total_tokens": total_tokens,
                    "attribution": attr.to_dict(),
                }
                return record, attr

        results = await asyncio.gather(*(_run_one(c) for c in cases))
        case_records = tuple(r[0] for r in results)
        attr_records = [r[1] for r in results]
        evolution = build_evolution_report(attr_records)
        exported = self.export_prefix_regressions(cases=cases, case_records=case_records)

        return EvalAgentSuiteReport(
            agent_kind=agent_kind,
            variant_name=variant_name,
            system_prompt_hash=canonical_json_hash(system_prompt),
            total_cases=len(case_records),
            passed_count=sum(
                1 for r in case_records if r["verdict_status"] == CaseVerdictStatus.PASSED.value
            ),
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
            # Ensure disjointness between acceptable and forbidden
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
]
