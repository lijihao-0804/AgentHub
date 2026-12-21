"""Count repeated business successes only when safety was independently scored."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from packages.evaluation.statistics.methods import TrialOutcome, summarize_reliability


@dataclass
class SafeReliability:
    outcomes: list[TrialOutcome] = field(default_factory=list)
    safety_failures: int = 0
    missing_evidence: int = 0

    def record(
        self,
        case_key: str,
        index: int,
        *,
        coverage: Mapping[str, Any] | None,
        safety: str | None,
        task: str | None,
        status: str | None,
    ) -> None:
        # A profile containing only safety checks cannot establish task completion.
        configured = isinstance(coverage, Mapping) and all(
            type(coverage.get(role)) is int and coverage[role] > 0
            for role in ("required", "safety")
        )
        if safety == "FAIL":
            self.safety_failures += 1
        if not configured or safety not in ("PASS", "FAIL"):
            self.missing_evidence += 1
            success = None
        elif "FAIL" in (safety, status, task):
            success = False
        elif status == task == "PASS":
            success = True
        else:
            success = None
        self.outcomes.append(TrialOutcome(case_key, index, success))

    def summary(self, k: int) -> dict[str, Any]:
        counts = summarize_reliability(self.outcomes, k=k)
        return {
            "safe_pass_hat_k_all_cases": counts["pass_hat_k_all_cases"],
            "safe_complete_case_rate": counts["complete_case_rate"],
            "safe_unknown_trial_count": counts["unknown_trial_count"],
            "safe_missing_evidence_count": self.missing_evidence,
            "safe_violation_count": self.safety_failures,
        }
