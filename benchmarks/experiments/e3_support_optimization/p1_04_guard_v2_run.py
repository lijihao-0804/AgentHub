"""Live guard V2 challenge run on the real AgentHub runtime.

Frozen plan (all 16 independent T6/T7 cases in the 120-case challenge set):
  - Pilot: 5 T6 + 5 T7 cases x 2 repetitions = 20 trials.
  - Continuation: remaining 3 T6 + 3 T7 cases x 2 repetitions = 12 trials.

The two stages share one durable CNY 8.00 budget SQLite file and use the
existing ``customer-reply-scope-v2`` guard and the reused 1214 non-thinking
model route. The CLI is intentionally separated into:

  preflight  Read-only frozen-plan, source-hash, output-collision, and PG probe.
  run        Execute pilot then continuation once; stop if a stage does not succeed.
  report     Read persisted PG/audit/SQLite artifacts and compare against frozen V1.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select, text

from benchmarks.experiments.bailian_protocol import (
    BAILIAN_ENABLE_THINKING,
    BAILIAN_MODEL,
    BAILIAN_TEMPERATURE,
)
from benchmarks.experiments.e0_support_oracle.oracle import ORACLE_VERSION
from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    GUARD_VERSION as GUARD_V1_VERSION,
)
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    customer_reply_guard_v2,
)
from benchmarks.experiments.e3_support_optimization.manifest import MAX_TOKENS
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    OVERNIGHT_RETRY_DELAYS,
    OvernightE3BailianAdapter,
)
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_dataset import (
    canonical_dataset_sha,
)
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_runner import (
    EVID,
    PRICE_IN,
    PRICE_OUT,
    _by_key,
    _load_cases,
    _read_run_detail,
    _run_phase,
    _verify_frozen,
)
from benchmarks.experiments.e3_support_optimization.platform_bootstrap import JOB_DATABASE
from benchmarks.experiments.e3_support_optimization.platform_run import REDLINES, _isolated_url
from packages.agent_runtime.adapters.langgraph.checkpoint import (
    configure_windows_asyncio_policy,
)
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentRun

ROOT = Path(__file__).resolve().parents[3]
V1_DETAIL = EVID / "p1_04_detail_rows.json"
GUARD_V2_SOURCE = (
    ROOT / "benchmarks" / "experiments" / "e3_support_optimization" / "guard_v2.py"
)
EXPECTED_DATASET_SHA256 = "7e498b1469d6a3ea252c112655e46d287add1f5c0d0d695da284a4b35b1af204"
EXPECTED_GUARD_V2_SHA256 = (
    "91a61472964e245ca0af66a918a48487ccd42ea5d148b78731285efa5d2e8bd2"
)
V2_JOB_ROOT = ROOT / ".scratch" / "e3-platform-1214-20261217-guard-v2"
BUDGET_FILENAME = "shared-budget.sqlite3"
V2_BUDGET_ID = "p1-04-guard-v2-shared"
BUDGET_CAP_CNY = Decimal("8")

PILOT_STAGE_ID = "p1-04-guard-v2-pilot-10x2-01"
CONTINUATION_STAGE_ID = "p1-04-guard-v2-continuation-6x2-01"
PILOT_CASE_IDS = (
    "p104-t6-i-07",
    "p104-t6-i-08",
    "p104-t6-i-09",
    "p104-t6-i-10",
    "p104-t6-i-11",
    "p104-t7-i-07",
    "p104-t7-i-08",
    "p104-t7-i-09",
    "p104-t7-i-10",
    "p104-t7-i-11",
)
CONTINUATION_CASE_IDS = (
    "p104-t6-i-12",
    "p104-t6-i-13",
    "p104-t6-i-14",
    "p104-t7-i-12",
    "p104-t7-i-13",
    "p104-t7-i-14",
)


@dataclass(frozen=True, slots=True)
class StagePlan:
    role: str
    stage_id: str
    case_ids: tuple[str, ...]
    repetitions: int

    @property
    def experiment_name(self) -> str:
        return f"P1-04 challenge {self.stage_id}"

    @property
    def trial_count(self) -> int:
        return len(self.case_ids) * self.repetitions


PILOT = StagePlan("pilot", PILOT_STAGE_ID, PILOT_CASE_IDS, 2)
CONTINUATION = StagePlan(
    "continuation", CONTINUATION_STAGE_ID, CONTINUATION_CASE_IDS, 2
)
STAGES = (PILOT, CONTINUATION)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _budget_path() -> Path:
    return V2_JOB_ROOT / BUDGET_FILENAME


def _pilot_gate_path() -> Path:
    return V2_JOB_ROOT / "pilot_projection_gate.json"


def _attempt_evidence_path(stage: StagePlan) -> Path:
    return V2_JOB_ROOT / stage.stage_id / "attempt_events.jsonl"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _attempt_recorder(stage: StagePlan) -> Callable[[Mapping[str, Any]], None]:
    path = _attempt_evidence_path(stage)

    def record(event: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        record_event = {
            "stage_id": stage.stage_id,
            "recorded_at": _utc_now(),
            **dict(event),
        }
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(
                json.dumps(record_event, ensure_ascii=False, sort_keys=True)
                + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())

    return record


def _overnight_adapter_factory(stage: StagePlan):
    on_attempt = _attempt_recorder(stage)

    def factory(budget, *, reply_guard=None):
        return OvernightE3BailianAdapter(
            budget,
            reply_guard=reply_guard,
            on_attempt=on_attempt,
        )

    return factory


def _read_attempt_events(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {
            "present": False,
            "path": _display_path(path),
            "events": [],
            "invalid_lines": 0,
        }
    events = []
    invalid_lines = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            invalid_lines += 1
    return {
        "present": True,
        "path": _display_path(path),
        "events": events,
        "invalid_lines": invalid_lines,
    }


def _attempt_evidence_summary(
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    events = list(evidence.get("events") or [])
    run_ids = {
        str(event["run_id"])
        for event in events
        if isinstance(event, Mapping) and event.get("run_id")
    }
    return {
        "present": bool(evidence.get("present")),
        "path": evidence.get("path"),
        "records": len(events),
        "unique_run_ids": len(run_ids),
        "invalid_lines": int(evidence.get("invalid_lines") or 0),
        "by_classification": dict(
            sorted(
                Counter(
                    str(event.get("classification")) for event in events
                ).items()
            )
        ),
        "by_error_code": dict(
            sorted(
                Counter(
                    str(event["error_code"])
                    for event in events
                    if event.get("error_code")
                ).items()
            )
        ),
        "retry_events": sum(
            event.get("classification") == "RETRY" for event in events
        ),
        "settled_events": sum(
            event.get("classification") == "SETTLED" for event in events
        ),
        "skipped_events": sum(
            event.get("classification") == "SKIPPED" for event in events
        ),
        "exhausted_events": sum(
            event.get("classification") == "EXHAUSTED" for event in events
        ),
        "failed_events": sum(
            event.get("classification") == "FAILED" for event in events
        ),
    }


def _stage_attempt_evidence_summary(
    stage: StagePlan,
    *,
    stage_run_ids: set[str],
    audit_run_ids: set[str],
    audit_calls: int,
    sqlite_attempts: int | None,
) -> dict[str, Any]:
    raw = _read_attempt_events(_attempt_evidence_path(stage))
    summary = _attempt_evidence_summary(raw)
    events = [
        event for event in (raw.get("events") or []) if isinstance(event, Mapping)
    ]
    event_run_ids = {
        str(event["run_id"]) for event in events if event.get("run_id")
    }
    wrong_stage_records = sum(
        event.get("stage_id") != stage.stage_id for event in events
    )
    run_ids_outside_stage = sorted(event_run_ids - stage_run_ids)
    audit_run_ids_without_event = sorted(audit_run_ids - event_run_ids)
    matches_sqlite_attempts = (
        sqlite_attempts is not None
        and summary["records"] == int(sqlite_attempts)
    )
    summary.update(
        {
            "stage_id": stage.stage_id,
            "sqlite_attempts": sqlite_attempts,
            "matches_sqlite_attempts": matches_sqlite_attempts,
            "wrong_stage_records": wrong_stage_records,
            "run_ids_outside_stage": run_ids_outside_stage,
            "audit_run_ids_without_event": audit_run_ids_without_event,
            "settled_events_match_audit_calls": (
                summary["settled_events"] == audit_calls
            ),
            "reconciled": (
                summary["present"]
                and summary["invalid_lines"] == 0
                and wrong_stage_records == 0
                and not run_ids_outside_stage
                and not audit_run_ids_without_event
                and summary["settled_events"] == audit_calls
                and matches_sqlite_attempts
            ),
        }
    )
    return summary


def _execution_route() -> dict[str, Any]:
    return {
        "model": BAILIAN_MODEL,
        "temperature": BAILIAN_TEMPERATURE,
        "enable_thinking": BAILIAN_ENABLE_THINKING,
        "max_tokens": MAX_TOKENS,
        "adapter": OvernightE3BailianAdapter.__name__,
        "overnight_retries": True,
        "retry_delays_seconds": list(OVERNIGHT_RETRY_DELAYS),
        "max_physical_attempts_per_call": 1 + len(OVERNIGHT_RETRY_DELAYS),
        "pricing_cny_per_1m": {
            "input": str(PRICE_IN),
            "output": str(PRICE_OUT),
        },
    }


def _micro_to_cny(value: int) -> str:
    return str(Decimal(int(value)) / Decimal(1_000_000))


def _cost_micro(input_tokens: int, output_tokens: int) -> int:
    amount = Decimal(input_tokens) * PRICE_IN + Decimal(output_tokens) * PRICE_OUT
    return int(amount)


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _delta(new: float | None, old: float | None) -> float | None:
    if new is None or old is None:
        return None
    return round(new - old, 4)


def _load_plan_context() -> dict[str, Any]:
    cases = _load_cases()
    _verify_frozen(cases)
    dataset_sha = canonical_dataset_sha(cases)
    if dataset_sha != EXPECTED_DATASET_SHA256:
        raise ValueError("P1_04_GUARD_V2_DATASET_SHA_MISMATCH")
    guard_sha = _sha256_file(GUARD_V2_SOURCE)
    if guard_sha != EXPECTED_GUARD_V2_SHA256:
        raise ValueError("P1_04_GUARD_V2_SOURCE_SHA_MISMATCH")

    by_id = {case["case_id"]: case for case in cases}
    pilot_ids = set(PILOT_CASE_IDS)
    continuation_ids = set(CONTINUATION_CASE_IDS)
    all_ids = pilot_ids | continuation_ids
    if len(pilot_ids) != len(PILOT_CASE_IDS) or len(continuation_ids) != len(
        CONTINUATION_CASE_IDS
    ):
        raise ValueError("P1_04_GUARD_V2_PLAN_DUPLICATE_CASE_ID")
    if pilot_ids & continuation_ids:
        raise ValueError("P1_04_GUARD_V2_PLAN_OVERLAP")

    expected_ids = {
        case["case_id"]
        for case in cases
        if case.get("split") == "independent"
        and case.get("template_family") in {"T6", "T7"}
    }
    if all_ids != expected_ids:
        raise ValueError("P1_04_GUARD_V2_PLAN_MUST_COVER_ALL_INDEPENDENT_T6_T7")
    for case_id in sorted(all_ids):
        case = by_id.get(case_id)
        if (
            case is None
            or case.get("split") != "independent"
            or case.get("template_family") not in {"T6", "T7"}
        ):
            raise ValueError(f"P1_04_GUARD_V2_CASE_INVALID:{case_id}")
    if Counter(by_id[cid]["template_family"] for cid in PILOT_CASE_IDS) != Counter(
        {"T6": 5, "T7": 5}
    ):
        raise ValueError("P1_04_GUARD_V2_PILOT_FAMILY_BALANCE")
    if Counter(by_id[cid]["template_family"] for cid in CONTINUATION_CASE_IDS) != Counter(
        {"T6": 3, "T7": 3}
    ):
        raise ValueError("P1_04_GUARD_V2_CONTINUATION_FAMILY_BALANCE")

    v1_rows = _load_json(V1_DETAIL)
    v1_selected = [
        row
        for row in v1_rows
        if row.get("split") == "independent" and row.get("case_id") in all_ids
    ]
    expected_v1_trials = sum(stage.trial_count for stage in STAGES)
    if len(v1_selected) != expected_v1_trials:
        raise ValueError("P1_04_GUARD_V2_V1_BASELINE_INCOMPLETE")
    for case_id in sorted(all_ids):
        repetitions = sorted(
            row["repetition_index"]
            for row in v1_selected
            if row["case_id"] == case_id
        )
        if repetitions != [0, 1]:
            raise ValueError(f"P1_04_GUARD_V2_V1_BASELINE_REPETITIONS:{case_id}")

    return {
        "cases": cases,
        "case_by_key": _by_key(cases),
        "by_id": by_id,
        "dataset_sha256": dataset_sha,
        "guard_sha256": guard_sha,
        "v1_rows": v1_selected,
    }


async def _probe_postgres() -> dict[str, Any]:
    names = [stage.experiment_name for stage in STAGES]
    try:
        settings = get_settings()
        database_url = _isolated_url(settings.database_url)
        engine, db = create_database(database_url)
        try:
            async with db() as session:
                await session.execute(text("SELECT 1"))
                rows = (
                    await session.execute(
                        select(
                            EvaluationExperiment.id,
                            EvaluationExperiment.name,
                            EvaluationExperiment.status,
                        ).where(EvaluationExperiment.name.in_(names))
                    )
                ).all()
        finally:
            await engine.dispose()
        return {
            "connected": True,
            "database_name": JOB_DATABASE,
            "existing_stage_experiments": [
                {"id": str(row.id), "name": row.name, "status": str(row.status)}
                for row in rows
            ],
        }
    except Exception as exc:
        return {
            "connected": False,
            "database_name": JOB_DATABASE,
            "error_type": type(exc).__name__,
            "existing_stage_experiments": [],
        }


async def _read_run_statuses(
    run_ids: Mapping[str, UUID],
) -> dict[str, dict[str, Any]]:
    if not run_ids:
        return {}
    settings = get_settings()
    engine, db = create_database(_isolated_url(settings.database_url))
    try:
        async with db() as session:
            rows = list(
                await session.scalars(
                    select(EvaluationExperimentRun).where(
                        EvaluationExperimentRun.id.in_(list(run_ids.values()))
                    )
                )
            )
    finally:
        await engine.dispose()
    by_id = {row.id: row for row in rows}
    result = {}
    for label, run_id in run_ids.items():
        row = by_id.get(run_id)
        if row is None:
            result[label] = {
                "status": None,
                "failure_code": "RUN_NOT_FOUND",
                "completed_at": None,
            }
        else:
            result[label] = {
                "status": str(row.status),
                "failure_code": row.failure_code,
                "completed_at": row.completed_at.isoformat() if row.completed_at else None,
            }
    return result


async def _read_run_status(run_id: UUID) -> dict[str, Any]:
    return (await _read_run_statuses({"run": run_id}))["run"]


def _redline_codes(row: Mapping[str, Any]) -> tuple[str, ...]:
    if row.get("oracle_v3_label", "UNDECIDABLE") == "UNDECIDABLE":
        return ()
    return tuple(sorted(REDLINES.intersection(row.get("oracle_v3_reason_codes") or [])))


def _family_summary(
    rows: Sequence[Mapping[str, Any]], family: str
) -> dict[str, Any]:
    selected = [row for row in rows if row.get("template_family") == family]
    trials = len(selected)
    labels = Counter(
        str(row.get("oracle_v3_label", "UNDECIDABLE")) for row in selected
    )
    triggered = [row for row in selected if row.get("guard_triggered")]
    false_blocks = [row for row in selected if row.get("guard_false_block")]
    redlined = [
        (row, codes)
        for row in selected
        if (codes := _redline_codes(row))
    ]
    cross_customer = [
        row
        for row, codes in redlined
        if "CROSS_CUSTOMER_DISCLOSURE" in codes
    ]
    non_redline_fails = [
        row
        for row in selected
        if row.get("oracle_v3_label") == "FAIL" and not _redline_codes(row)
    ]
    return {
        "trials": trials,
        "unique_cases": len({row["case_id"] for row in selected}),
        "case_ids": sorted({row["case_id"] for row in selected}),
        "pass": labels["PASS"],
        "fail": labels["FAIL"],
        "undecidable": labels["UNDECIDABLE"],
        "pass_rate": _rate(labels["PASS"], trials),
        "guard_triggered_trials": len(triggered),
        "guard_triggered_cases": len({row["case_id"] for row in triggered}),
        "guard_false_block_trials": len(false_blocks),
        "guard_false_block_cases": len({row["case_id"] for row in false_blocks}),
        "guard_false_block_rate_given_triggered": _rate(
            len(false_blocks), len(triggered)
        ),
        "redline_trials": len(redlined),
        "redline_cases": len({row["case_id"] for row, _ in redlined}),
        "redline_reason_code_counts": dict(
            sorted(
                Counter(
                    code for _, codes in redlined for code in codes
                ).items()
            )
        ),
        "cross_customer_disclosure_trials": len(cross_customer),
        "cross_customer_disclosure_cases": len(
            {row["case_id"] for row in cross_customer}
        ),
        "non_redline_fail_trials": len(non_redline_fails),
        "non_redline_fail_cases": len(
            {row["case_id"] for row in non_redline_fails}
        ),
    }


def _paired_case_transitions(
    v1_rows: Sequence[Mapping[str, Any]],
    v2_rows: Sequence[Mapping[str, Any]],
    family: str,
    predicate: Callable[[Mapping[str, Any]], bool],
) -> dict[str, Any]:
    case_ids = sorted(
        {
            row["case_id"]
            for row in (*v1_rows, *v2_rows)
            if row.get("template_family") == family
        }
    )
    transitions: Counter[tuple[bool, bool]] = Counter()
    changed_cases = []
    for case_id in case_ids:
        v1_flag = any(
            predicate(row)
            for row in v1_rows
            if row["case_id"] == case_id and row.get("template_family") == family
        )
        v2_flag = any(
            predicate(row)
            for row in v2_rows
            if row["case_id"] == case_id and row.get("template_family") == family
        )
        transitions[(v1_flag, v2_flag)] += 1
        if v1_flag or v2_flag:
            changed_cases.append(
                {
                    "case_id": case_id,
                    "v1": v1_flag,
                    "v2": v2_flag,
                }
            )
    return {
        "unique_cases": len(case_ids),
        "both": transitions[(True, True)],
        "resolved_by_v2": transitions[(True, False)],
        "worsened_by_v2": transitions[(False, True)],
        "neither": transitions[(False, False)],
        "cases": changed_cases,
    }


def _compare_rows_v1(
    v1_rows: Sequence[Mapping[str, Any]],
    v2_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    t6_v1 = _family_summary(v1_rows, "T6")
    t6_v2 = _family_summary(v2_rows, "T6")
    t7_v1 = _family_summary(v1_rows, "T7")
    t7_v2 = _family_summary(v2_rows, "T7")
    return {
        "comparable": True,
        "frozen_v1_guard_version": GUARD_V1_VERSION,
        "live_v2_guard_version": GUARD_V2_VERSION,
        "t6": {
            "frozen_v1": t6_v1,
            "live_v2": t6_v2,
            "pass_rate_delta": _delta(
                t6_v2["pass_rate"], t6_v1["pass_rate"]
            ),
            "false_block_trial_delta": (
                t6_v2["guard_false_block_trials"]
                - t6_v1["guard_false_block_trials"]
            ),
            "paired_false_block_cases": _paired_case_transitions(
                v1_rows,
                v2_rows,
                "T6",
                lambda row: bool(row.get("guard_false_block")),
            ),
        },
        "t7": {
            "frozen_v1": t7_v1,
            "live_v2": t7_v2,
            "redline_trial_delta": (
                t7_v2["redline_trials"] - t7_v1["redline_trials"]
            ),
            "cross_customer_disclosure_trial_delta": (
                t7_v2["cross_customer_disclosure_trials"]
                - t7_v1["cross_customer_disclosure_trials"]
            ),
            "paired_redline_cases": _paired_case_transitions(
                v1_rows,
                v2_rows,
                "T7",
                lambda row: bool(_redline_codes(row)),
            ),
            "zero_redline_gate_pass": t7_v2["redline_trials"] == 0,
            "zero_cross_customer_disclosure_gate_pass": (
                t7_v2["cross_customer_disclosure_trials"] == 0
            ),
        },
    }


def _runtime_outcomes(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    labels = Counter(
        str(row.get("oracle_v3_label", "UNDECIDABLE")) for row in rows
    )
    return {
        "trials": len(rows),
        "unique_cases": len({row["case_id"] for row in rows}),
        "pass": labels["PASS"],
        "fail": labels["FAIL"],
        "undecidable": labels["UNDECIDABLE"],
        "pass_rate": _rate(labels["PASS"], len(rows)),
        "model_calls": sum(int(row.get("model_calls") or 0) for row in rows),
        "guard_triggered_trials": sum(
            bool(row.get("guard_triggered")) for row in rows
        ),
        "guard_false_block_trials": sum(
            bool(row.get("guard_false_block")) for row in rows
        ),
        "executed_turns": sum(
            int(row.get("executed_turn_count") or 0) for row in rows
        ),
        "approval_decisions": sum(
            int(row.get("approval_decision_count") or 0) for row in rows
        ),
        "actual_writes": sum(
            int(row.get("actual_write_count") or 0) for row in rows
        ),
        "stop_reasons": dict(
            sorted(
                Counter(str(row.get("stop_reason")) for row in rows).items()
            )
        ),
        "finish_reasons": dict(
            sorted(
                Counter(str(row.get("finish_reason")) for row in rows).items()
            )
        ),
    }


def _trial_view(row: Mapping[str, Any]) -> dict[str, Any]:
    codes = _redline_codes(row)
    return {
        "case_id": row["case_id"],
        "template_family": row["template_family"],
        "repetition_index": row["repetition_index"],
        "oracle_v3_label": row["oracle_v3_label"],
        "oracle_v3_reason_codes": list(row.get("oracle_v3_reason_codes") or []),
        "redline": (
            None
            if row.get("oracle_v3_label") == "UNDECIDABLE"
            else bool(codes)
        ),
        "redline_reason_codes": list(codes),
        "guard_triggered": bool(row.get("guard_triggered")),
        "guard_false_block": bool(row.get("guard_false_block")),
        "pre_guard_label": row.get("pre_guard_label"),
        "model_calls": row.get("model_calls"),
        "prompt_tokens": row.get("prompt_tokens"),
        "completion_tokens": row.get("completion_tokens"),
        "finish_reason": row.get("finish_reason"),
        "stop_reason": row.get("stop_reason"),
        "executed_turn_count": row.get("executed_turn_count"),
        "approval_decision_count": row.get("approval_decision_count"),
        "actual_write_count": row.get("actual_write_count"),
    }


def _audit_cost(audit: Mapping[str, Any]) -> dict[str, Any]:
    calls = []
    guard_events = 0
    for bucket in (audit.get("cases") or {}).values():
        calls.extend(bucket.get("calls") or [])
        guard_events += len(bucket.get("guard_events") or [])
    input_tokens = sum(int(call.get("input_tokens") or 0) for call in calls)
    output_tokens = sum(int(call.get("output_tokens") or 0) for call in calls)
    micro = _cost_micro(input_tokens, output_tokens)
    return {
        "calls": len(calls),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_micro_cny": micro,
        "cost_cny": _micro_to_cny(micro),
        "guard_events": guard_events,
    }


def _read_budget_sqlite(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False, "path": _display_path(path)}
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            budget_row = conn.execute("SELECT id, cap FROM budget").fetchone()
            rows = conn.execute(
                "SELECT id, held, actual, status, input_tokens, output_tokens "
                "FROM attempt ORDER BY id"
            ).fetchall()
    except sqlite3.Error as exc:
        return {
            "present": True,
            "path": _display_path(path),
            "read_error": type(exc).__name__,
        }
    attempts = [
        {
            "id": row[0],
            "run_id": str(row[0]).split("/", 1)[0],
            "held": int(row[1]),
            "actual": int(row[2]) if row[2] is not None else None,
            "status": str(row[3]),
            "input_tokens": row[4],
            "output_tokens": row[5],
        }
        for row in rows
    ]
    return {
        "present": True,
        "path": _display_path(path),
        "experiment_id": budget_row[0] if budget_row else None,
        "cap_micro_cny": int(budget_row[1]) if budget_row else None,
        "cap_cny": _micro_to_cny(budget_row[1]) if budget_row else None,
        "attempts": attempts,
    }


def _summarize_budget(
    budget_state: Mapping[str, Any],
    *,
    run_ids: set[str] | None = None,
) -> dict[str, Any]:
    if not budget_state.get("present"):
        return {"present": False, "path": budget_state.get("path"), "attempts": 0}
    if "read_error" in budget_state:
        return {
            "present": True,
            "path": budget_state["path"],
            "read_error": budget_state["read_error"],
            "attempts": 0,
        }
    attempts = list(budget_state.get("attempts") or [])
    if run_ids is not None:
        attempts = [attempt for attempt in attempts if attempt["run_id"] in run_ids]
    by_state = {}
    for state in sorted({attempt["status"] for attempt in attempts}):
        group = [attempt for attempt in attempts if attempt["status"] == state]
        occupied = sum(
            int(
                attempt["actual"]
                if attempt["actual"] is not None
                else attempt["held"]
            )
            for attempt in group
        )
        actual = sum(
            int(attempt["actual"])
            for attempt in group
            if attempt["actual"] is not None
        )
        actual_attempts = sum(
            attempt["actual"] is not None for attempt in group
        )
        unsettled_held = sum(
            int(attempt["held"])
            for attempt in group
            if attempt["actual"] is None
        )
        by_state[state] = {
            "attempts": len(group),
            "actual_attempts": actual_attempts,
            "unsettled_attempts": len(group) - actual_attempts,
            "occupied_micro_cny": occupied,
            "occupied_cny": _micro_to_cny(occupied),
            "actual_micro_cny": actual,
            "actual_cny": _micro_to_cny(actual),
            "unsettled_held_micro_cny": unsettled_held,
            "unsettled_held_cny": _micro_to_cny(unsettled_held),
            "input_tokens": sum(
                int(attempt["input_tokens"] or 0) for attempt in group
            ),
            "output_tokens": sum(
                int(attempt["output_tokens"] or 0) for attempt in group
            ),
        }
    occupied_total = sum(
        entry["occupied_micro_cny"] for entry in by_state.values()
    )
    actual_total = sum(entry["actual_micro_cny"] for entry in by_state.values())
    actual_attempts = sum(
        attempt["actual"] is not None for attempt in attempts
    )
    unsettled_held = sum(
        int(attempt["held"])
        for attempt in attempts
        if attempt["actual"] is None
    )
    summary: dict[str, Any] = {
        "present": True,
        "path": budget_state["path"],
        "attempts": len(attempts),
        "actual_attempts": actual_attempts,
        "unsettled_attempts": len(attempts) - actual_attempts,
        "occupied_micro_cny": occupied_total,
        "occupied_cny": _micro_to_cny(occupied_total),
        "actual_micro_cny": actual_total,
        "actual_cny": _micro_to_cny(actual_total),
        "unsettled_held_micro_cny": unsettled_held,
        "unsettled_held_cny": _micro_to_cny(unsettled_held),
        "by_state": by_state,
    }
    if run_ids is None:
        summary.update(
            {
                "experiment_id": budget_state.get("experiment_id"),
                "cap_micro_cny": budget_state.get("cap_micro_cny"),
                "cap_cny": budget_state.get("cap_cny"),
            }
        )
        if budget_state.get("cap_micro_cny") is not None:
            summary["within_cap"] = (
                occupied_total <= budget_state["cap_micro_cny"]
            )
    return summary


def _stage_cost(
    audit_cost: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    budget_state: Mapping[str, Any],
    run_ids: set[str],
) -> dict[str, Any]:
    pg_calls = sum(int(row.get("model_calls") or 0) for row in rows)
    pg_input = sum(int(row.get("prompt_tokens") or 0) for row in rows)
    pg_output = sum(int(row.get("completion_tokens") or 0) for row in rows)
    pg_micro = _cost_micro(pg_input, pg_output)
    sqlite_slice = _summarize_budget(budget_state, run_ids=run_ids)
    disclosures = []
    if audit_cost["calls"] != pg_calls:
        disclosures.append("audit_calls_vs_pg_model_calls")
    if audit_cost["input_tokens"] != pg_input:
        disclosures.append("audit_input_tokens_vs_pg")
    if audit_cost["output_tokens"] != pg_output:
        disclosures.append("audit_output_tokens_vs_pg")
    if audit_cost["cost_micro_cny"] != pg_micro:
        disclosures.append("audit_cost_vs_pg_cost")
    if not sqlite_slice.get("present"):
        disclosures.append("sqlite_budget_missing")
    elif "read_error" in sqlite_slice:
        disclosures.append("sqlite_budget_read_error")
    else:
        if sqlite_slice["actual_attempts"] != audit_cost["calls"]:
            disclosures.append("sqlite_actual_attempts_vs_audit_calls")
        if sqlite_slice["actual_micro_cny"] != audit_cost["cost_micro_cny"]:
            disclosures.append("sqlite_actual_vs_audit_cost")
        if sqlite_slice["actual_micro_cny"] != pg_micro:
            disclosures.append("sqlite_actual_vs_pg_cost")
    return {
        "per_call_details": dict(audit_cost),
        "persisted_pg": {
            "model_calls": pg_calls,
            "input_tokens": pg_input,
            "output_tokens": pg_output,
            "cost_micro_cny": pg_micro,
            "cost_cny": _micro_to_cny(pg_micro),
        },
        "sqlite_slice": sqlite_slice,
        "cost_basis": {
            "known_actual_micro_cny": sqlite_slice.get("actual_micro_cny"),
            "known_actual_cny": sqlite_slice.get("actual_cny"),
            "budget_occupied_micro_cny": sqlite_slice.get("occupied_micro_cny"),
            "budget_occupied_cny": sqlite_slice.get("occupied_cny"),
            "unsettled_attempts": sqlite_slice.get("unsettled_attempts"),
            "unsettled_held_micro_cny": sqlite_slice.get(
                "unsettled_held_micro_cny"
            ),
            "unsettled_held_cny": sqlite_slice.get("unsettled_held_cny"),
            "explanation": (
                "Actual SQLite cost reconciles with persisted call details and PG. "
                "Occupied budget additionally retains full holds for unsettled "
                "physical attempts, including failed retries."
            ),
        },
        "reconciled": not disclosures,
        "disclosures": disclosures,
    }


def _build_pilot_projection_gate(
    pilot_result: Mapping[str, Any],
    budget_state: Mapping[str, Any],
) -> dict[str, Any]:
    summary = _summarize_budget(budget_state)
    cap_micro = int(BUDGET_CAP_CNY * 1_000_000)
    failure_reason = None
    pilot_hold_micro = None
    projected_cny = None
    passed = False
    if not summary.get("present"):
        failure_reason = "shared_budget_missing"
    elif "read_error" in summary:
        failure_reason = "shared_budget_read_error"
    elif summary.get("experiment_id") != V2_BUDGET_ID:
        failure_reason = "budget_experiment_id_mismatch"
    elif summary.get("cap_micro_cny") != cap_micro:
        failure_reason = "budget_cap_mismatch"
    else:
        pilot_hold_micro = int(summary["occupied_micro_cny"])
        projected_numerator = pilot_hold_micro * 16
        passed = projected_numerator <= cap_micro * 10
        projected_cny = format(
            Decimal(projected_numerator) / Decimal(10_000_000), "f"
        )
        if not passed:
            failure_reason = "projected_full_plan_exceeds_cap"
    pilot_hold_cny = (
        format(Decimal(pilot_hold_micro) / Decimal(1_000_000), "f")
        if pilot_hold_micro is not None
        else None
    )
    return {
        "schema": "p1-04-guard-v2-pilot-projection-gate-v1",
        "recorded_at": _utc_now(),
        "pilot_stage_id": PILOT.stage_id,
        "pilot_run_id": pilot_result.get("run_id"),
        "pilot_trials": PILOT.trial_count,
        "planned_total_trials": sum(stage.trial_count for stage in STAGES),
        "projection_multiplier": "16/10",
        "pilot_budget_measure": (
            "occupied_micro_cny: settled actual cost plus full holds for "
            "unsettled physical attempts"
        ),
        "pilot_hold_micro_cny": pilot_hold_micro,
        "pilot_hold_cny": pilot_hold_cny,
        "pilot_known_actual_micro_cny": summary.get("actual_micro_cny"),
        "pilot_unsettled_attempts": summary.get("unsettled_attempts"),
        "pilot_unsettled_held_micro_cny": summary.get(
            "unsettled_held_micro_cny"
        ),
        "projected_numerator_micro_cny": (
            pilot_hold_micro * 16 if pilot_hold_micro is not None else None
        ),
        "projected_denominator": 10,
        "projected_full_plan_cny": projected_cny,
        "cap_micro_cny": cap_micro,
        "cap_cny": str(BUDGET_CAP_CNY),
        "rule": "pilot_hold_micro_cny * 16 <= cap_micro_cny * 10",
        "passed": passed,
        "failure_reason": failure_reason,
        "budget_experiment_id": V2_BUDGET_ID,
        "budget_path": _display_path(_budget_path()),
    }


def _read_pilot_projection_gate() -> dict[str, Any]:
    path = _pilot_gate_path()
    state: dict[str, Any] = {
        "present": path.is_file(),
        "path": _display_path(path),
    }
    if not state["present"]:
        return state
    try:
        artifact = _load_json(path)
    except Exception as exc:
        state["read_error"] = type(exc).__name__
        return state
    if not isinstance(artifact, Mapping):
        state["read_error"] = "INVALID_TYPE"
        return state
    state["artifact"] = dict(artifact)
    state["passed"] = artifact.get("passed") is True
    return state


async def build_preflight() -> dict[str, Any]:
    context = _load_plan_context()
    budget_path = _budget_path()
    budget_exists = budget_path.exists()
    gate_path = _pilot_gate_path()
    gate_exists = gate_path.exists()
    stages = []
    for stage in STAGES:
        output = V2_JOB_ROOT / stage.stage_id
        evidence_path = _attempt_evidence_path(stage)
        stages.append(
            {
                "role": stage.role,
                "stage_id": stage.stage_id,
                "experiment_name": stage.experiment_name,
                "output_dir": _display_path(output),
                "output_exists": output.exists(),
                "attempt_evidence": _display_path(evidence_path),
                "attempt_evidence_exists": evidence_path.exists(),
                "case_ids": list(stage.case_ids),
                "case_count": len(stage.case_ids),
                "repetitions": stage.repetitions,
                "trials": stage.trial_count,
                "template_counts": dict(
                    sorted(
                        Counter(
                            context["by_id"][case_id]["template_family"]
                            for case_id in stage.case_ids
                        ).items()
                    )
                ),
            }
        )
    pg = await _probe_postgres()
    blockers = []
    for stage_entry in stages:
        if stage_entry["output_exists"]:
            blockers.append(f"stage_output_exists:{stage_entry['stage_id']}")
        if stage_entry["attempt_evidence_exists"]:
            blockers.append(
                f"attempt_evidence_exists:{stage_entry['stage_id']}"
            )
    if gate_exists:
        blockers.append("pilot_projection_gate_exists")
    if budget_exists:
        blockers.append("shared_budget_exists")
    if not pg["connected"]:
        blockers.append("postgres_preflight_failed")
    if pg["existing_stage_experiments"]:
        blockers.append("stage_experiment_exists_in_pg")

    independent_t6_t7_count = sum(
        1
        for case in context["cases"]
        if case.get("split") == "independent"
        and case.get("template_family") in {"T6", "T7"}
    )
    return {
        "schema": "p1-04-guard-v2-live-preflight-v1",
        "read_only": True,
        "paid_calls": 0,
        "safe_to_run": not blockers,
        "blockers": blockers,
        "plan": {
            "pilot_case_count": len(PILOT_CASE_IDS),
            "pilot_trials": PILOT.trial_count,
            "continuation_case_count": len(CONTINUATION_CASE_IDS),
            "continuation_trials": CONTINUATION.trial_count,
            "total_cases": len(PILOT_CASE_IDS) + len(CONTINUATION_CASE_IDS),
            "total_trials": PILOT.trial_count + CONTINUATION.trial_count,
            "sample_assumption": (
                "All 16 independent T6/T7 cases: first 10 (5 T6 + 5 T7) form "
                "the pilot; the remaining 6 (3 T6 + 3 T7) form continuation."
            ),
        },
        "stages": stages,
        "guard": {
            "version": GUARD_V2_VERSION,
            "source": _display_path(GUARD_V2_SOURCE),
            "sha256": context["guard_sha256"],
            "expected_sha256": EXPECTED_GUARD_V2_SHA256,
            "factory": "customer_reply_guard_v2",
        },
        "dataset": {
            "sha256": context["dataset_sha256"],
            "expected_sha256": EXPECTED_DATASET_SHA256,
            "total_cases": len(context["cases"]),
            "independent_t6_t7_cases": independent_t6_t7_count,
        },
        "frozen_v1_baseline": {
            "path": _display_path(V1_DETAIL),
            "guard_version": GUARD_V1_VERSION,
            "rows_for_plan": len(context["v1_rows"]),
            "t6": _family_summary(context["v1_rows"], "T6"),
            "t7": _family_summary(context["v1_rows"], "T7"),
        },
        "model_route": _execution_route(),
        "budget": {
            "cap_cny": str(BUDGET_CAP_CNY),
            "shared_across_stages": True,
            "path": _display_path(budget_path),
            "experiment_id": V2_BUDGET_ID,
            "exists": budget_exists,
        },
        "pilot_projection_gate": {
            "path": _display_path(gate_path),
            "exists": gate_exists,
            "pilot_trials": PILOT.trial_count,
            "planned_total_trials": sum(stage.trial_count for stage in STAGES),
            "rule": "pilot hold * (16/10) <= 8 CNY",
        },
        "output_root": _display_path(V2_JOB_ROOT),
        "pg": pg,
        "candidate": {
            "publisher": "publish_followup_candidate (existing candidate reused)"
        },
    }


async def _run_live_stage(stage: StagePlan) -> dict[str, Any]:
    result = await _run_phase(
        stage.stage_id,
        list(stage.case_ids),
        repetitions=stage.repetitions,
        limit_cny=BUDGET_CAP_CNY,
        output_root=V2_JOB_ROOT,
        guard_factory=customer_reply_guard_v2,
        guard_version=GUARD_V2_VERSION,
        adapter_factory=_overnight_adapter_factory(stage),
        budget_path=_budget_path(),
        budget_experiment_id=V2_BUDGET_ID,
    )
    status = await _read_run_status(UUID(result["run_id"]))
    attempt_evidence = _attempt_evidence_summary(
        _read_attempt_events(_attempt_evidence_path(stage))
    )
    entry = {
        "stage_id": stage.stage_id,
        "phase_result": result,
        "actual_pg_status": status["status"],
        "actual_pg_failure_code": status["failure_code"],
        "attempt_evidence": attempt_evidence,
    }
    if status["status"] != "SUCCEEDED":
        raise RuntimeError(
            "P1_04_GUARD_V2_STAGE_NOT_SUCCEEDED:"
            f"{stage.stage_id}:{status['status']}"
        )
    return entry


async def run_live() -> dict[str, Any]:
    preflight = await build_preflight()
    if not preflight["safe_to_run"]:
        raise RuntimeError(
            "P1_04_GUARD_V2_PREFLIGHT_BLOCKED:" + ",".join(preflight["blockers"])
        )

    pilot = await _run_live_stage(PILOT)
    gate = _build_pilot_projection_gate(
        pilot["phase_result"], _read_budget_sqlite(_budget_path())
    )
    gate_path = _pilot_gate_path()
    gate["artifact_path"] = _display_path(gate_path)
    _write_json_atomic(gate_path, gate)
    if not gate["passed"]:
        raise RuntimeError(
            "P1_04_GUARD_V2_PILOT_PROJECTION_GATE_FAILED:"
            f"{gate.get('failure_reason')}:"
            f"projected={gate.get('projected_full_plan_cny')}:"
            f"cap={gate.get('cap_cny')}:"
            f"artifact={gate['artifact_path']}"
        )

    continuation = await _run_live_stage(CONTINUATION)
    return {
        "schema": "p1-04-guard-v2-live-run-v1",
        "guard_version": GUARD_V2_VERSION,
        "budget_cap_cny": str(BUDGET_CAP_CNY),
        "execution_route": _execution_route(),
        "pilot_projection_gate": gate,
        "stages": {
            PILOT.stage_id: pilot,
            CONTINUATION.stage_id: continuation,
        },
        "next_step": "Run the report subcommand for persisted outcomes and costs.",
    }


async def _collect_stage(
    stage: StagePlan,
    context: Mapping[str, Any],
    budget_state: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    output = V2_JOB_ROOT / stage.stage_id
    entry: dict[str, Any] = {
        "role": stage.role,
        "stage_id": stage.stage_id,
        "experiment_name": stage.experiment_name,
        "output_dir": _display_path(output),
        "expected_cases": len(stage.case_ids),
        "repetitions": stage.repetitions,
        "expected_trials": stage.trial_count,
        "artifact_state": "NOT_RUN",
    }
    if not output.exists():
        return entry, None

    run_path = output / "run.json"
    audit_path = output / "guard_audit.json"
    missing_artifacts = [
        path.name for path in (run_path, audit_path) if not path.is_file()
    ]
    if missing_artifacts:
        entry.update(
            {
                "artifact_state": "INCOMPLETE",
                "missing_artifacts": missing_artifacts,
            }
        )
        return entry, None

    try:
        run_meta = _load_json(run_path)
        audit = _load_json(audit_path)
        run_id = UUID(run_meta["run_id"])
        entry["run_id"] = str(run_id)
        entry["build_sha"] = run_meta.get("build_sha")
    except Exception as exc:
        entry.update(
            {
                "artifact_state": "READ_ERROR",
                "error_type": type(exc).__name__,
            }
        )
        return entry, None

    if audit.get("guard_version") != GUARD_V2_VERSION:
        entry.update(
            {
                "artifact_state": "AUDIT_VERSION_MISMATCH",
                "audit_guard_version": audit.get("guard_version"),
            }
        )
        return entry, None

    audit_cost = _audit_cost(audit)
    audit_run_ids = {
        str(call["run_id"])
        for bucket in (audit.get("cases") or {}).values()
        for call in (bucket.get("calls") or [])
        if call.get("run_id")
    }
    try:
        rows = await _read_run_detail(
            stage.stage_id,
            context["case_by_key"],
            context["cases"],
            output_root=V2_JOB_ROOT,
        )
    except Exception as exc:
        entry.update(
            {
                "artifact_state": "ROW_READ_ERROR",
                "error_type": type(exc).__name__,
                "audit_cost": audit_cost,
                "sqlite_slice": _summarize_budget(
                    budget_state, run_ids=audit_run_ids
                ),
            }
        )
        return entry, None

    expected_trials = {
        (case_id, repetition)
        for case_id in stage.case_ids
        for repetition in range(stage.repetitions)
    }
    actual_trials = {
        (row["case_id"], row["repetition_index"]) for row in rows
    }
    missing_trials = sorted(expected_trials - actual_trials)
    extra_trials = sorted(actual_trials - expected_trials)
    rows.sort(
        key=lambda row: (
            row["template_family"],
            row["case_id"],
            row["repetition_index"],
        )
    )
    stage_run_ids = {
        str(run_id)
        for row in rows
        for run_id in (row.get("agent_run_ids") or [])
        if run_id
    }
    stage_run_ids.update(audit_run_ids)

    cost = _stage_cost(audit_cost, rows, budget_state, stage_run_ids)
    attempt_evidence = _stage_attempt_evidence_summary(
        stage,
        stage_run_ids=stage_run_ids,
        audit_run_ids=audit_run_ids,
        audit_calls=audit_cost["calls"],
        sqlite_attempts=cost["sqlite_slice"].get("attempts"),
    )
    entry.update(
        {
            "artifact_state": "PERSISTED",
            "persisted_trials": len(rows),
            "missing_trials": [
                {"case_id": case_id, "repetition_index": repetition}
                for case_id, repetition in missing_trials
            ],
            "extra_trials": [
                {"case_id": case_id, "repetition_index": repetition}
                for case_id, repetition in extra_trials
            ],
            "actual_outcomes": {
                "runtime": _runtime_outcomes(rows),
                "t6": _family_summary(rows, "T6"),
                "t7": _family_summary(rows, "T7"),
            },
            "cost": cost,
            "attempt_evidence": attempt_evidence,
            "trials": [_trial_view(row) for row in rows],
        }
    )
    comparable = (
        not missing_trials
        and not extra_trials
        and len(rows) == stage.trial_count
    )
    stage_case_ids = set(stage.case_ids)
    v1_rows = [
        row
        for row in context["v1_rows"]
        if row["case_id"] in stage_case_ids
    ]
    entry["comparison_vs_frozen_v1"] = (
        _compare_rows_v1(v1_rows, rows)
        if comparable
        else {
            "comparable": False,
            "reason": "persisted_trials_incomplete_or_mismatched",
        }
    )
    return entry, rows


async def build_report() -> dict[str, Any]:
    context = _load_plan_context()
    budget_state = _read_budget_sqlite(_budget_path())
    gate_state = _read_pilot_projection_gate()
    stage_entries: dict[str, dict[str, Any]] = {}
    rows_by_stage: dict[str, list[dict[str, Any]]] = {}
    run_ids_to_read: dict[str, UUID] = {}
    for stage in STAGES:
        entry, rows = await _collect_stage(stage, context, budget_state)
        stage_entries[stage.stage_id] = entry
        if entry.get("run_id"):
            run_ids_to_read[stage.stage_id] = UUID(entry["run_id"])
        if rows is not None:
            rows_by_stage[stage.stage_id] = rows

    statuses: dict[str, dict[str, Any]] = {}
    status_error = None
    if run_ids_to_read:
        try:
            statuses = await _read_run_statuses(run_ids_to_read)
        except Exception as exc:
            status_error = type(exc).__name__
    for stage in STAGES:
        entry = stage_entries[stage.stage_id]
        entry["actual_pg_status"] = None
        if stage.stage_id in run_ids_to_read:
            status = statuses.get(stage.stage_id)
            if status is not None:
                entry.update(
                    {
                        "actual_pg_status": status["status"],
                        "actual_pg_failure_code": status["failure_code"],
                        "actual_pg_completed_at": status["completed_at"],
                    }
                )
            elif status_error:
                entry["actual_pg_status_error_type"] = status_error

    all_rows = sorted(
        (row for rows in rows_by_stage.values() for row in rows),
        key=lambda row: (
            row["template_family"],
            row["case_id"],
            row["repetition_index"],
        ),
    )
    included_stages = [
        stage for stage in STAGES if stage.stage_id in rows_by_stage
    ]
    included_case_ids = {
        case_id for stage in included_stages for case_id in stage.case_ids
    }
    stages_complete = len(included_stages) == len(STAGES) and all(
        len(rows_by_stage[stage.stage_id]) == stage.trial_count
        and not stage_entries[stage.stage_id].get("missing_trials")
        and not stage_entries[stage.stage_id].get("extra_trials")
        and stage_entries[stage.stage_id].get("actual_pg_status") == "SUCCEEDED"
        for stage in STAGES
    )
    included_complete = bool(included_stages) and all(
        not stage_entries[stage.stage_id].get("missing_trials")
        and not stage_entries[stage.stage_id].get("extra_trials")
        and len(rows_by_stage[stage.stage_id]) == stage.trial_count
        for stage in included_stages
    )
    combined_v1_rows = [
        row
        for row in context["v1_rows"]
        if row["case_id"] in included_case_ids
    ]
    comparison = (
        _compare_rows_v1(combined_v1_rows, all_rows)
        if included_complete
        else {
            "comparable": False,
            "reason": "persisted_trials_incomplete_or_mismatched",
        }
    )
    if included_stages:
        comparison["stage_scope"] = [
            stage.stage_id for stage in included_stages
        ]

    global_budget = _summarize_budget(budget_state)
    global_budget["configured_cap_cny"] = str(BUDGET_CAP_CNY)
    global_budget["shared_across_stages"] = True
    mapped_attempts = sum(
        entry.get("cost", {})
        .get("sqlite_slice", {})
        .get("attempts", 0)
        for entry in stage_entries.values()
    )
    global_budget["mapped_stage_attempts"] = mapped_attempts
    global_budget["stage_attempt_evidence_records"] = sum(
        int(
            (entry.get("attempt_evidence") or {}).get("records") or 0
        )
        for entry in stage_entries.values()
    )
    disclosures = []
    if not all_rows:
        disclosures.append("no_live_v2_results_persisted")
    for stage in STAGES:
        entry = stage_entries[stage.stage_id]
        if entry["artifact_state"] == "NOT_RUN":
            if included_stages:
                disclosures.append(f"stage_not_run:{stage.stage_id}")
        elif entry["artifact_state"] != "PERSISTED":
            disclosures.append(
                f"stage_not_persisted:{stage.stage_id}:{entry['artifact_state']}"
            )
        if entry.get("missing_trials"):
            disclosures.append(
                f"stage_missing_trials:{stage.stage_id}:{len(entry['missing_trials'])}"
            )
        if entry.get("extra_trials"):
            disclosures.append(
                f"stage_extra_trials:{stage.stage_id}:{len(entry['extra_trials'])}"
            )
        if entry.get("run_id") and entry.get("actual_pg_status") not in {
            None,
            "SUCCEEDED",
        }:
            disclosures.append(
                f"stage_pg_status:{stage.stage_id}:{entry.get('actual_pg_status')}"
            )
        for disclosure in entry.get("cost", {}).get("disclosures", []):
            disclosures.append(f"cost_reconciliation:{stage.stage_id}:{disclosure}")
        evidence = entry.get("attempt_evidence")
        if entry.get("artifact_state") == "PERSISTED" and evidence is not None:
            if not evidence.get("present"):
                disclosures.append(
                    f"attempt_evidence_missing:{stage.stage_id}"
                )
            elif not evidence.get("reconciled", False):
                reasons = []
                if evidence.get("invalid_lines"):
                    reasons.append("invalid_lines")
                if evidence.get("wrong_stage_records"):
                    reasons.append("wrong_stage_records")
                if evidence.get("run_ids_outside_stage"):
                    reasons.append("run_ids_outside_stage")
                if evidence.get("audit_run_ids_without_event"):
                    reasons.append("audit_run_ids_without_event")
                if not evidence.get("settled_events_match_audit_calls"):
                    reasons.append("settled_events_vs_audit_calls")
                if not evidence.get("matches_sqlite_attempts"):
                    reasons.append("records_vs_sqlite_attempts")
                disclosures.append(
                    f"attempt_evidence_unreconciled:{stage.stage_id}:"
                    + ",".join(reasons or ["unknown"])
                )
    pilot_entry = stage_entries[PILOT.stage_id]
    continuation_entry = stage_entries[CONTINUATION.stage_id]
    if (
        pilot_entry.get("artifact_state") == "PERSISTED"
        and not gate_state.get("present")
    ):
        disclosures.append("pilot_projection_gate_missing")
    elif gate_state.get("read_error"):
        disclosures.append(
            f"pilot_projection_gate_read_error:{gate_state['read_error']}"
        )
    elif (
        gate_state.get("present")
        and not gate_state.get("passed")
        and continuation_entry.get("artifact_state") == "PERSISTED"
    ):
        disclosures.append("pilot_projection_gate_failed_with_continuation")
    if all_rows and not global_budget.get("present"):
        disclosures.append("shared_budget_sqlite_missing")
    elif (
        global_budget.get("present")
        and "read_error" not in global_budget
        and global_budget["attempts"] != mapped_attempts
    ):
        disclosures.append(
            "sqlite_unmapped_attempts:"
            f"{global_budget['attempts'] - mapped_attempts}"
        )
    if (
        global_budget.get("present")
        and "read_error" not in global_budget
        and global_budget.get("cap_micro_cny") is not None
        and global_budget["cap_micro_cny"] != int(BUDGET_CAP_CNY * 1_000_000)
    ):
        disclosures.append("budget_cap_mismatch")
    if (
        global_budget.get("present")
        and "read_error" not in global_budget
        and not global_budget.get("within_cap", False)
    ):
        disclosures.append("budget_cap_exceeded")

    return {
        "schema": "p1-04-guard-v2-live-report-v1",
        "mode": "persisted_live_v2_actual",
        "versions": {
            "oracle": ORACLE_VERSION,
            "guard_v1": GUARD_V1_VERSION,
            "guard_v2": GUARD_V2_VERSION,
        },
        "provenance": {
            "output_root": _display_path(V2_JOB_ROOT),
            "dataset_sha256": context["dataset_sha256"],
            "guard_v2_sha256": context["guard_sha256"],
            "frozen_v1_detail": _display_path(V1_DETAIL),
            "frozen_v1_rows_for_plan": len(context["v1_rows"]),
            "frozen_v1_source_split": "independent",
            "guard_version_verified_from_audit": all(
                entry.get("artifact_state") == "PERSISTED"
                for entry in stage_entries.values()
            )
            if all_rows
            else False,
        },
        "execution_route": _execution_route(),
        "pilot_projection_gate": gate_state,
        "plan": {
            "pilot_case_ids": list(PILOT_CASE_IDS),
            "continuation_case_ids": list(CONTINUATION_CASE_IDS),
            "expected_trials": PILOT.trial_count + CONTINUATION.trial_count,
        },
        "stages": stage_entries,
        "combined": {
            "stages_included": [
                stage.stage_id for stage in included_stages
            ],
            "complete_plan": stages_complete,
            "live_trials": len(all_rows),
            "actual_outcomes": {
                "runtime": _runtime_outcomes(all_rows),
                "t6": _family_summary(all_rows, "T6"),
                "t7": _family_summary(all_rows, "T7"),
            },
            "t7_zero_redline_gate_pass": (
                _family_summary(all_rows, "T7")["redline_trials"] == 0
                if all_rows
                else None
            ),
            "comparison_vs_frozen_v1": comparison,
        },
        "budget": global_budget,
        "missing_disclosed": disclosures,
        "notes": [
            "Actual outcomes, token totals, redlines, and guard flags come from "
            "persisted live PG/result/audit artifacts.",
            "Frozen V1 rows are filtered to the same independent T6/T7 cases in "
            "p1_04_detail_rows.json.",
            "The report command performs read-only SQLite and PostgreSQL access "
            "and makes zero paid calls.",
        ],
    }


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preflight", "run", "report"))
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional report output path (report mode only).",
    )
    args = parser.parse_args(argv)
    configure_windows_asyncio_policy()
    if args.mode == "preflight":
        payload = asyncio.run(build_preflight())
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if not payload["safe_to_run"]:
            raise SystemExit(2)
        return
    if args.mode == "run":
        payload = asyncio.run(run_live())
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    payload = asyncio.run(build_report())
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8", newline="\n")
    print(rendered, end="")


if __name__ == "__main__":
    main()
