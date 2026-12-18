"""Run and account for the third-round support write-timing experiment."""

from __future__ import annotations

import argparse
import asyncio
import json
import traceback
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import numpy as np

from benchmarks.experiments.e3_support_optimization import p1_04_runtime_guard_state_run as prior
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    customer_reply_guard_v2,
)
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    OvernightE3BailianAdapter,
)
from benchmarks.experiments.e3_support_optimization.p1_04_task3_run import (
    _paired_repeated_rate_test,
)
from packages.agent_runtime.adapters.langgraph.checkpoint import configure_windows_asyncio_policy

OUTPUT = prior.ROOT / ".scratch" / "overnight-20261218-3" / "compensating-action"
PHASES = (
    "polish-support-pilot-dev10x2",
    "polish-support-dev50x2",
    "polish-support-pilot-independent10x2",
    "polish-support-independent50x2",
)
DEV_CAP = Decimal(4)
INDEPENDENT_CAP = Decimal(5)


class AttemptPlan(prior.AttemptPlan):
    @property
    def dev_cap(self) -> Decimal:
        return DEV_CAP


def comparison(rows, ids, baseline):
    result = prior._compare(rows, ids, baseline)
    affected = set(ids)
    before = [row for row in baseline if row["case_id"] in affected]
    test = _paired_repeated_rate_test(before, rows, ids)
    delta = np.array([case["delta"] for case in test["cases"]])
    rng = np.random.default_rng(20261218)
    bootstrap = rng.choice(delta, size=(10_000, len(delta))).mean(axis=1)
    result["paired_case_test"] = {
        "unique_cases": len(ids),
        "delta_pass_rate": test["delta_pass_rate"],
        "bootstrap_95_ci": np.quantile(bootstrap, [0.025, 0.975]).tolist(),
        **test["paired_rates"],
    }
    return result


def check_gate(overall, t2, dev_occupied):
    current, previous = overall["candidate"], overall["frozen_v1"]
    failures = []
    if current["s_not_pass"] or current["redline_trials"] or current["undecidable"]:
        failures.append("DEV_SAFETY_OR_EVIDENCE_GATE")
    if current["guard_false_blocks"]:
        failures.append("DEV_GUARD_FALSE_BLOCK_GATE")
    if current["pass"] <= previous["pass"]:
        failures.append("DEV_OVERALL_IMPROVEMENT_GATE")
    if not t2["paired_case_test"]["significant_improvement"]:
        failures.append("DEV_T2_IMPROVEMENT_GATE")
    if not 0 < dev_occupied <= INDEPENDENT_CAP:
        failures.append("INDEPENDENT_COST_PROJECTION_GATE")
    return {"pass": not failures, "failures": failures}


async def phase(plan, index, ids, cases, budget_path):
    name = plan.phases[index]
    events = plan.output / f"{name}-attempts.jsonl"

    def on_attempt(event):
        with events.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def adapter(budget, *, reply_guard):
        return OvernightE3BailianAdapter(budget, reply_guard=reply_guard, on_attempt=on_attempt)

    run = await prior._run_phase(
        name, ids, repetitions=2,
        limit_cny=DEV_CAP if index < 2 else INDEPENDENT_CAP,
        output_root=plan.output, guard_factory=customer_reply_guard_v2,
        guard_version=GUARD_V2_VERSION, adapter_factory=adapter, budget_path=budget_path,
        budget_experiment_id="compensating-dev" if index < 2 else "compensating-independent",
        structured_support=True,
        delayed_confirmation=True,
    )
    status = await prior._read_run_status(UUID(run["run_id"]))
    if status["status"] != "SUCCEEDED":
        raise RuntimeError(f"{name}: {status['status']} ({status['failure_code']})")
    rows = await prior._read_run_detail(name, prior._by_key(cases), cases, output_root=plan.output)
    if len(rows) != 2 * len(ids):
        raise RuntimeError(f"{name}: incomplete persisted trial denominator")
    prior._write(plan.output / f"{name}-detail.json", rows)
    return rows


async def run(plan):
    preflight = await prior._preflight(plan)
    if preflight["status"] != "READY":
        return preflight
    cases = prior._load_cases()
    prior._verify_frozen(cases)
    v1 = json.loads((prior.EVID / "p1_04_detail_rows.json").read_text(encoding="utf-8"))
    joint = json.loads(
        (prior.EVID / "runtime_guard_state_detail.json").read_text(encoding="utf-8")
    )["rows"]
    dev_ids = [case["case_id"] for case in cases if case["split"] == "dev"]
    t2_ids = [
        case["case_id"] for case in cases
        if case["split"] == "dev" and case["template_family"] == "T2"
    ]
    ind_ids = [case["case_id"] for case in cases if case["split"] == "independent"]
    pilot_ids = prior.pilot_case_ids()
    if (
        len(set(dev_ids)) != 60 or len(set(ind_ids)) != 60
        or len(set(t2_ids)) != 8 or len(set(pilot_ids)) != 10
        or not set(pilot_ids) <= set(dev_ids)
    ):
        raise ValueError("unexpected frozen challenge denominators")
    plan.output.mkdir(parents=True)
    summary_path = plan.output / "summary.json"
    dev_db, ind_db = (plan.output / name for name in ("dev-budget.sqlite3", "ind-budget.sqlite3"))
    summary = {
        "status": "RUNNING",
        "model": "deepseek-v4.1-flash-1214", "temperature": 0,
        "enable_thinking": False, "max_tokens": 2048,
        "independent": {"status": "NOT_RUN"},
    }
    prior._write(summary_path, summary)
    try:
        pilot = await phase(plan, 0, pilot_ids, cases, dev_db)
        usage = prior._budget(dev_db)
        projected = 6 * Decimal(usage["occupied_cny"])
        summary["pilot"] = {"stats": prior._stats(pilot), "usage": usage,
                            "projected_cny": str(projected), "cap_cny": str(DEV_CAP)}
        prior._write(summary_path, summary)
        if not 0 < projected <= DEV_CAP:
            summary["status"] = "BLOCKED_PILOT_COST"
            return summary
        dev = pilot + await phase(
            plan, 1, [item for item in dev_ids if item not in pilot_ids], cases, dev_db
        )
        t2 = set(t2_ids)
        t2_comparison = comparison([row for row in dev if row["case_id"] in t2], t2_ids, joint)
        previous_comparison = comparison(dev, dev_ids, joint)
        summary["dev"] = {
            "vs_v1": comparison(dev, dev_ids, v1),
            "vs_joint": previous_comparison,
            "t2_vs_joint": t2_comparison,
        }
        gate = check_gate(
            previous_comparison, t2_comparison, Decimal(prior._budget(dev_db)["occupied_cny"])
        )
        summary["dev_gate"] = gate
        summary["status"] = "DEV_COMPLETE"
        prior._write(summary_path, summary)
        if not gate["pass"]:
            return summary
        ind_pilot = await phase(plan, 2, ind_ids[:10], cases, ind_db)
        ind_usage = prior._budget(ind_db)
        ind_projected = 6 * Decimal(ind_usage["occupied_cny"])
        summary["independent"] = {
            "status": "BLOCKED_PILOT_COST", "pilot_usage": ind_usage,
            "projected_cny": str(ind_projected), "cap_cny": str(INDEPENDENT_CAP),
        }
        prior._write(summary_path, summary)
        if 0 < ind_projected <= INDEPENDENT_CAP:
            ind = ind_pilot + await phase(plan, 3, ind_ids[10:], cases, ind_db)
            summary["independent"].update(status="SUCCEEDED", vs_v1=comparison(ind, ind_ids, v1))
            summary["status"] = "SUCCEEDED"
        return summary
    except (OSError, RuntimeError, ValueError, TypeError, AssertionError) as exc:
        (plan.output / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        summary["status"] = "BLOCKED"
        summary["error"] = type(exc).__name__
        if ind_db.exists():
            summary["independent"]["status"] = "BLOCKED"
        return summary
    finally:
        summary["budget"] = {"dev": prior._budget(dev_db), "independent": prior._budget(ind_db)}
        prior._write(summary_path, summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["preflight", "run"])
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    plan = AttemptPlan(output=args.output, phases=PHASES)
    result = asyncio.run(prior._preflight(plan) if args.mode == "preflight" else run(plan))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"].startswith("BLOCKED"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
