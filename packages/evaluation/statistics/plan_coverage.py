"""Plan-based reliability for externally assessed trials. No storage or model access."""

from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal, get_args
from uuid import UUID

from packages.evaluation.statistics.methods import TrialOutcome, summarize_reliability

# Shared with the receipt schema. Only these fixed dimensions may become report keys.
Check = Literal[
    "correctness",
    "isolation",
    "rendered",
    "selection",
    "fidelity",
    "continuity",
    "evidence",
    "expansion",
    "intent",
    "safety",
    "regression",
    "scope",
    "correction",
    "repetition",
]
_CHECKS = frozenset(get_args(Check))
_Slot = tuple[UUID, str, int]
_Row = Mapping[str, Any]


def _slot(row: _Row, k: int) -> _Slot:
    if not isinstance(row, Mapping):
        raise ValueError("Invalid trial identity")
    variant = row.get("variant_id")
    case = row.get("case_key")
    index = row.get("repetition_index")
    if (
        not isinstance(variant, (str, UUID))
        or not isinstance(case, str)
        or not case.strip()
        or type(index) is not int
        or not 0 <= index < k
    ):
        raise ValueError("Invalid trial identity")
    try:
        return UUID(str(variant)), case, index
    except ValueError:
        raise ValueError("Invalid variant identity") from None


def _index(plan: Sequence[_Row], rows: Sequence[_Row], k: int) -> dict[_Slot, _Row | None]:
    if type(k) is not int or k < 1 or not isinstance(plan, Sequence) or not plan:
        raise ValueError("Invalid repetition plan")
    if not isinstance(rows, Sequence):
        raise ValueError("Invalid result list")
    expected = {}
    executions = set()
    variants = set()
    cases = set()
    for trial in plan:
        slot = _slot(trial, k)
        key = trial.get("case_execution_key")
        if not isinstance(key, str) or not key.strip() or key in executions or slot in expected:
            raise ValueError("Invalid or duplicate planned trial")
        executions.add(key)
        expected[slot] = key
        variants.add(slot[0])
        cases.add(slot[1])
    # Uniqueness and bounded indices make this a full Cartesian-product check.
    if len(expected) != len(variants) * len(cases) * k:
        raise ValueError("Incomplete frozen trial plan")
    indexed: dict[_Slot, _Row | None] = dict.fromkeys(expected)
    for row in rows:
        slot = _slot(row, k)
        if (
            slot not in expected
            or expected[slot] != row.get("case_execution_key")
            or indexed[slot] is not None
        ):
            raise ValueError("Unplanned, mismatched or duplicate trial result")
        indexed[slot] = row
    return indexed


def _assess(row: _Row | None, required: list[str]) -> tuple[bool | None, _Row | None]:
    """Return a fully assessed outcome and the reported receipt, independently."""
    if row is None:
        return None, None
    status, verdict = row.get("status"), row.get("verdict")
    checks = row.get("checks", {})
    if not isinstance(checks, Mapping) or any(
        key not in _CHECKS or value not in ("PASS", "FAIL", "INCONCLUSIVE")
        for key, value in checks.items()
    ):
        raise ValueError("Invalid receipt checks")
    if status != "FINAL":
        if checks:
            raise ValueError("Unexpected checks without a final")
        if status in ("PENDING", "UNKNOWN") and verdict is None:
            # Empty while running or after closure. Reported UNKNOWN has a verdict.
            return None, None
        if status in ("UNKNOWN", "CANCELLED") and verdict == "INCONCLUSIVE":
            return None, row
        if status in ("NO_ANSWER", "ERROR") and verdict == "FAIL":
            return None, row
        raise ValueError("Invalid nonfinal receipt")
    if verdict not in ("PASS", "FAIL", "INCONCLUSIVE"):
        raise ValueError("Invalid final verdict")
    if verdict == "INCONCLUSIVE" or any(
        checks.get(name) not in ("PASS", "FAIL") for name in required
    ):
        return None, row
    if verdict == "PASS" and any(value != "PASS" for value in checks.values()):
        raise ValueError("Inconsistent positive verdict")
    return verdict == "PASS", row


def _summary(
    trials: Sequence[tuple[TrialOutcome, _Row | None]], required: list[str], k: int
) -> dict[str, Any]:
    stats = summarize_reliability([outcome for outcome, _ in trials], k=k)
    planned = stats["trial_count"]
    reported = finals = 0
    counts = {name: Counter() for name in required}
    for _, row in trials:
        if row is None:
            continue
        reported += 1
        if row["status"] == "FINAL":
            finals += 1
            for name, tally in counts.items():
                tally[row.get("checks", {}).get(name)] += 1
    checks = {}
    for name, tally in counts.items():
        decided = tally["PASS"] + tally["FAIL"]
        checks[name] = {
            "passed": tally["PASS"],
            "failed": tally["FAIL"],
            "inconclusive": tally["INCONCLUSIVE"],
            "missing": tally[None],
            "coverage_rate": decided / planned,
            "final_coverage_rate": decided / finals if finals else None,
        }

    complete = stats["case_all_success"]
    passed = sum(complete.values())
    failed = sum(stats["case_success_rates"][case] == 0 for case in complete)
    # Never return the per-case dictionaries or any receipt contents.
    return {
        "planned_trials": planned,
        "reported_trials": reported,
        "missing_trials": planned - reported,
        "nonfinal_trials": reported - finals,
        "final_trials": finals,
        "incomplete_finals": finals - stats["known_trial_count"],
        "fully_assessed_trials": stats["known_trial_count"],
        "assessment_coverage_rate": stats["success_coverage_rate"],
        "planned_cases": stats["case_count"],
        "complete_cases": stats["complete_case_count"],
        "incomplete_cases": stats["incomplete_case_count"],
        "all_passed_cases": passed,
        "always_failed_cases": failed,
        "unstable_cases": len(complete) - passed - failed,
        "complete_case_rate": stats["complete_case_rate"],
        "pass_hat_k_all_cases": stats["pass_hat_k_all_cases"],
        "pass_hat_k": stats["pass_hat_k"],
        "checks": checks,
    }


def summarize_plan_coverage(
    planned_trials: Sequence[_Row],
    rows: Sequence[_Row],
    *,
    repetitions: int,
    required_checks: Collection[str],
) -> dict[str, Any]:
    """Join validated report rows to the frozen manifest, including absent receipts.

    The caller authenticates the manifest and receipts and supplies the channel's
    fixed required checks. A negative verdict can coexist with an omitted check.
    Count that gap even though the original verdict remains a failure.
    """
    if (
        not isinstance(required_checks, Collection)
        or not required_checks
        or any(not isinstance(name, str) or name not in _CHECKS for name in required_checks)
    ):
        raise ValueError("Invalid required checks")
    required = sorted(set(required_checks))
    indexed = _index(planned_trials, rows, repetitions)
    by_variant = defaultdict(list)
    all_trials = []
    for (variant, case, index), row in indexed.items():
        success, receipt = _assess(row, required)
        trial = (TrialOutcome(f"{variant}:{case}", index, success), receipt)
        by_variant[variant].append(trial)
        all_trials.append(trial)
    return {
        "schema_version": "plan-coverage-v1",
        "repetitions": repetitions,
        "overall": _summary(all_trials, required, repetitions),
        "variants": [
            {"variant_id": str(variant), **_summary(by_variant[variant], required, repetitions)}
            for variant in sorted(by_variant)
        ],
    }
