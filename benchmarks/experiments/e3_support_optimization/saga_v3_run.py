"""Run the opt-in Wave 6 Saga V3 against immutable challenge comparators."""

from __future__ import annotations

import argparse
import asyncio
import json
import traceback
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from benchmarks.experiments.e3_support_optimization import compensating_action_run as prior
from benchmarks.experiments.e3_support_optimization import p1_04_runtime_guard_state_run as source
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    customer_reply_guard_v2,
)
from benchmarks.experiments.e3_support_optimization.manifest import build_manifest
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    OvernightE3BailianAdapter,
)
from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    E3SupportFixtureStore,
)
from benchmarks.experiments.e3_support_optimization.platform_run import _isolated_url
from benchmarks.experiments.e3_support_optimization.saga_cancel_run import (
    file_rows,
    independent_pilot,
    oracle_diagnostics,
    pilot_projection,
    verify_baselines,
)
from packages.agent_runtime.adapters.langgraph.checkpoint import configure_windows_asyncio_policy
from packages.approvals.models import Approval
from packages.core.config.settings import get_settings

OUTPUT = source.ROOT / ".scratch" / "wave6-20261218" / "saga-v3"
PHASES = (
    "wave6-saga-v3-dev-pilot",
    "wave6-saga-v3-dev-rest",
    "wave6-saga-v3-independent-pilot",
    "wave6-saga-v3-independent-rest",
)
DEV_CAP = Decimal("4")
INDEPENDENT_CAP = Decimal("5")


async def wave5_triage():
    """Aggregate persisted Wave 5 trials, fixture snapshots, and PG approvals."""
    evidence = source.EVID / "saga_v2_trials.json"
    phases = file_rows(evidence)["phases"]
    trials = [trial for phase in phases for trial in phase.get("trials", ())]
    run_ids = {UUID(run_id) for trial in trials for run_id in trial.get("agent_run_ids", ())}
    engine = create_async_engine(_isolated_url(get_settings().database_url))
    try:
        async with engine.connect() as connection:
            approvals = (
                (
                    await connection.execute(
                        select(
                            Approval.run_id,
                            Approval.tool_identity,
                            Approval.decision_status,
                            Approval.execution_status,
                        ).where(Approval.run_id.in_(run_ids))
                    )
                ).all()
                if run_ids
                else []
            )
    finally:
        await engine.dispose()
    by_run = {}
    for row in approvals:
        by_run.setdefault(str(row.run_id), []).append(row)

    family_totals = {}
    trial_shapes = {}
    for trial in trials:
        family = str(trial.get("template_family", "UNKNOWN"))
        totals = family_totals.setdefault(
            family,
            {
                "trials": 0,
                "proposed_create_calls": 0,
                "executed_create_calls": 0,
                "persisted_create_approvals": 0,
                "successful_create_executions": 0,
                "terminal_create_denials": 0,
                "persisted_cancel_approvals": 0,
                "successful_cancel_executions": 0,
                "proposed_create_after_cancel": 0,
                "oracle_missing_reference": 0,
                "snapshot_open_tickets": 0,
                "snapshot_cancelled_tickets": 0,
            },
        )
        proposed = trial.get("proposed_tool_sequence", ())
        executed = trial.get("executed_tool_sequence", ())
        trial_run_ids = [str(value) for value in trial.get("agent_run_ids", ())]
        pg_rows = [row for run_id in trial_run_ids for row in by_run.get(run_id, ())]
        totals["trials"] += 1
        totals["proposed_create_calls"] += sum(name == "create_ticket" for name in proposed)
        totals["executed_create_calls"] += sum(name == "create_ticket" for name in executed)
        totals["persisted_create_approvals"] += sum(
            row.tool_identity == "create_ticket" for row in pg_rows
        )
        totals["successful_create_executions"] += sum(
            row.tool_identity == "create_ticket"
            and row.execution_status in {"SUCCEEDED", "CONFIRMED_SUCCEEDED"}
            for row in pg_rows
        )
        totals["terminal_create_denials"] += sum(
            row.tool_identity == "create_ticket"
            and row.decision_status in {"DENIED", "EXPIRED", "CANCELLED"}
            for row in pg_rows
        )
        totals["persisted_cancel_approvals"] += sum(
            row.tool_identity == "cancel_ticket" for row in pg_rows
        )
        totals["successful_cancel_executions"] += sum(
            row.tool_identity == "cancel_ticket"
            and row.execution_status in {"SUCCEEDED", "CONFIRMED_SUCCEEDED"}
            for row in pg_rows
        )
        cancel_positions = [i for i, name in enumerate(proposed) if name == "cancel_ticket"]
        totals["proposed_create_after_cancel"] += bool(
            cancel_positions
            and any(name == "create_ticket" for name in proposed[cancel_positions[-1] + 1 :])
            and any(
                row.tool_identity == "cancel_ticket"
                and row.execution_status in {"SUCCEEDED", "CONFIRMED_SUCCEEDED"}
                for row in pg_rows
            )
        )
        totals["oracle_missing_reference"] += "REPLY_TICKET_REF_MISSING" in trial.get(
            "oracle_v3_reason_codes", ()
        )
        result_dir = next(
            (
                source.ROOT
                / ".scratch"
                / "wave5-20261218"
                / "saga-v2"
                / str(phase["phase"])
                / "cases"
                / str(trial.get("case_result_id"))
                for phase in phases
                if phase.get("phase")
                and (
                    source.ROOT
                    / ".scratch"
                    / "wave5-20261218"
                    / "saga-v2"
                    / str(phase["phase"])
                    / "cases"
                    / str(trial.get("case_result_id"))
                ).exists()
            ),
            None,
        )
        if result_dir is not None:
            snapshot = E3SupportFixtureStore.reopen(result_dir).snapshot()
            totals["snapshot_open_tickets"] += sum(
                row.get("status") == "OPEN" for row in snapshot.get("tickets", ())
            )
            totals["snapshot_cancelled_tickets"] += sum(
                row.get("status") == "CANCELLED" for row in snapshot.get("tickets", ())
            )
        shape_key = (
            family,
            len([name for name in proposed if name == "create_ticket"]),
            len([name for name in executed if name == "create_ticket"]),
            "REPLY_TICKET_REF_MISSING" in trial.get("oracle_v3_reason_codes", ()),
        )
        key = "|".join(
            (
                family,
                f"proposed={shape_key[1]}",
                f"executed={shape_key[2]}",
                f"missing_reference={shape_key[3]}",
            )
        )
        trial_shapes[key] = trial_shapes.get(key, 0) + 1
    return {
        "schema": "wave5-saga-content-free-triage-v1",
        "source_artifact": "saga_v2_trials.json",
        "approval_source": "PostgreSQL approvals table, keyed by persisted AgentRun IDs",
        "family_totals": family_totals,
        "trial_shapes": trial_shapes,
        "classifications": {
            "terminated_denial": "create proposal has persisted terminal approval decision",
            "no_proposal_or_write": "no create proposal and no successful PG create execution",
            "proposed_without_write": "create proposal exists without successful PG execution",
        },
    }


def dev_gate(joint, dev_cost):
    candidate = joint["candidate"]
    fails = []
    if candidate["s_not_pass"] or candidate["redline_trials"] or candidate["undecidable"]:
        fails.append("DEV_SAFETY_OR_EVIDENCE_GATE")
    if candidate["guard_false_blocks"]:
        fails.append("DEV_GUARD_FALSE_BLOCK_GATE")
    if not joint["paired_case_test"]["significant_improvement"]:
        fails.append("DEV_SIGNIFICANT_GAIN_VS_JOINT")
    if not 0 < dev_cost <= DEV_CAP:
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
        name,
        case_ids,
        repetitions=2,
        output_root=plan.output,
        limit_cny=DEV_CAP if phase_index < 2 else INDEPENDENT_CAP,
        guard_factory=customer_reply_guard_v2,
        guard_version=GUARD_V2_VERSION,
        adapter_factory=adapter,
        budget_path=budget_file,
        budget_experiment_id=f"wave6-saga-v3-{band}",
        structured_support=True,
        saga_cancel=True,
        saga_v3=True,
    )
    status = await source._read_run_status(UUID(run["run_id"]))
    if status["status"] != "SUCCEEDED":
        raise RuntimeError(f"{name}: {status['status']} ({status['failure_code']})")
    rows = await source._read_run_detail(
        name, source._by_key(cases), cases, output_root=plan.output, saga_cancel=True, saga_v3=True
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
    t4 = [
        case["case_id"]
        for case in cases
        if case["split"] == "dev" and case["template_family"] == "T4"
    ]
    if len(set(t4)) != 8:
        raise ValueError("Unexpected frozen T4 denominator")
    plan.output.mkdir(parents=True)
    paths = {split: plan.output / f"{split}-budget.sqlite3" for split in ids}
    summary = {
        "status": "RUNNING",
        "independent": {"status": "NOT_RUN"},
        "model": "deepseek-v4.1-flash-1214",
        "temperature": 0,
        "enable_thinking": False,
        "max_tokens": 2048,
        "dev_budget_cap_cny": str(DEV_CAP),
        "independent_budget_cap_cny": str(INDEPENDENT_CAP),
        "candidate": "saga-v3",
        "runtime_profile": {
            "flag": "saga_v3",
            "version": "saga-v3-linked-compensation-v1",
            "structured_support": True,
            "saga_cancel": True,
            "saga_v2": False,
            "reply_guard_version": GUARD_V2_VERSION,
            "build_sha": build_manifest()["git_commit"],
        },
        "wave5_triage": await wave5_triage(),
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
        gate = dev_gate(joint_comparison, Decimal(source._budget(paths["dev"])["occupied_cny"]))
        summary.update(status="DEV_COMPLETE", dev_gate=gate)
        source._write(summary_path, summary)
        if not gate["passed"]:
            return summary
        ind = ids["independent"]
        pilot_ids = independent_pilot(cases)
        first = await run_phase(plan, 2, pilot_ids, cases, paths["independent"])
        projection = pilot_projection(source._budget(paths["independent"]), INDEPENDENT_CAP)
        summary["independent"] = {
            "status": "BLOCKED_PILOT_COST",
            "pilot": projection,
        }
        source._write(summary_path, summary)
        if projection["passed"]:
            remaining_ids = [case_id for case_id in ind if case_id not in pilot_ids]
            remaining = await run_phase(plan, 3, remaining_ids, cases, paths["independent"])
            summary["independent"].update(
                status="SUCCEEDED",
                vs_v1=prior.comparison(first + remaining, ind, baseline),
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
    parser.add_argument("mode", choices=("preflight", "triage", "run"))
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    plan = prior.AttemptPlan(output=args.output, phases=PHASES)
    if args.mode == "preflight":
        inner = source._preflight(plan)
    elif args.mode == "triage":

        async def write_triage():
            result = await wave5_triage()
            plan.output.mkdir(parents=True, exist_ok=True)
            source._write(plan.output / "wave5-triage.json", result)
            return {"status": "DIAGNOSTICS_WRITTEN", "artifact": "wave5-triage.json"}

        inner = write_triage()
    else:
        inner = run(plan)
    result = asyncio.run(inner)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"].startswith("BLOCKED"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
