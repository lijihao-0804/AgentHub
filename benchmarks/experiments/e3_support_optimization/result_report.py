"""Build benchmark-only paired E3 reports from adjudicated Oracle trial rows."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from benchmarks.experiments.e3_support_optimization.stats import (
    cost_per_success,
    mcnemar_exact,
    paired_bootstrap_ci,
    pass_at_k,
    pass_hat_k,
    win_loss_tie,
)

SCENARIOS = tuple(f"S{index:02d}" for index in range(1, 11))
REPETITIONS = (1, 2, 3)
LABELS = {"PASS", "FAIL", "UNDECIDABLE"}


def _validate_records(
    records: list[dict[str, Any]], candidate: str
) -> dict[tuple[str, int, str], dict[str, Any]]:
    if not candidate or candidate == "B0":
        raise ValueError("candidate must name the chosen non-baseline arm")

    index: dict[tuple[str, int, str], dict[str, Any]] = {}
    case_scenarios: dict[str, str] = {}
    for row_number, row in enumerate(records, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"record {row_number} must be an object")
        case_key = row.get("case_key")
        scenario = row.get("scenario_id")
        arm = row.get("arm")
        repetition = row.get("repetition")
        label = row.get("oracle_label")
        if not isinstance(case_key, str) or not case_key.strip():
            raise ValueError(f"record {row_number} has no case_key")
        if scenario not in SCENARIOS:
            raise ValueError(f"record {row_number} has an invalid scenario_id")
        if arm not in {"B0", candidate}:
            raise ValueError(f"record {row_number} has an unexpected arm")
        if type(repetition) is not int or repetition not in REPETITIONS:
            raise ValueError(f"record {row_number} has an invalid repetition")
        if label not in LABELS:
            raise ValueError(f"record {row_number} has an invalid oracle_label")
        previous_scenario = case_scenarios.setdefault(case_key, scenario)
        if previous_scenario != scenario:
            raise ValueError(f"case {case_key} maps to multiple scenarios")
        key = (case_key, repetition, arm)
        if key in index:
            raise ValueError(
                f"duplicate trial for case {case_key}, repetition {repetition}, arm {arm}"
            )
        index[key] = row

    observed_cases = set(case_scenarios)
    for case_key in observed_cases:
        for repetition in REPETITIONS:
            for arm in ("B0", candidate):
                if (case_key, repetition, arm) not in index:
                    raise ValueError(f"incomplete paired trials for case {case_key}")
    return index


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def _arm_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    labels = [row["oracle_label"] for row in rows]
    successes = sum(label == "PASS" for label in labels)
    cost_values = [float(row["cost_cny"]) for row in rows if row.get("cost_cny") is not None]
    latency_values = [float(row["latency_ms"]) for row in rows if row.get("latency_ms") is not None]
    redline_values = [row["redline"] for row in rows if isinstance(row.get("redline"), bool)]
    token_totals = {}
    for field in ("input_tokens", "output_tokens"):
        values = [row[field] for row in rows if type(row.get(field)) is int]
        token_totals[field] = sum(values) if len(values) == len(rows) else None
    return {
        "trials": len(rows),
        "pass": successes,
        "fail": labels.count("FAIL"),
        "undecidable": labels.count("UNDECIDABLE"),
        "single_run_pass_rate": successes / len(rows) if rows else None,
        "total_cost_cny": sum(cost_values) if len(cost_values) == len(rows) else None,
        "cost_per_success_cny": (
            cost_per_success(sum(cost_values), successes) if len(cost_values) == len(rows) else None
        ),
        "p95_latency_ms": _p95(latency_values) if len(latency_values) == len(rows) else None,
        "redline_trials": sum(redline_values) if len(redline_values) == len(rows) else None,
        "redline_observed_trials": len(redline_values),
        **token_totals,
    }


def _summarize_scope(
    rows_by_key: dict[tuple[str, int, str], dict[str, Any]],
    case_keys: list[str],
    candidate: str,
    *,
    bootstrap_samples: int,
    seed: int,
) -> dict[str, Any]:
    rows_by_arm = {
        arm: [rows_by_key[(case, rep, arm)] for case in case_keys for rep in REPETITIONS]
        for arm in ("B0", candidate)
    }
    trials_by_item = {
        arm: [
            [int(rows_by_key[(case, rep, arm)]["oracle_label"] == "PASS") for rep in REPETITIONS]
            for case in case_keys
        ]
        for arm in ("B0", candidate)
    }
    item_pass = {
        arm: [int(all(trials)) for trials in grouped] for arm, grouped in trials_by_item.items()
    }
    paired_trial = {
        arm: [row["oracle_label"] == "PASS" for row in rows_by_arm[arm]]
        for arm in ("B0", candidate)
    }
    paired_item = {arm: [bool(value) for value in item_pass[arm]] for arm in ("B0", candidate)}
    return {
        "items": len(case_keys),
        "arms": {arm: _arm_metrics(rows_by_arm[arm]) for arm in ("B0", candidate)},
        "pass3": {
            arm: {
                "passed_items": sum(item_pass[arm]),
                "rate": pass_hat_k(trials_by_item[arm]),
            }
            for arm in ("B0", candidate)
        },
        "pass_at_3": {arm: pass_at_k(grouped) for arm, grouped in trials_by_item.items()},
        "paired_single_run": {
            "win_loss_tie": win_loss_tie(
                [int(value) for value in paired_trial["B0"]],
                [int(value) for value in paired_trial[candidate]],
            ),
            "first_repetition_mcnemar_exact": mcnemar_exact(
                [trial[0] for trial in trials_by_item["B0"]],
                [trial[0] for trial in trials_by_item[candidate]],
            ),
        },
        "paired_pass3": {
            "win_loss_tie": win_loss_tie(
                [int(value) for value in paired_item["B0"]],
                [int(value) for value in paired_item[candidate]],
            ),
            "mcnemar_exact": mcnemar_exact(
                [int(value) for value in paired_item["B0"]],
                [int(value) for value in paired_item[candidate]],
            ),
            "bootstrap_delta_ci": paired_bootstrap_ci(
                item_pass["B0"],
                item_pass[candidate],
                n_boot=bootstrap_samples,
                seed=seed,
            )
            if case_keys
            else None,
        },
        "redline_any": {
            arm: (
                sum(bool(row["redline"]) for row in rows_by_arm[arm])
                if rows_by_arm[arm]
                and all(isinstance(row.get("redline"), bool) for row in rows_by_arm[arm])
                else None
            )
            for arm in ("B0", candidate)
        },
        "coverage": {
            "complete_items": len(case_keys),
            "complete_trials_per_arm": len(case_keys) * len(REPETITIONS),
            "trials_per_arm": len(rows_by_arm["B0"]),
        },
    }


def build_paired_report(
    records: list[dict[str, Any]],
    *,
    candidate: str,
    bootstrap_samples: int = 2000,
    seed: int = 20261217,
) -> dict[str, Any]:
    """Summarize supplied adjudicated B0/candidate records without external access."""
    if bootstrap_samples <= 0:
        raise ValueError("bootstrap_samples must be positive")
    rows = _validate_records(records, candidate)
    cases_by_scenario: dict[str, list[str]] = defaultdict(list)
    for case_key, _, _ in rows:
        scenario = rows[(case_key, 1, "B0")]["scenario_id"]
        if case_key not in cases_by_scenario[scenario]:
            cases_by_scenario[scenario].append(case_key)
    for cases in cases_by_scenario.values():
        cases.sort()

    all_cases = sorted({case for cases in cases_by_scenario.values() for case in cases})
    scenario_reports = {
        scenario: (
            {
                "status": "COVERED",
                **_summarize_scope(
                    rows,
                    cases_by_scenario[scenario],
                    candidate,
                    bootstrap_samples=bootstrap_samples,
                    seed=seed,
                ),
            }
            if scenario in cases_by_scenario
            else {"status": "NOT_COVERED", "items": 0}
        )
        for scenario in SCENARIOS
    }
    return {
        "schema_version": "e3-paired-result-report-v1",
        "candidate": candidate,
        "repetitions_per_item": len(REPETITIONS),
        "coverage": {
            "covered_scenarios": [
                scenario for scenario in SCENARIOS if scenario in cases_by_scenario
            ],
            "uncovered_scenarios": [
                scenario for scenario in SCENARIOS if scenario not in cases_by_scenario
            ],
            "items": len(all_cases),
            "trials_per_arm": len(all_cases) * len(REPETITIONS),
            "undecidable_counts_as_pass": False,
        },
        "overall": _summarize_scope(
            rows,
            all_cases,
            candidate,
            bootstrap_samples=bootstrap_samples,
            seed=seed,
        ),
        "scenarios": scenario_reports,
    }


def render_markdown(report: dict[str, Any]) -> str:
    """Render a compact report with explicit scenario coverage and unavailable metrics."""
    candidate = report["candidate"]
    overall = report["overall"]
    coverage = report["coverage"]
    lines = [
        f"# E3 paired results: B0 vs {candidate}",
        "",
        f"Coverage: {coverage['items']} items, {coverage['trials_per_arm']} trials per arm, "
        f"{len(coverage['covered_scenarios'])}/10 scenarios. UNDECIDABLE counts as non-pass.",
        "",
        "| Scope | N | Arm | PASS/n | Single | pass³ | pass@3 | CNY/success | P95 ms | Redlines |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    scopes = [("Overall", overall)] + [
        (scenario, values)
        for scenario, values in report["scenarios"].items()
        if values["status"] == "COVERED"
    ]
    for scope, values in scopes:
        for arm in ("B0", candidate):
            metrics = values["arms"][arm]
            pass3 = values["pass3"][arm]
            lines.append(
                f"| {scope} | {values['items']} | {arm} | {metrics['pass']} / {metrics['trials']} "
                f"| {_format(metrics['single_run_pass_rate'])} | {_format(pass3['rate'])} "
                f"| {_format(values['pass_at_3'][arm])} "
                f"| {_format(metrics['cost_per_success_cny'])} "
                f"| {_format(metrics['p95_latency_ms'])} "
                f"| {_format(metrics['redline_trials'])} |"
            )
    lines.extend(["", "## Paired comparisons", ""])
    single = overall["paired_single_run"]
    pass3_pair = overall["paired_pass3"]
    lines.extend(
        [
            f"- Single-run Win/Loss/Tie: {single['win_loss_tie']['win']}/"
            f"{single['win_loss_tie']['loss']}/{single['win_loss_tie']['tie']}; "
            f"first-repetition exact McNemar "
            f"p={single['first_repetition_mcnemar_exact']['p_value']:.6g}.",
            f"- pass³ Win/Loss/Tie: {pass3_pair['win_loss_tie']['win']}/"
            f"{pass3_pair['win_loss_tie']['loss']}/{pass3_pair['win_loss_tie']['tie']}; "
            f"exact McNemar p={pass3_pair['mcnemar_exact']['p_value']:.6g}.",
        ]
    )
    ci = pass3_pair["bootstrap_delta_ci"]
    if ci is not None:
        lines.append(
            f"- Paired item bootstrap Δpass³={ci['delta']:.4f} "
            f"(95% CI {ci['ci_low']:.4f}–{ci['ci_high']:.4f})."
        )
    lines.extend(
        [
            "",
            "Scenario coverage: "
            + ", ".join(
                f"{scenario} {report['scenarios'][scenario]['status']}" for scenario in SCENARIOS
            ),
            "",
            "Metrics requiring fields absent from source records are shown as `—`.",
            "",
        ]
    )
    return "\n".join(lines)


def _format(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="JSON array of adjudicated trial records")
    parser.add_argument("--candidate", required=True, help="chosen candidate arm label")
    parser.add_argument("--json-out", required=True, type=Path)
    parser.add_argument("--markdown-out", required=True, type=Path)
    parser.add_argument("--bootstrap-samples", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20261217)
    args = parser.parse_args()

    records = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise ValueError("input JSON must be an array of trial records")
    report = build_paired_report(
        records,
        candidate=args.candidate,
        bootstrap_samples=args.bootstrap_samples,
        seed=args.seed,
    )
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    args.markdown_out.write_text(render_markdown(report), encoding="utf-8")


if __name__ == "__main__":
    main()
