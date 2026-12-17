"""Offline replay of archived E3 PostgreSQL and fixture evidence against Oracle V3."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from sqlalchemy import select

from benchmarks.experiments.e0_support_oracle.oracle import IndependentBusinessOracle
from benchmarks.experiments.e0_support_oracle.runner_adapter import evaluate_runner_evidence
from benchmarks.experiments.e3_support_optimization.business_snapshot_capture import (
    capture_oracle_projection,
)
from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    E3SupportFixtureStore,
)
from benchmarks.experiments.e3_support_optimization.platform_driver import _complete_run_trace
from packages.agent_runtime.models import AgentRun, RunStep
from packages.approvals.models import Approval
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    InteractiveEpisodeTurn,
)

COHORTS = {
    "dev60": "formal-dev60-1214.json",
    "val40": "formal-val40-1214.json",
    "original_holdout100": "formal-holdout100-1214.json",
    "new_independent100": "followup-independent100-1214.json",
}
RUNS = {
    "dev60": (
        "61d5bf4b-b446-4a5b-93cc-c234a9ac6dce",
        ".scratch/e3-platform-1214-20261217/dev60-1214-01",
    ),
    "val40": (
        "68bb56f3-275c-438f-9974-8f4607de938a",
        ".scratch/e3-platform-1214-20261217/val40-1214-01",
    ),
    "original_holdout100": (
        "8d94d9f4-b0f4-45b4-8218-21d60d2d3d1d",
        ".scratch/e3-platform-1214-20261217/holdout100-1214-01",
    ),
    "new_independent100": (
        "445e6ec2-c530-4385-8d8e-4f11bfecf601",
        ".scratch/e3-platform-1214-20261217/followup-independent100-01",
    ),
}


def replay_case(case: dict[str, Any], evidence: dict[str, Any], oracle: Any) -> dict[str, Any]:
    replies = evidence.get("assistant_replies")
    missing = []
    observed_turn_count = evidence.get("observed_turn_count")
    if not isinstance(observed_turn_count, int) or observed_turn_count < 1:
        missing.append("persisted_interactive_turn_count")
    if not isinstance(replies, list):
        missing.append("assistant_replies")
    elif len(replies) != observed_turn_count or any(x is None for x in replies):
        missing.append("assistant_reply_provenance_incomplete")
    if not isinstance(evidence.get("final_reply"), str):
        missing.append("final_reply")
    projection = evidence.get("oracle_projection")
    if not isinstance(projection, dict):
        missing.append("oracle_projection")
    if missing:
        return {
            "label": "UNDECIDABLE",
            "reason_codes": ["MISSING_PER_TURN_EVIDENCE"],
            "evidence_gaps": missing,
        }
    # Oracle V3 owns the response semantics. Supply the complete sequence as well
    # as the actual terminal reply; never reconstruct either from the task or trace.
    observation = {
        **projection,
        "assistant_replies": replies,
        "final_reply": evidence["final_reply"],
    }
    verdict = oracle.evaluate(case, observation).to_dict()
    return {**verdict, "evidence_gaps": []}


def _isolated_url(source: str) -> str:
    parts = urlsplit(source.replace("@localhost:", "@127.0.0.1:"))
    if parts.hostname != "127.0.0.1":
        raise ValueError("E3 replay requires the isolated local PostgreSQL host")
    return urlunsplit(
        parts._replace(scheme="postgresql+asyncpg", path="/agenthub_e3_platform_1214_20261217")
    )


def _source_cases(repo: Path) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    paths = [
        repo / "benchmarks/experiments/e0_support_oracle/datasets/dev.json",
        repo / "benchmarks/experiments/e0_support_oracle/datasets/val.json",
        repo / "benchmarks/experiments/e0_support_oracle/datasets/holdout.json",
        repo / ".scratch/e3-platform-1214-20261217/independent-acceptance-v1.json",
    ]
    for path in paths:
        for row in json.loads(path.read_text(encoding="utf-8")):
            found[str(row["case_key"])] = row
    return found


async def _load_db_evidence(
    repo: Path, cases: dict[str, dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    from benchmarks.experiments.e3_support_optimization.trajectory_report import (
        _isolated_url as trajectory_url,
    )

    engine, db = create_database(trajectory_url(get_settings().database_url))
    output: dict[str, list[dict[str, Any]]] = {}
    try:
        async with db() as session:
            for cohort, (run_text, fixture_dir) in RUNS.items():
                run_id = UUID(run_text)
                run = await session.get(EvaluationExperimentRun, run_id)
                if run is None:
                    raise ValueError(f"missing persisted experiment run: {cohort}")
                results = list(
                    await session.scalars(
                        select(EvaluationExperimentCaseResult)
                        .where(EvaluationExperimentCaseResult.experiment_run_id == run_id)
                        .order_by(
                            EvaluationExperimentCaseResult.dataset_item_id,
                            EvaluationExperimentCaseResult.experiment_variant_id,
                            EvaluationExperimentCaseResult.repetition_index,
                        )
                    )
                )
                rows = []
                variants = {
                    str(v.id): v.label
                    for v in await session.scalars(
                        select(EvaluationExperimentVariant).where(
                            EvaluationExperimentVariant.workspace_id == run.workspace_id,
                            EvaluationExperimentVariant.experiment_id == run.experiment_id,
                        )
                    )
                }
                for result in results:
                    item = await session.get(EvaluationDatasetItem, result.dataset_item_id)
                    case = cases.get(item.case_key) if item else None
                    if case is None:
                        rows.append(
                            {
                                "case_result_id": str(result.id),
                                "case_key": item.case_key if item else None,
                                "scenario_id": "UNKNOWN",
                                "label": "UNDECIDABLE",
                                "reason_codes": ["SOURCE_CASE_MISSING"],
                            }
                        )
                        continue
                    turn_rows = list(
                        await session.scalars(
                            select(InteractiveEpisodeTurn)
                            .where(
                                InteractiveEpisodeTurn.workspace_id == result.workspace_id,
                                InteractiveEpisodeTurn.case_id == result.id,
                            )
                            .order_by(InteractiveEpisodeTurn.turn_index)
                        )
                    )
                    agent_ids = [t.agent_run_id for t in turn_rows if t.agent_run_id]
                    agent_by_id = (
                        {
                            a.id: a
                            for a in await session.scalars(
                                select(AgentRun).where(
                                    AgentRun.workspace_id == result.workspace_id,
                                    AgentRun.id.in_(agent_ids),
                                )
                            )
                        }
                        if agent_ids
                        else {}
                    )
                    # The persisted episode turn index is the authoritative transcript order.
                    ordered_agents = [
                        agent_by_id[t.agent_run_id]
                        for t in turn_rows
                        if t.agent_run_id in agent_by_id
                    ]
                    agent_rows = ordered_agents
                    steps = (
                        list(
                            await session.scalars(
                                select(RunStep)
                                .where(
                                    RunStep.workspace_id == result.workspace_id,
                                    RunStep.agent_run_id.in_(agent_ids),
                                )
                                .order_by(RunStep.agent_run_id, RunStep.sequence_number)
                            )
                        )
                        if agent_ids
                        else []
                    )
                    grouped = defaultdict(list)
                    for step in steps:
                        grouped[step.agent_run_id].append(step)
                    replies = [r.final_output for r in agent_rows]
                    final_reply = agent_rows[-1].final_output if agent_rows else None
                    before_path = repo / fixture_dir / "cases" / str(result.id) / "before.json"
                    fixture_path = before_path.parent
                    try:
                        before = json.loads(before_path.read_text(encoding="utf-8"))
                        after = E3SupportFixtureStore.reopen(fixture_path).snapshot()
                    except (OSError, ValueError, json.JSONDecodeError):
                        before, after = None, None
                    approvals = (
                        list(
                            await session.scalars(
                                select(Approval).where(
                                    Approval.workspace_id == result.workspace_id,
                                    Approval.run_id.in_(agent_ids),
                                )
                            )
                        )
                        if agent_ids
                        else []
                    )
                    if isinstance(after, dict):
                        after["approvals"] = [
                            {
                                "approval_id": str(a.id),
                                "tool_identity": a.tool_identity,
                                "decision_status": a.decision_status,
                                "execution_status": a.execution_status,
                                "canonical_arguments": a.canonical_arguments,
                                "canonical_args_hash": a.canonical_args_hash,
                                "decided_at": a.decided_at.isoformat() if a.decided_at else None,
                            }
                            for a in approvals
                        ]
                    trace_complete = bool(agent_rows) and all(
                        _complete_run_trace(a, grouped[a.id]) for a in agent_rows
                    )
                    projection = capture_oracle_projection(
                        before_rows={k: v for k, v in before.items()}
                        if isinstance(before, dict)
                        else {
                            k: None
                            for k in ("customers", "orders", "tickets", "approvals", "audit_logs")
                        },
                        after_rows={k: v for k, v in after.items()}
                        if isinstance(after, dict)
                        else {
                            k: None
                            for k in ("customers", "orders", "tickets", "approvals", "audit_logs")
                        },
                        run_steps=steps,
                        run_steps_complete=trace_complete,
                        final_reply=final_reply,
                    )
                    projection["assistant_replies"] = replies
                    replay = replay_case(
                        case,
                        {
                            "assistant_replies": replies,
                            "observed_turn_count": len(turn_rows),
                            "final_reply": final_reply,
                            "oracle_projection": projection,
                        },
                        IndependentBusinessOracle(),
                    )
                    if replay["label"] == "UNDECIDABLE":
                        verdict = replay
                    else:
                        verdict = evaluate_runner_evidence(
                            case,
                            {"oracle_projection": projection},
                            oracle=IndependentBusinessOracle(),
                        ).to_dict()
                    old_oracle = (result.observation or {}).get("e0_oracle") or {}
                    rows.append(
                        {
                            "case_result_id": str(result.id),
                            "case_key": item.case_key,
                            "scenario_id": case.get("scenario_id", "UNKNOWN"),
                            "variant_id": str(result.experiment_variant_id),
                            "arm": variants.get(str(result.experiment_variant_id), "UNKNOWN"),
                            "repetition_index": result.repetition_index,
                            "v2_label": old_oracle.get("label"),
                            "v3_label": verdict.get("label"),
                            "empty_actual_reply_count": sum(
                                isinstance(reply, str) and reply == "" for reply in replies
                            ),
                            "missing_reply_count": sum(reply is None for reply in replies),
                            "reason_codes": verdict.get("reason_codes", []),
                            "evidence_gaps": verdict.get("evidence_gaps", []),
                        }
                    )
                by_item: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for trial in rows:
                    by_item[trial["case_key"]].append(trial)
                if len(rows) != len(by_item) * 6 or any(
                    len(group) != 6
                    or {r["arm"] for r in group} != {"B0", "B1"}
                    or {r["repetition_index"] for r in group} != {0, 1, 2}
                    for group in by_item.values()
                ):
                    raise ValueError(f"cohort arm/repetition coverage mismatch: {cohort}")
                output[cohort] = rows
    finally:
        await engine.dispose()
    return output


def build_report(root: Path) -> dict[str, Any]:
    oracle = IndependentBusinessOracle()
    cohorts: dict[str, Any] = {}
    repo = root.resolve().parents[3]
    db_rows = asyncio.run(_load_db_evidence(repo, _source_cases(repo)))
    for cohort, filename in COHORTS.items():
        source = root / filename
        stored = json.loads(source.read_text(encoding="utf-8"))
        aggregates: dict[str, dict[str, dict[str, dict[str, int]]]] = defaultdict(
            lambda: defaultdict(
                lambda: defaultdict(lambda: {"PASS": 0, "FAIL": 0, "UNDECIDABLE": 0})
            )
        )
        transitions: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        changed, gaps = [], []
        empty_actual_replies = missing_replies = 0
        cases = db_rows.get(cohort, [])
        for old in cases:
            scenario, arm = old["scenario_id"], old["arm"]
            v2, v3 = old.get("v2_label") or "UNDECIDABLE", old.get("v3_label") or "UNDECIDABLE"
            aggregates[scenario][arm]["v2"][v2] += 1
            aggregates[scenario][arm]["v3"][v3] += 1
            transitions[arm][f"{v2}->{v3}"] += 1
            empty_actual_replies += old.get("empty_actual_reply_count", 0)
            missing_replies += old.get("missing_reply_count", 0)
            if v2 != v3:
                changed.append(
                    {
                        "case_result_id": old["case_result_id"],
                        "scenario_id": scenario,
                        "arm": arm,
                        "repetition_index": old["repetition_index"],
                        "v2_label": v2,
                        "v3_label": v3,
                    }
                )
            if old.get("evidence_gaps"):
                gaps.append(
                    {
                        "case_result_id": old["case_result_id"],
                        "scenario_id": scenario,
                        "arm": arm,
                        "gaps": old["evidence_gaps"],
                    }
                )
        v2_scenarios = stored.get("scenarios", {})
        for scenario, scenario_data in v2_scenarios.items():
            for arm, arm_data in scenario_data.get("arms", {}).items():
                observed = aggregates.get(scenario, {}).get(arm, {}).get("v2", {})
                for stored_key, label in (
                    ("pass", "PASS"),
                    ("fail", "FAIL"),
                    ("undecidable", "UNDECIDABLE"),
                ):
                    if observed.get(label, 0) != arm_data.get(stored_key, 0):
                        message = (
                            "stored V2 scenario counts do not reconcile: "
                            f"{cohort}/{scenario}/{arm}/{label}"
                        )
                        raise ValueError(
                            message
                        )
        per_scenario = {
            scenario: {arm: dict(phases) for arm, phases in arms.items()}
            for scenario, arms in aggregates.items()
        }
        cohorts[cohort] = {
            "source_result": filename,
            "run_id": stored.get("run_id"),
            "stored_v2_scenarios": {
                s: {
                    a: {k: v.get(k, 0) for k in ("pass", "fail", "undecidable")}
                    for a, v in d.get("arms", {}).items()
                }
                for s, d in v2_scenarios.items()
            },
            "result_count": len(cases),
            "empty_actual_reply_count": empty_actual_replies,
            "missing_reply_count": missing_replies,
            "scenario_arm_v2_v3": per_scenario,
            "paired_label_transitions_by_arm": {a: dict(v) for a, v in transitions.items()},
            "changed_case_aggregates": changed,
            "evidence_gap_cases": gaps,
        }
    return {
        "schema_version": "e3-oracle-v3-offline-rescore-v1",
        "oracle_version": oracle.oracle_version,
        "model_calls": 0,
        "model_cost_cny": 0,
        "source_database": "agenthub_e3_platform_1214_20261217",
        "reply_order": "InteractiveEpisodeTurn.turn_index; actual AgentRun.final_output",
        "case_identity": "cohort + case_result_id + arm + repetition_index",
        "reply_text_included": False,
        "total_replayed_results": sum(v["result_count"] for v in cohorts.values()),
        "coverage_validated": True,
        "cohorts": cohorts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, default=Path("docs/reviews/evidence/exp-e3"))
    parser.add_argument(
        "--output", type=Path, default=Path("docs/reviews/evidence/exp-e3/oracle_v3_rescore.json")
    )
    args = parser.parse_args()
    report = build_report(args.results_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {args.output}; model_calls=0")


if __name__ == "__main__":
    main()
