"""Build sanitized Wave 4 ledger entries from terminal local run artifacts."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from decimal import Decimal

from benchmarks.experiments import publish_overnight_polish as prior
from benchmarks.experiments.e3_support_optimization import saga_cancel_run as saga
from benchmarks.experiments.e3_support_optimization.p1_04_task3_run import (
    _read_budget_sqlite,
    _summarize_budget,
)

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
    link = "exp-e35/saga_cancel_summary.json"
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
    prior.write_json_atomic(EVIDENCE / "exp-e35/saga_cancel_trials.json", {"phases": case_evidence})
    prior.write_json_atomic(
        EVIDENCE / "exp-e35/saga_cancel_billing.json",
        {"cost_unit": "micro-CNY", "attempts": attempt_evidence},
    )
    return ledger_rows


def export_meter_attempts(ledger_path, destination, phase_for_key):
    """Reconcile every physical attempt and publish only identifying and billing metadata."""
    events = prior.read_lines(ledger_path)
    reservations = {}
    outcomes = {}
    for event in events:
        event_type = event["event"]
        if event_type not in {"reserve", "settle", "locked_no_retry"}:
            raise ValueError(f"Unexpected meter event: {event_type}")
        target = reservations if event_type == "reserve" else outcomes
        if event["key"] in target:
            raise ValueError(f"Duplicate meter event: {event['key']}")
        target[event["key"]] = event
    if outcomes.keys() - reservations.keys():
        raise ValueError("Billing outcome has no matching reservation")

    by_phase = defaultdict(list)
    attempts = []
    for key, reservation in reservations.items():
        logical_key = reservation["logical_key"]
        outcome = outcomes.get(key, {})
        state = outcome.get("event", "pending")
        phase = phase_for_key(logical_key)
        settled = state == "settle"
        row = {
            "attempt_key": key,
            "logical_key": logical_key,
            "attempt": reservation.get("attempt"),
            "phase": phase,
            "state": state,
            "status": outcome.get("status"),
            "prompt_tokens": outcome["input_tokens"] if settled else None,
            "completion_tokens": outcome["output_tokens"] if settled else None,
            "latency_ms": outcome.get("latency_ms"),
            "finish_reason": outcome.get("finish_reason"),
            "cost_cny": outcome["cost_cny"] if outcome else reservation["amount"],
        }
        attempts.append(row)
        by_phase[phase].append(row)

    rows = []
    for phase, phase_attempts in by_phase.items():
        settled = [row for row in phase_attempts if row["state"] == "settle"]
        actual = sum((Decimal(row["cost_cny"]) for row in settled), Decimal())
        locked = sum((
            Decimal(row["cost_cny"]) for row in phase_attempts if row["state"] != "settle"
        ), Decimal())
        rows.append(prior.budget_row(
            phase=phase,
            status="COMPLETE_WITH_UNKNOWN" if locked else "RECONCILED",
            usage={
                "attempts": len(phase_attempts),
                "prompt_tokens": sum(row["prompt_tokens"] for row in settled),
                "completion_tokens": sum(row["completion_tokens"] for row in settled),
                "settled_usage_cost_cny": actual,
                "locked_unconfirmed_cost_cny": locked,
                "occupied_cny": actual + locked,
            },
            source=destination,
        ))
    prior.write_json_atomic(EVIDENCE / destination, {"phases": rows, "attempts": attempts})
    return rows


def export_r6_billing(run_directory, scope):
    def phase_for_key(key):
        _, cohort, query_id, _, _ = key.split("/")
        if cohort not in ("historical_diagnosis", "fresh_confirmation"):
            raise ValueError(f"Unknown R6 meter cohort: {cohort}")
        if query_id not in scope[cohort]["query_ids"]:
            raise ValueError("R6 billing attempt is outside the frozen cohort")
        stage = "pilot" if query_id in scope[cohort]["pilot_query_ids"] else "rest"
        return f"r6-{cohort}-{stage}"

    return export_meter_attempts(
        run_directory / "ledger.jsonl", "exp-e47/billing.json", phase_for_key
    )


def export_r6(run_directory):
    from benchmarks.experiments.e4_rag_e2e import p1_07_control as control
    from benchmarks.experiments.e4_rag_e2e import p1_07_report_export

    summary = terminal_summary("r6-job", run_directory)
    scope = prior.read_json(run_directory / "frozen_scope.json")
    if scope is None:
        scope = prior.read_json(control.DEFAULT_SCOPE)
    if scope is not None:
        prior.write_json_atomic(EVIDENCE / "exp-e47/scope.json", scope)
    if "status" not in summary:
        return []
    if summary["status"] == "SUCCEEDED":
        p1_07_report_export.export_r6_evidence(
            run_directory,
            pool_path=p1_07_report_export.DEFAULT_POOL,
            evidence_directory=EVIDENCE / "exp-e47",
            report_path=p1_07_report_export.REPORT,
        )
        billing = export_r6_billing(run_directory, scope)
        corrected = prior.read_json(EVIDENCE / "exp-e47/summary.json")
        prior.write_json_atomic(
            EVIDENCE / "exp-e47/summary.json", {**corrected, "phase_ledger": billing}
        )
        return billing
    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        rows = prior.read_lines(run_directory / f"trials-{cohort}.jsonl")
        if rows:
            prior.write_json_atomic(EVIDENCE / f"exp-e47/{cohort}_trials.json", {
                "rows": [control.content_free_trial(row) for row in rows],
            })
    billing = export_r6_billing(run_directory, scope) if scope is not None else []
    prior.write_json_atomic(EVIDENCE / "exp-e47/summary.json", {
        **summary, "phase_ledger": billing,
    })
    return billing


def export_hybrid_billing(run_directory, scope):
    pilot = set(scope["pilot_request_ids"])

    def phase_for_key(key):
        parts = key.split("/")
        if parts[:2] != ["p1-08", "interactive-v3"] or len(parts) != 6:
            raise ValueError("Unexpected Hybrid meter key")
        return "hybrid-pilot" if parts[-2] in pilot else "hybrid-replay-rest"

    return export_meter_attempts(
        run_directory / "p1meter_events.jsonl", "exp-e16/billing.json", phase_for_key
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
    book["wave4_20261218"] = {
        "baseline": "1c79dfa", "model": "deepseek-v4.1-flash-1214",
        "temperature": 0, "enable_thinking": False,
        "total_cap_cny": "25", "soft_alert_cny": "20", "stop_new_dispatch_cny": "22",
        "pricing_basis": "provider-reported prompt/completion usage at 2/8 CNY per million",
        "tasks": statuses, "phases": segments, "totals": totals,
        "remaining_cny": str(25 - occupied),
    }
    prior.write_json_atomic(path, book)
    return totals


def export_hybrid(run_directory):
    summary = terminal_summary("hybrid-job", run_directory)
    scope = prior.read_json(run_directory / "frozen_request_scope.json")
    if scope is not None:
        prior.write_json_atomic(EVIDENCE / "exp-e16/frozen_request_scope.json", scope)
    if "status" not in summary:
        return []
    if (
        summary["status"] == "DISPATCHED" and summary["job_exit_code"] == 0
        and summary["evaluated_sample_count"] == summary["replay_sample_count"]
        and summary["completed_logical_requests"] == summary["eligible_request_count"]
    ):
        summary["runner_status"] = summary["status"]
        summary["status"] = "SUCCEEDED"
    for key in ("prediction_file", "ledger_path"):
        summary.pop(key, None)
    scores = prior.read_lines(run_directory / "predictions_content_free.jsonl")
    if scores:
        eligible = set(scope["all_request_ids"])
        for row in scores:
            row["runner_model_eligible"] = row.get("model_eligible")
            row["model_eligible"] = row["case_result_id"] in eligible
        if sum(row["model_eligible"] for row in scores) != len(eligible):
            raise ValueError("Hybrid projection did not cover frozen eligible cases")
        prior.write_json_atomic(EVIDENCE / "exp-e16/trials.json", {"rows": scores})
    if (run_directory / "p1meter_events.jsonl").is_file():
        billing = export_hybrid_billing(run_directory, scope)
    else:
        billing = []
    prior.write_json_atomic(
        EVIDENCE / "exp-e16/native_v3_blind_replay.json",
        {**summary, "phase_ledger": billing},
    )
    return billing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("saga", "r6", "hybrid", "closeout"))
    parser.add_argument("--saga-status", default="NOT_RUN")
    parser.add_argument("--r6-status", default="NOT_RUN")
    parser.add_argument("--hybrid-status", default="NOT_RUN")
    args = parser.parse_args()
    if args.task in {"saga", "closeout"}:
        saga_rows = export_saga()
    if args.task in {"r6", "closeout"}:
        r6_rows = export_r6(ROOT.parent / "wave4-task2/r6-run")
    if args.task in {"hybrid", "closeout"}:
        hybrid_rows = export_hybrid(ROOT.parent / "exp-e16-hybrid-v3-20261218-review3")
    if args.task == "closeout":
        update_master(
            saga_rows + r6_rows + hybrid_rows,
            {"saga": args.saga_status, "r6": args.r6_status, "hybrid": args.hybrid_status},
        )


if __name__ == "__main__":
    main()
