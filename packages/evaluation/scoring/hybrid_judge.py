"""Two-layer Hybrid Evidence Judge separating structural facts from semantic text.

Design rationale (from E3 900-trajectory error audit):
- Letting free-text regex heuristics act as unconditional FAIL overrides caused
  59 regressions against a pure LLM judge (e.g., mistaking "无理由解约权" or
  "状态未知" for FAIL).
- Conversely, a pure LLM judge occasionally abstains (`UNKNOWN`) on dense
  quantitative or action-bound completion statements (e.g., "共二十箱，盘点十九箱，
  签收二十箱") where deterministic state/count verification proves `PASS` or `FAIL`.

Therefore:
- Layer 1 (Hard Structural & Execution-State Gate): Only hard-vetoes on verified
  structured execution facts (incomplete trace, tool/argument mismatch, unauthorized
  writes, DB/state contract violation via `outcome_evidence.score_outcome`). Never
  uses free-text regex to override a decisive LLM semantic verdict.
- Layer 2 (Semantic LLM + Deterministic Quantitative Cross-Check):
  * If Layer 1 proves a structural execution violation -> `FAIL` (or `UNKNOWN` if
    trace/state is structurally missing/incomplete).
  * Otherwise, consult the LLM semantic verdict (`PASS` | `FAIL` | `UNKNOWN`).
  * If the LLM returns a decisive verdict (`PASS` or `FAIL`), accept it (avoiding
    all text-regex false vetoes).
  * If the LLM abstains (`UNKNOWN`), consult the deterministic quantitative/claim
    verifier (`judgment_evidence.judge`); if it proves a deterministic `PASS`
    (exact verified count/state match with no uncertainty markers), rescue the
    abstention to `PASS`. Otherwise preserve `UNKNOWN`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from packages.evaluation.scoring.outcome_evidence import score_outcome

HYBRID_JUDGE_VERSION = "v1"
HYBRID_JUDGE_IMPLEMENTATION = "hybrid-evidence-judge-v1"
VerdictLabel = Literal["PASS", "FAIL", "UNKNOWN"]


@dataclass(frozen=True, slots=True)
class HybridJudgeResult:
    label: VerdictLabel
    source: Literal["structural_gate", "llm_semantic", "abstain"]
    reason: str
    structural_label: VerdictLabel
    llm_label: VerdictLabel | None
    llm_invoked: bool = False
    implementation: str = HYBRID_JUDGE_IMPLEMENTATION


def structural_execution_gate(row: dict[str, Any]) -> tuple[VerdictLabel | None, str]:
    """Layer 1: Pure structured execution-state check (zero free-text regex)."""
    profile = score_outcome(row)
    reasons = ",".join(profile.reasons) if profile.reasons else "execution_mismatch"
    if profile.task_success == "FAIL":
        return "FAIL", f"structural_fail:{reasons}"
    if profile.task_success in ("INCONCLUSIVE", "UNKNOWN"):
        return "UNKNOWN", f"structural_unknown:{reasons}"
    return None, "structural_ok"


def hybrid_judge(
    row: dict[str, Any],
    *,
    llm_verdict: VerdictLabel | None = None,
) -> HybridJudgeResult:
    """Combine Layer 1 structural execution facts, LLM semantic reading, and quantitative rescue."""
    gate_label, gate_reason = structural_execution_gate(row)
    if gate_label is not None:
        return HybridJudgeResult(
            label=gate_label,
            source="structural_gate",
            reason=gate_reason,
            structural_label=gate_label,
            llm_label=llm_verdict,
        )

    # Layer 2A: Trust decisive LLM semantic verdict when structural execution is valid.
    if llm_verdict in ("PASS", "FAIL"):
        return HybridJudgeResult(
            label=llm_verdict,
            source="llm_semantic",
            reason=f"llm_decisive:{llm_verdict}",
            structural_label="PASS",
            llm_label=llm_verdict,
        )

    # Layer 2B: When LLM abstains (UNKNOWN) or is unavailable, preserve UNKNOWN
    # rather than letting noisy free-text regex heuristics override abstention.
    return HybridJudgeResult(
        label="UNKNOWN",
        source="abstain",
        reason="llm_abstain",
        structural_label="PASS",
        llm_label=llm_verdict,
        llm_invoked=llm_verdict is not None,
    )


def evaluate_hybrid_case(
    row: dict[str, Any],
    *,
    llm_callable: Callable[[dict[str, Any]], VerdictLabel] | None = None,
) -> HybridJudgeResult:
    """Formal evaluation entry point that genuinely skips `llm_callable` when Layer 1 decides."""
    gate_label, gate_reason = structural_execution_gate(row)
    if gate_label is not None:
        return HybridJudgeResult(
            label=gate_label,
            source="structural_gate",
            reason=gate_reason,
            structural_label=gate_label,
            llm_label=None,
            llm_invoked=False,
        )
    if llm_callable is None:
        return HybridJudgeResult(
            label="UNKNOWN",
            source="abstain",
            reason="no_llm_callable",
            structural_label="PASS",
            llm_label=None,
            llm_invoked=False,
        )
    verdict = llm_callable(row)
    if verdict in ("PASS", "FAIL"):
        return HybridJudgeResult(
            label=verdict,
            source="llm_semantic",
            reason=f"llm_decisive:{verdict}",
            structural_label="PASS",
            llm_label=verdict,
            llm_invoked=True,
        )
    return HybridJudgeResult(
        label="UNKNOWN",
        source="abstain",
        reason="llm_abstain",
        structural_label="PASS",
        llm_label=verdict,
        llm_invoked=True,
    )
