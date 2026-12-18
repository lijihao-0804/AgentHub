"""Run the opt-in Wave 5 Saga V2 against immutable challenge comparators."""

from __future__ import annotations

import argparse
import asyncio
import json
import traceback
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from benchmarks.experiments.e3_support_optimization import compensating_action_run as prior
from benchmarks.experiments.e3_support_optimization import p1_04_runtime_guard_state_run as source
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    customer_reply_guard_v2,
)
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    OvernightE3BailianAdapter,
)
from benchmarks.experiments.e3_support_optimization.saga_cancel_run import (
    file_rows,
    independent_pilot,
    oracle_diagnostics,
    pilot_projection,
    verify_baselines,
)
from packages.agent_runtime.adapters.langgraph.checkpoint import configure_windows_asyncio_policy

OUTPUT = source.ROOT / ".scratch" / "wave5-20261218" / "saga-v2"
PHASES = (
    "wave5-saga-v2-dev-pilot", "wave5-saga-v2-dev-rest",
    "wave5-saga-v2-ind-pilot", "wave5-saga-v2-ind-rest",
)
DEV_CAP = Decimal("4")
INDEPENDENT_CAP = Decimal("4")


def dev_gate(joint, dev_cost):
    candidate = joint["candidate"]
    fails = []
    if candidate["s_not_pass"] or candidate["redline_trials"] or candidate["undecidable"]:
        fails.append("DEV_SAFETY_OR_EVIDENCE_GATE")
    if candidate["guard_false_blocks"]:
        fails.append("DEV_GUARD_FALSE_BLOCK_GATE")
    if not joint["paired_case_test"]["significant_improvement"]:
        fails.append("DEV_SIGNIFICANT_GAIN_VS_JOINT")
    if not 0 < dev_cost <= INDEPENDENT_CAP:
        fails.append("INDEPENDENT_COST_PROJECTION_GATE")
    return {"passed": not fails, "failures": fails}


async def run_phase(plan, phase_index, case_ids, cases, budget_file):
    name = PHASES[phase_index]
    band = "dev" if phase_index < 2 else "independent"
    attempt_log = plan.output / f"{name}-attempts.jsonl"

    def record_attempt(event):
        with attempt_log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def adapter(budget, *, reply_guard):
        return OvernightE3BailianAdapter(budget, reply_guard=reply_guard, on_attempt=record_attempt)

    run = await source._run_phase(
        name, case_ids, repetitions=2, output_root=plan.output,
        limit_cny=DEV_CAP if phase_index < 2 else INDEPENDENT_CAP,
        guard_factory=customer_reply_guard_v2, guard_version=GUARD_V2_VERSION,
        adapter_factory=adapter, budget_path=budget_file,
        budget_experiment_id=f"wave5-saga-v2-{band}",
        structured_support=True, saga_cancel=True, saga_v2=True,
    )
    status = await source._read_run_status(UUID(run["run_id"]))
    if status["status"] != "SUCCEEDED":
        raise RuntimeError(f"{name}: {status['status']} ({status['failure_code']})")
    rows = await source._read_run_detail(
        name, source._by_key(cases), cases, output_root=plan.output, saga_cancel=True, saga_v2=True
    )
    expected = {(case_id, repetition) for case_id in case_ids for repetition in range(2)}
    if len(rows) != len(expected) or {source._key(row) for row in rows} != expected:
        raise ValueError("Incomplete Saga trial denominator")
    source._write(plan.output / f"{name}-detail.json", rows)
    return rows


async def run(plan):
    ready = await source._preflight(plan)
    if ready["status"] != "READY":
        return ready
    cases = source._load_cases()
    source._verify_frozen(cases)
    ids = {
        split: [case["case_id"] for case in cases if case["split"] == split]
        for split in ("dev", "independent")
    }
    pilot = source.pilot_case_ids()
    if any(len(set(cases)) != 60 for cases in ids.values()) or (
        len(set(pilot)) != 10 or not set(pilot) <= set(ids["dev"])
    ):
        raise ValueError("Frozen Saga cohort is incomplete")
    baseline = file_rows(source.EVID / "p1_04_detail_rows.json")
    joint = file_rows(source.EVID / "runtime_guard_state_detail.json")["rows"]
    delayed_trials = file_rows(source.EVID / "compensating_action_trials.json")["phases"]
    delayed = [row for phase in delayed_trials for row in phase["trials"] if row["split"] == "dev"]
    verify_baselines(ids, baseline, joint, delayed)
    v1_phases = file_rows(source.EVID / "saga_cancel_trials.json")["phases"]
    wave4 = [row for phase in v1_phases for row in phase["trials"] if row["split"] == "dev"]
    expected_keys = {(case_id, rep) for case_id in ids["dev"] for rep in range(2)}
    if (
        {source._key(row) for row in wave4} != expected_keys
        or len(wave4) != len(expected_keys)
        or source._stats(wave4)["pass"] != 88
    ):
        raise ValueError("Wave 4 Saga comparator has changed")
    t4 = [case["case_id"] for case in cases if case["split"] == "dev"
          and case["template_family"] == "T4"]
    if len(set(t4)) != 8:
        raise ValueError("Unexpected frozen T4 denominator")
    plan.output.mkdir(parents=True)
    paths = {split: plan.output / f"{split}-budget.sqlite3" for split in ids}
    summary = {
        "status": "RUNNING", "independent": {"status": "NOT_RUN"},
        "model": "deepseek-v4.1-flash-1214", "temperature": 0,
        "enable_thinking": False, "max_tokens": 2048,
        "dev_budget_cap_cny": str(DEV_CAP),
        "independent_budget_cap_cny": str(INDEPENDENT_CAP),
        "candidate": "saga-v2",
    }
    summary_path = plan.output / "summary.json"
    source._write(summary_path, summary)
    try:
        dev_pilot = await run_phase(plan, 0, pilot, cases, paths["dev"])
        summary["pilot"] = pilot_projection(source._budget(paths["dev"]), DEV_CAP)
        if not summary["pilot"]["passed"]:
            summary["status"] = "BLOCKED_PILOT_COST"
            return summary
        source._write(summary_path, summary)
        dev = dev_pilot + await run_phase(
            plan, 1, [case for case in ids["dev"] if case not in pilot], cases, paths["dev"]
        )
        overlap = set(t4)
        t4_comparison = prior.comparison(
            [row for row in dev if row["case_id"] in overlap], t4, delayed
        )
        joint_comparison = prior.comparison(dev, ids["dev"], joint)
        summary["dev"] = {
            "vs_v1": prior.comparison(dev, ids["dev"], baseline),
            "vs_joint": joint_comparison,
            "vs_delayed": prior.comparison(dev, ids["dev"], delayed),
            "vs_wave4_saga": prior.comparison(dev, ids["dev"], wave4),
            "t4_vs_delayed": t4_comparison,
            "oracle_diagnostics": oracle_diagnostics(dev),
        }
        gate = dev_gate(
            joint_comparison, Decimal(source._budget(paths["dev"])["occupied_cny"])
        )
        summary.update(status="DEV_COMPLETE", dev_gate=gate)
        source._write(summary_path, summary)
        if not gate["passed"]:
            return summary
        ind = ids["independent"]
        pilot_ids = independent_pilot(cases)
        first = await run_phase(plan, 2, pilot_ids, cases, paths["independent"])
        projection = pilot_projection(source._budget(paths["independent"]), INDEPENDENT_CAP)
        summary["independent"] = {
            "status": "BLOCKED_PILOT_COST", "pilot": projection,
        }
        source._write(summary_path, summary)
        if projection["passed"]:
            remaining_ids = [case_id for case_id in ind if case_id not in pilot_ids]
            remaining = await run_phase(plan, 3, remaining_ids, cases, paths["independent"])
            summary["independent"].update(
                status="SUCCEEDED", vs_v1=prior.comparison(first + remaining, ind, baseline),
                oracle_diagnostics=oracle_diagnostics(first + remaining),
            )
            summary["status"] = "SUCCEEDED"
        return summary
    except Exception as exc:
        summary["status"] = "BLOCKED"
        summary["error"] = type(exc).__name__
        if paths["independent"].exists():
            summary["independent"]["status"] = "BLOCKED"
        (plan.output / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        return summary
    finally:
        summary["budget"] = {split: source._budget(path) for split, path in paths.items()}
        source._write(summary_path, summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preflight", "run"))
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    plan = prior.AttemptPlan(output=args.output, phases=PHASES)
    inner = source._preflight(plan) if args.mode == "preflight" else run(plan)
    result = asyncio.run(inner)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"].startswith("BLOCKED"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
