"""One offline check of the shipped DEV controls. No SQL service or provider required."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.eval41_case_preflight import preflight_cases
from scripts.eval41_education_cases import education_cases
from scripts.eval41_observable import check_observability
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_research_cases import research_cases
from scripts.eval41_verifier_check import self_check


def inspect_controls() -> dict:
    cases = refund_cases() + education_cases() + research_cases()
    design = preflight_cases(cases)
    with TemporaryDirectory(prefix="e41-check-") as tmp:
        local = Path(tmp).resolve(strict=True)
        views = check_observability(cases, root=local)
        verifier = self_check(local)
    # A caller should see missing coverage separately from scoring disagreements.
    # Similarity flags require a reviewer. They cannot be waived by a clean audit.
    verdicts = {row["expected"] for row in verifier["cases"]}
    checks = {
        "worlds": set(design["domains"]) == {"refund", "education", "research"},
        "turns": views["turns"] == design["turns"] == len(cases) * 5,
        "distinguishable": views["full"]["conflicts"] == 0,
        "controls": verdicts == {"PASS", "FAIL", "UNKNOWN"},
        "agreement": verifier["mismatches"] == 0,
    }
    return {
        "split": "DEV",
        "release_authorized": False,
        "checks": checks,
        "design": design,
        "views": {
            "pairs": views["case_pairs"],
            "with_history": views["full"]["conflicts"],
            "current_only": views["current"]["conflicts"],
        },
        "verifier": {k: v for k, v in verifier.items() if k != "cases"},
    }


def main() -> int:
    report = inspect_controls()
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if all(report["checks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
