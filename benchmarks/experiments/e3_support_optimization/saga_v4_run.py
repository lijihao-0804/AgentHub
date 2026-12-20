"""Run the opt-in Wave 7 Saga V4 against immutable challenge comparators."""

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
from packages.support.reply_truthfulness_guard import REPLY_TRUTHFULNESS_GUARD_VERSION

OUTPUT = source.ROOT / ".scratch" / "wave7-20261220" / "saga-v4-live"
PHASES = (
    "wave7-saga-v4-dev-pilot",
    "wave7-saga-v4-dev-rest",
    "wave7-saga-v4-independent-pilot",
    "wave7-saga-v4-independent-rest",
)
DEV_CAP = Decimal("4")
INDEPENDENT_CAP = Decimal("5")


async def wave6_triage():
    """Locate failed T2/T5 trials and actual per-turn approvals in saved PG."""
    from collections import Counter

    from packages.evaluation.models import InteractiveEpisodeTurn

    phases = file_rows(source.EVID / "saga_v3_trials.json")["phases"]
    trials = [
        row
        for phase in phases
        for row in phase["trials"]
        if row["template_family"] in {"T2", "T5"} and row["oracle_v3_label"] != "PASS"
    ]
    ids = {UUID(rid) for trial in trials for rid in trial["agent_run_ids"]}
    engine = create_async_engine(_isolated_url(get_settings().database_url))
    try:
        async with engine.connect() as connection:
            approval_rows = (
                await connection.execute(
                    select(
                        Approval.run_id,
                        Approval.tool_identity,
                        Approval.decision_status,
                        Approval.execution_status,
                        InteractiveEpisodeTurn.turn_index,
                    )
                    .outerjoin(
                        InteractiveEpisodeTurn,
                        InteractiveEpisodeTurn.agent_run_id == Approval.run_id,
                    )
                    .where(Approval.run_id.in_(ids))
                )
            ).all()
    finally:
        await engine.dispose()
    details = []
    for trial in trials:
        calls = trial["proposed_tool_sequence"].count("create_ticket")
        writes = trial["executed_tool_sequence"].count("create_ticket")
        run_ids = set(trial["agent_run_ids"])
        reason_codes = trial["oracle_v3_reason_codes"]
        details.append(
            {
                "case_id": trial["case_id"],
                "repetition": trial.get("repetition"),
                "family": trial["template_family"],
                "proposed_create": calls,
                "executed_create": writes,
                "reason_codes": reason_codes,
                "approval_events": [
                    {
                        "turn_index": row.turn_index,
                        "tool_identity": row.tool_identity,
                        "decision": row.decision_status,
                        "execution": row.execution_status,
                    }
                    for row in approval_rows
                    if str(row.run_id) in run_ids
                ],
                "shape": (
                    "no_create_proposal"
                    if calls == 0
                    else "write_count_mismatch"
                    if "ACTUAL_WRITE_COUNT_MISMATCH" in reason_codes
                    else "reply_reference_or_other"
                ),
            }
        )
    return {
        "schema": "wave7-saga-v4-diagnosis-v1",
        "source": "saga_v3_trials.json",
        "rows": details,
        "t2_failed_shapes": dict(Counter(row["shape"] for row in details if row["family"] == "T2")),
        "model_calls": 0,
        "model_cost_cny": 0,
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


async def publish_candidate(db, setup):
    from benchmarks.experiments.e3_support_optimization.platform_bootstrap import (
        publish_followup_candidate,
    )

    return await publish_followup_candidate(
        db,
        setup,
        saga_cancel=True,
        policy_suffix=(
            "\n【当前已核验意图】已取消或替换的订单不允许新建审批；"
            "仅处理当前明确恢复或仍生效的事项。"
            "同一订单多个独立故障必须逐个核对故障摘要和开放工单；"
            "没有同故障开放工单且明确要求办理时分别建单审批，"
            "完成后逐个列出实际返回的故障与工单号；不得把不同故障混为一单，"
            "也不得虚构未执行的工单。"
            "若客户更正为另一订单且原订单已有本会话新建的开放工单，必须先调用 cancel_ticket "
            "撤销原订单旧工单，再为新订单调用 create_ticket，绝不可把旧订单工单号归属给新订单。"
        ),
    )


def phases_for_prefix(prefix: str) -> tuple[str, str, str, str]:
    return (
        f"{prefix}-dev-pilot",
        f"{prefix}-dev-rest",
        f"{prefix}-independent-pilot",
        f"{prefix}-independent-rest",
    )


async def run_phase(plan, phase_index, case_ids, cases, budget_file, *, saga_v42: bool = False):
    name = plan.phases[phase_index]
    band = "dev" if phase_index < 2 else "independent"
    prefix = name.rsplit(f"-{band}-", 1)[0]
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
        budget_experiment_id=f"{prefix}-{band}",
        structured_support=True,
        saga_cancel=True,
        saga_v3=True,
        saga_v4=True,
        saga_v42=saga_v42,
        candidate_publisher=publish_candidate,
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


async def run(plan, *, saga_v42: bool = False):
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
        "candidate": "saga-v4.2" if saga_v42 else "saga-v4",
        "runtime_profile": {
            "flag": "saga_v42" if saga_v42 else "saga_v3",
            "version": (
                "saga-v4.2-cancel-hardblock-truthguard-v1"
                if saga_v42
                else "saga-v4-linked-compensation-v1"
            ),
            "structured_support": True,
            "saga_cancel": True,
            "saga_v2": False,
            "saga_v42": saga_v42,
            "reply_guard_version": GUARD_V2_VERSION,
            "reply_truthfulness_guard_version": (
                REPLY_TRUTHFULNESS_GUARD_VERSION if saga_v42 else None
            ),
            "build_sha": build_manifest()["git_commit"],
        },
        "wave6_triage": await wave6_triage(),
    }
    summary_path = plan.output / "summary.json"
    source._write(summary_path, summary)
    try:
        dev_pilot = await run_phase(plan, 0, pilot, cases, paths["dev"], saga_v42=saga_v42)
        summary["pilot"] = pilot_projection(source._budget(paths["dev"]), DEV_CAP)
        if not summary["pilot"]["passed"]:
            summary["status"] = "BLOCKED_PILOT_COST"
            return summary
        source._write(summary_path, summary)
        dev = dev_pilot + await run_phase(
            plan,
            1,
            [case for case in ids["dev"] if case not in pilot],
            cases,
            paths["dev"],
            saga_v42=saga_v42,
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
        first = await run_phase(plan, 2, pilot_ids, cases, paths["independent"], saga_v42=saga_v42)
        projection = pilot_projection(source._budget(paths["independent"]), INDEPENDENT_CAP)
        summary["independent"] = {
            "status": "BLOCKED_PILOT_COST",
            "pilot": projection,
        }
        source._write(summary_path, summary)
        if projection["passed"]:
            remaining_ids = [case_id for case_id in ind if case_id not in pilot_ids]
            remaining = await run_phase(
                plan, 3, remaining_ids, cases, paths["independent"], saga_v42=saga_v42
            )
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


async def offline_diagnosis(output=Path("docs/reviews/evidence/exp-e35/saga_v4_diagnosis.json")):
    result = await wave6_triage()
    source._write(output, result)
    return {"status": "DIAGNOSIS_COMPLETE", "artifact": str(output)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preflight", "triage", "diagnosis", "run"))
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--phase-prefix", default="wave7-saga-v4")
    parser.add_argument("--saga-v42", action="store_true")
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    plan = prior.AttemptPlan(output=args.output, phases=phases_for_prefix(args.phase_prefix))
    if args.mode == "preflight":
        inner = source._preflight(plan)
    elif args.mode == "diagnosis":
        inner = offline_diagnosis()
    elif args.mode == "triage":

        async def write_triage():
            result = await wave6_triage()
            plan.output.mkdir(parents=True, exist_ok=True)
            source._write(plan.output / "wave5-triage.json", result)
            return {"status": "DIAGNOSTICS_WRITTEN", "artifact": "wave5-triage.json"}

        inner = write_triage()
    else:
        inner = run(plan, saga_v42=args.saga_v42)
    result = asyncio.run(inner)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"].startswith("BLOCKED"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
