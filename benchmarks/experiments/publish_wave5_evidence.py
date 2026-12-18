"""Build sanitized Wave 5 ledger entries from terminal local run artifacts."""

from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal

from benchmarks.experiments import publish_overnight_polish as prior
from benchmarks.experiments.e3_support_optimization import saga_v2_run as saga
from benchmarks.experiments.e3_support_optimization.p1_04_task3_run import (
    _read_budget_sqlite,
    _summarize_budget,
)
from benchmarks.experiments.publish_wave4_evidence import export_meter_attempts

ROOT = saga.OUTPUT.parent
EVIDENCE = prior.EVIDENCE


def terminal_summary(job_name, run_directory):
    job = prior.read_json(ROOT / job_name / "status.json")
    if job and job.get("state") not in {"completed", "failed", "timed_out", "failed_to_start"}:
        raise ValueError(f"{job_name} is active")
    if job is None and any(
        (run_directory / name).is_file()
        for name in ("ledger.jsonl", "p1meter_events.jsonl", "dev-budget.sqlite3")
    ):
        raise ValueError(f"{job_name} has unbound metering files")
    summary = prior.read_json(run_directory / "summary.json") or {}
    if job is not None and summary.get("status") in {None, "RUNNING"}:
        summary["status"] = "BLOCKED"
    return {**summary, "job_exit_code": job.get("exit_code") if job else None}


def saga_trial_metadata(trial):
    state = trial.get("structured_support")
    if not state or "created_tickets" not in state:
        return trial
    return {
        **trial,
        "structured_support": {
            **state,
            "created_tickets": [
                {"ticket_ref": row["ticket_ref"], "status": row["status"]}
                for row in state["created_tickets"]
            ],
        },
    }


def export_saga():
    summary = terminal_summary("saga-job", saga.OUTPUT)
    if "status" not in summary:
        return []
    case_evidence = []
    ledger_rows = []
    attempt_evidence = []
    link = "exp-e35/saga_v2_summary.json"
    for band, phases in (
        ("dev", saga.PHASES[:2]),
        ("independent", saga.PHASES[2:]),
    ):
        state = _read_budget_sqlite(saga.OUTPUT / f"{band}-budget.sqlite3")
        if state.get("read_error"):
            raise ValueError(f"Saga quota reconciliation unavailable for {band}")
        unmatched = {row["id"]: row for row in state.get("attempts", ())}
        for phase in phases:
            run = prior.read_json(saga.OUTPUT / phase / "run.json")
            trials = prior.read_json(saga.OUTPUT / f"{phase}-detail.json") or []
            attempts = prior.read_lines(saga.OUTPUT / f"{phase}-attempts.jsonl")
            if not (run or trials or attempts):
                continue
            events = {event["attempt_identity"]: event for event in attempts}
            phase_attempts = [unmatched.pop(attempt) for attempt in events if attempt in unmatched]
            for attempt in phase_attempts:
                attempt_evidence.append({
                    "phase": phase, **attempt, **events[attempt["id"]],
                })
            usage = _summarize_budget({**state, "attempts": phase_attempts})
            ledger_rows.append(prior.budget_row(
                phase=phase, status="SUCCEEDED" if trials else "BLOCKED",
                usage=usage, source=link,
            ))
            case_evidence.append({
                "phase": phase, "run": run,
                "trials": [saga_trial_metadata(trial) for trial in trials],
                "event_classes": dict(Counter(event["classification"] for event in attempts)),
            })
        if unmatched:
            phase = f"saga-{band}-unattributed"
            attempt_evidence.extend({"phase": phase, **row} for row in unmatched.values())
            ledger_rows.append(prior.budget_row(
                phase=phase,
                status="UNKNOWN", source=link,
                usage=_summarize_budget({**state, "attempts": list(unmatched.values())}),
            ))
    summary["phase_ledger"] = ledger_rows
    prior.write_json_atomic(EVIDENCE / link, summary)
    prior.write_json_atomic(EVIDENCE / "exp-e35/saga_v2_trials.json", {"phases": case_evidence})
    prior.write_json_atomic(
        EVIDENCE / "exp-e35/saga_v2_billing.json",
        {"cost_unit": "micro-CNY", "attempts": attempt_evidence},
    )
    return ledger_rows



def export_hybrid():
    job = prior.read_json(ROOT / "hybrid-job/status.json")
    if not job or job.get("state") not in {"completed", "failed", "timed_out"}:
        raise ValueError("Hybrid durable job is not terminal")
    scope = prior.read_json(EVIDENCE / "exp-e16/v31_frozen_request_scope.json")
    pilot = set(scope["pilot_case_ids"])
    known = set(scope["frozen_case_result_ids"])

    def phase_for_key(key):
        prefix, version, digest, case_id, _ = key.split("/")
        if (prefix, version, digest) != (
            "p1-09", "interactive-v3.1", scope["scope_sha256"][:12],
        ) or case_id not in known:
            raise ValueError("Hybrid request out of scope")
        return "hybrid-v31-pilot" if case_id in pilot else "hybrid-v31-rest"

    return export_meter_attempts(
        ROOT.parent / "wave5-task2-v31-runtime/p1meter_events.jsonl",
        "exp-e16/v31_billing.json",
        phase_for_key,
    )


def update_master(segments, statuses):
    path = EVIDENCE / "exp-master-budget-ledger.json"
    book = prior.read_json(path)
    totals = {
        key: sum(row[key] for row in segments)
        for key in ("physical_calls", "prompt_tokens", "completion_tokens")
    }
    for key in ("settled_usage_cost_cny", "locked_unconfirmed_cost_cny", "occupied_cny"):
        totals[key] = str(sum((Decimal(row[key]) for row in segments), Decimal()))
    occupied = Decimal(totals["occupied_cny"])
    book["wave5_20261218"] = {
        "baseline": "385814b", "model": "deepseek-v4.1-flash-1214",
        "temperature": 0, "enable_thinking": False,
        "total_cap_cny": "20", "soft_alert_cny": "16", "stop_new_dispatch_cny": "18",
        "pricing_basis": "provider-reported prompt/completion usage at 2/8 CNY per million",
        "tasks": statuses, "phases": segments, "totals": totals,
        "remaining_cny": str(20 - occupied),
    }
    prior.write_json_atomic(path, book)
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("saga", "closeout"))
    args = parser.parse_args()
    saga_rows = export_saga()
    if args.task == "closeout":
        hybrid_rows = export_hybrid()
        hybrid = prior.read_json(EVIDENCE / "exp-e16/v31_summary.json")
        saga_summary = prior.read_json(EVIDENCE / "exp-e35/saga_v2_summary.json")
        update_master(saga_rows + hybrid_rows, {
            "saga_v2": saga_summary["status"],
            "saga_v2_independent": saga_summary["independent"]["status"],
            "hybrid_v31": hybrid["status"],
            "e48": "BLOCKED_FIXED_CONTEXT_NOT_PERSISTED",
            "langgraph": "PG_RESTORE_PASSED",
        })


if __name__ == "__main__":
    main()
