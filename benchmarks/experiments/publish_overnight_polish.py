"""Publish compact third-round evidence from persisted scores and attempt ledgers."""

from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

from benchmarks.experiments.e3_support_optimization import compensating_action_run as support
from benchmarks.experiments.e3_support_optimization.p1_04_task3_run import (
    _read_budget_sqlite,
    _summarize_budget,
)
from benchmarks.experiments.e4_rag_e2e import p1_06_iterative_retrieval as rag

EVIDENCE = rag.e45.ROOT / "docs" / "reviews" / "evidence"
ROUND_KEY = "overnight_3_20261218"
JOB_ROOT = rag.OUTPUT.parent


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def read_lines(path: Path):
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ] if path.exists() else []


def write_json_atomic(path: Path, payload) -> None:
    """Replace one evidence file atomically after its complete payload is ready."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def require_finished_sources() -> None:
    """Never project a live/partial job into durable review evidence."""
    native_replay = read_json(EVIDENCE / "exp-e15" / "native_v21_blind_replay.json")
    if not native_replay or native_replay.get("status") not in {
        "COMPLETE", "COMPLETE_WITH_UNKNOWN"
    }:
        raise RuntimeError("native v2.1 offline replay is missing or incomplete")
    if native_replay.get("model_calls") != 0:
        raise RuntimeError("native v2.1 offline replay is not zero-call evidence")

    for job_name, output in (("support-job", support.OUTPUT), ("e46-job", rag.OUTPUT)):
        status = read_json(JOB_ROOT / job_name / "status.json")
        if status and status.get("state") not in {
            "completed", "failed", "timed_out", "failed_to_start"
        }:
            raise RuntimeError(f"{job_name} is still active")
        if not status and output.exists():
            raise RuntimeError(f"{job_name} has output without a terminal supervisor record")


def closed_summary(output, job_name, **fallback):
    status = read_json(JOB_ROOT / job_name / "status.json")
    summary = read_json(output / "summary.json")
    if not summary or summary.get("status") == "RUNNING":
        summary = {**fallback, **(summary or {}), "status": "BLOCKED" if status else "NOT_RUN"}
        for cohort in summary.get("cohorts", {}).values():
            if cohort["status"] == "RUNNING":
                cohort["status"] = "BLOCKED"
    return {**summary, "job_exit_code": status.get("exit_code") if status else None}


def budget_row(*, phase, status, usage, source):
    return {
        "phase": phase, "status": status, "source": source,
        "physical_calls": usage.get("attempts", usage.get("reserved_attempts", 0)),
        "prompt_tokens": usage.get("prompt_tokens", sum(
            group["input_tokens"] for group in usage.get("by_state", {}).values()
        )),
        "completion_tokens": usage.get("completion_tokens", sum(
            group["output_tokens"] for group in usage.get("by_state", {}).values()
        )),
        "settled_usage_cost_cny": str(
            usage.get("settled_usage_cost_cny", usage.get("actual_cny")) or "0"
        ),
        "locked_unconfirmed_cost_cny": str(
            usage.get("locked_unconfirmed_cost_cny", usage.get("unsettled_held_cny")) or "0"
        ),
        "occupied_cny": str(usage.get("occupied_cny") or "0"),
    }


def export_support():
    run = support.OUTPUT
    summary = closed_summary(run, "support-job", independent={"status": "NOT_RUN"})
    phases = []
    statuses = []
    for ledger, names in (
        ("dev-budget.sqlite3", support.PHASES[:2]),
        ("ind-budget.sqlite3", support.PHASES[2:]),
    ):
        usage = _read_budget_sqlite(run / ledger)
        if usage.get("read_error"):
            raise ValueError(f"cannot reconcile support ledger {ledger}")
        pending = {row["id"]: row for row in usage.get("attempts", [])}
        for name in names:
            metadata = read_json(run / name / "run.json")
            details = read_json(run / f"{name}-detail.json") or []
            attempt_events = read_lines(run / f"{name}-attempts.jsonl")
            if not (metadata or details or attempt_events):
                continue
            identifiers = {row["attempt_identity"] for row in attempt_events}
            attempts = [pending.pop(key) for key in identifiers if key in pending]
            budget = _summarize_budget({**usage, "attempts": attempts})
            row = budget_row(
                phase=name, status="SUCCEEDED" if details else "BLOCKED", usage=budget,
                source="exp-e35/compensating_action_summary.json",
            )
            row["run_id"] = metadata.get("run_id") if metadata else None
            phases.append(row)
            statuses.append({
                "phase": name, "run": metadata, "trials": details,
                "attempt_event_classes": Counter(
                    event["classification"] for event in attempt_events
                ),
            })
        if pending:
            phases.append(budget_row(
                phase=f"unattributed-{ledger}", status="UNKNOWN",
                usage=_summarize_budget({**usage, "attempts": list(pending.values())}),
                source="exp-e35/compensating_action_summary.json",
            ))
    write_json_atomic(EVIDENCE / "exp-e35" / "compensating_action_summary.json", {
        **summary,
        "phase_ledger": phases,
    })
    write_json_atomic(EVIDENCE / "exp-e35" / "compensating_action_trials.json", {
        "phases": statuses,
    })
    return phases


def export_rag():
    summary = closed_summary(
        rag.OUTPUT, "e46-job", cohorts={cohort: {"status": "NOT_RUN"} for cohort in rag.COHORTS}
    )
    phases = []
    ledger = rag.OUTPUT / "ledger.jsonl"
    if ledger.exists():
        summary["budget"] = rag.budget_totals(ledger)
    for cohort in rag.COHORTS:
        rows = read_lines(rag.OUTPUT / f"{cohort}-scores.jsonl")
        if rows:
            summary["cohorts"][cohort].update(rag.summarize(rows))
            write_json_atomic(EVIDENCE / "exp-e46" / f"{cohort}_scores.json", {
                "run_id": summary["run_id"], "cohort": cohort, "rows": rows,
            })
        usage = summary.get("budget", {}).get("by_cohort", {}).get(cohort)
        if usage and usage["reserved_attempts"]:
            phases.append(budget_row(
                phase=cohort, status=summary["cohorts"][cohort]["status"],
                usage=usage, source="exp-e46/summary.json",
            ))
    write_json_atomic(EVIDENCE / "exp-e46" / "summary.json", summary)
    return phases


def main():
    require_finished_sources()
    support_rows = export_support()
    rag_rows = export_rag()
    phases = [
        budget_row(
            phase="native_v21_offline_replay", status="COMPLETE", usage={},
            source="exp-e15/native_v21_blind_replay.json",
        ),
        *support_rows, *rag_rows,
    ]
    totals = {
        key: sum(row[key] for row in phases)
        for key in ("physical_calls", "prompt_tokens", "completion_tokens")
    }
    for key in ("settled_usage_cost_cny", "locked_unconfirmed_cost_cny", "occupied_cny"):
        totals[key] = format(sum((Decimal(row[key]) for row in phases), Decimal()), ".6f")
    path = EVIDENCE / "exp-master-budget-ledger.json"
    book = read_json(path)
    book[ROUND_KEY] = {
        "model": "deepseek-v4.1-flash-1214", "temperature": 0, "enable_thinking": False,
        "hard_cap_cny": "25", "soft_alert_cny": "20", "stop_new_dispatch_cny": "22",
        "phases": phases, "totals": totals,
        "remaining_cny": format(Decimal(25) - Decimal(totals["occupied_cny"]), ".6f"),
    }
    write_json_atomic(path, book)
    print(json.dumps(book[ROUND_KEY], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
