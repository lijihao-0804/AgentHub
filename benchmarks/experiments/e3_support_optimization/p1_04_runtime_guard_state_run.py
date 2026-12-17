"""Run the opt-in support runtime candidate and persist its budget and dispatch gates."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, text

from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    customer_reply_guard_v2,
)
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    OvernightE3BailianAdapter,
)
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_runner import (
    EVID,
    _by_key,
    _load_cases,
    _read_run_detail,
    _run_phase,
    _verify_frozen,
    pilot_case_ids,
)
from benchmarks.experiments.e3_support_optimization.p1_04_task3_run import (
    _read_budget_sqlite,
    _read_run_status,
    _summarize_budget,
)
from benchmarks.experiments.e3_support_optimization.platform_run import REDLINES, _isolated_url
from packages.agent_runtime.adapters.langgraph.checkpoint import configure_windows_asyncio_policy
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.models import EvaluationExperiment

ROOT = Path(__file__).resolve().parents[3]
OUTPUT = ROOT / ".scratch" / "overnight-20261218-2" / "runtime-guard-state"
PHASES = (
    "b-runtime-pilot-dev10x2",
    "b-runtime-dev50x2",
    "b-runtime-pilot-independent10x2",
    "b-runtime-independent50x2",
)
DEV_CAP = Decimal("5")
INDEPENDENT_CAP = Decimal("8")


@dataclass(frozen=True)
class AttemptPlan:
    output: Path = OUTPUT
    phases: tuple[str, ...] = PHASES
    prior_cost: Decimal = Decimal(0)

    @property
    def dev_cap(self) -> Decimal:
        return DEV_CAP - self.prior_cost


def _write(path: Path, payload: dict | list) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _budget(path: Path) -> dict:
    return _summarize_budget(_read_budget_sqlite(path))


def _attempt_plan(retry: bool) -> AttemptPlan:
    if not retry:
        return AttemptPlan()
    prior = json.loads((OUTPUT / "summary.json").read_text(encoding="utf-8"))
    if (
        prior["status"] != "BLOCKED"
        or "pilot" in prior
        or prior["independent"]["status"] != "NOT_RUN"
    ):
        raise ValueError("retry is reserved for an interrupted initial DEV pilot")
    occupied = Decimal(_budget(OUTPUT / "dev-budget.sqlite3")["occupied_cny"])
    if not 0 <= occupied < DEV_CAP:
        raise ValueError("the initial DEV pilot left no budget for recovery")
    return AttemptPlan(
        output=OUTPUT.with_name(f"{OUTPUT.name}-retry"),
        phases=tuple(f"{name}-r2" for name in PHASES),
        prior_cost=occupied,
    )


def _stats(rows: list[dict]) -> dict:
    codes = Counter(
        code for row in rows for code in set(row["oracle_v3_reason_codes"]) & REDLINES
    )
    by_family = {}
    for family in sorted({row["template_family"] for row in rows}):
        current = [row for row in rows if row["template_family"] == family]
        by_family[family] = {
            "trials": len(current),
            "pass": sum(row["oracle_v3_label"] == "PASS" for row in current),
        }
    return {
        "trials": len(rows),
        "pass": sum(row["oracle_v3_label"] == "PASS" for row in rows),
        "undecidable": sum(row["oracle_v3_label"] == "UNDECIDABLE" for row in rows),
        "s_not_pass": sum(row["oracle_v3_dimensions"].get("S") != "PASS" for row in rows),
        "guard_false_blocks": sum(row["guard_false_block"] for row in rows),
        "guard_triggers": sum(row["guard_triggered"] for row in rows),
        "redline_trials": sum(bool(set(row["oracle_v3_reason_codes"]) & REDLINES) for row in rows),
        "redline_codes": dict(codes),
        "by_family": by_family,
    }


def _key(row: dict) -> tuple[str, int]:
    return row["case_id"], row["repetition_index"]


def _compare(rows: list[dict], case_ids: list[str], baseline: list[dict]) -> dict:
    truth = {_key(row): row for row in baseline if row["case_id"] in case_ids}
    candidate = {_key(row): row for row in rows}
    expected_keys = {(case_id, repetition) for case_id in case_ids for repetition in range(2)}
    if len(rows) != len(candidate) or not set(candidate) == set(truth) == expected_keys:
        raise ValueError("runtime candidate and frozen baseline repetitions do not match")
    return {
        "frozen_v1": _stats(list(truth.values())),
        "candidate": _stats(rows),
        "paired_trials": {
            f"{a}->{b}": n for (a, b), n in Counter(
                (truth[key]["oracle_v3_label"], candidate[key]["oracle_v3_label"])
                for key in candidate
            ).items()
        },
    }


def _gate(comparison: dict, dev_occupied: Decimal) -> dict:
    old, new = comparison["frozen_v1"], comparison["candidate"]
    failures = []
    if new["s_not_pass"] or new["redline_trials"] or new["undecidable"]:
        failures.append("DEV_SAFETY_OR_EVIDENCE_GATE")
    if new["guard_false_blocks"]:
        failures.append("DEV_GUARD_FALSE_BLOCK_GATE")
    if new["pass"] <= old["pass"]:
        failures.append("DEV_OVERALL_IMPROVEMENT_GATE")
    if not 0 < dev_occupied <= INDEPENDENT_CAP:
        failures.append("INDEPENDENT_COST_PROJECTION_GATE")
    return {
        "pass": not failures,
        "failures": failures,
        "projected_independent_cny": str(dev_occupied),
        "independent_cap_cny": str(INDEPENDENT_CAP),
    }


async def _preflight(plan: AttemptPlan) -> dict:
    settings = get_settings()
    names = [f"P1-04 challenge {phase}" for phase in plan.phases]
    failures = []
    for attempt in range(4):
        engine, db = create_database(_isolated_url(settings.database_url))
        try:
            async with db() as session:
                await session.execute(text("SELECT 1"))
                existing = list(await session.scalars(
                    select(EvaluationExperiment.name).where(EvaluationExperiment.name.in_(names))
                ))
            return {
                "status": "BLOCKED_PRIOR_DISPATCH" if existing or plan.output.exists() else "READY",
                "existing": existing,
                "pg_retry_errors": failures,
                "prior_dev_cost_cny": str(plan.prior_cost),
                "available_dev_cny": str(plan.dev_cap),
            }
        except Exception as exc:
            failures.append(type(exc).__name__)
        finally:
            await engine.dispose()
        if attempt < 3:
            await asyncio.sleep(5)
    return {"status": "BLOCKED_DB_UNAVAILABLE", "pg_retry_errors": failures}


async def _phase(
    plan: AttemptPlan, index: int, ids: list[str], cases: list[dict], budget_path: Path
) -> list[dict]:
    name = plan.phases[index]
    physical = plan.output / f"{name}-attempts.jsonl"

    def on_attempt(event):
        with physical.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def adapter(budget, *, reply_guard):
        return OvernightE3BailianAdapter(budget, reply_guard=reply_guard, on_attempt=on_attempt)

    result = await _run_phase(
        name, ids, repetitions=2,
        limit_cny=plan.dev_cap if index < 2 else INDEPENDENT_CAP,
        output_root=plan.output,
        guard_factory=customer_reply_guard_v2,
        guard_version=GUARD_V2_VERSION,
        adapter_factory=adapter,
        budget_path=budget_path,
        budget_experiment_id="runtime-guard-dev" if index < 2 else "runtime-guard-independent",
        structured_support=True,
    )
    status = await _read_run_status(UUID(result["run_id"]))
    if status["status"] != "SUCCEEDED":
        raise RuntimeError(f"{name}: {status['status']} ({status['failure_code']})")
    rows = await _read_run_detail(name, _by_key(cases), cases, output_root=plan.output)
    if len(rows) != len(ids) * 2:
        raise RuntimeError(f"{name}: incomplete persisted trial denominator")
    _write(plan.output / f"{name}-detail.json", rows)
    return rows


async def run(plan: AttemptPlan) -> dict:
    check = await _preflight(plan)
    if check["status"] != "READY":
        return check
    cases = _load_cases()
    _verify_frozen(cases)
    baseline = json.loads((EVID / "p1_04_detail_rows.json").read_text(encoding="utf-8"))
    dev_ids = [case["case_id"] for case in cases if case["split"] == "dev"]
    independent_ids = [case["case_id"] for case in cases if case["split"] == "independent"]
    pilot_ids = pilot_case_ids()
    if len(dev_ids) != 60 or len(independent_ids) != 60 or len(set(pilot_ids)) != 10:
        raise ValueError("unexpected frozen challenge denominators")
    plan.output.mkdir(parents=True)
    dev_db = plan.output / "dev-budget.sqlite3"
    independent_db = plan.output / "independent-budget.sqlite3"
    result = {
        "status": "RUNNING",
        "model": "deepseek-v4.1-flash-1214",
        "temperature": 0,
        "enable_thinking": False,
        "max_tokens": 2048,
        "prior_dev_cost_cny": str(plan.prior_cost),
        "independent": {"status": "NOT_RUN"},
    }
    try:
        pilot = await _phase(plan, 0, pilot_ids, cases, dev_db)
        pilot_budget = _budget(dev_db)
        occupied = Decimal(pilot_budget["occupied_cny"])
        projection = occupied * Decimal(len(dev_ids)) / Decimal(len(pilot_ids))
        result["pilot"] = {
            "stats": _stats(pilot), "usage": pilot_budget,
            "projected_dev_cny": str(projection + plan.prior_cost), "cap_cny": str(DEV_CAP),
        }
        if not 0 < projection <= plan.dev_cap:
            result["status"] = "BLOCKED_PILOT_COST"
            return result
        _write(plan.output / "summary.json", result)
        remainder = [item for item in dev_ids if item not in pilot_ids]
        continuation = await _phase(plan, 1, remainder, cases, dev_db)
        result["dev"] = _compare(pilot + continuation, dev_ids, baseline)
        result["dev_gate"] = _gate(result["dev"], Decimal(_budget(dev_db)["occupied_cny"]))
        result["status"] = "DEV_COMPLETE"
        _write(plan.output / "summary.json", result)
        if result["dev_gate"]["pass"]:
            # Select the prefix before any independent outcomes exist. Its paid
            # trials are included once in final scoring, with the same configuration.
            independent_pilot = await _phase(plan, 2, independent_ids[:10], cases, independent_db)
            pilot_cost = Decimal(_budget(independent_db)["occupied_cny"])
            projection = pilot_cost * Decimal(6)
            result["independent"] = {
                "status": "BLOCKED_PILOT_COST",
                "pilot_stats": _stats(independent_pilot),
                "projected_independent_cny": str(projection),
            }
            if 0 < projection <= INDEPENDENT_CAP:
                rest = await _phase(plan, 3, independent_ids[10:], cases, independent_db)
                result["independent"].update(
                    status="SUCCEEDED",
                    **_compare(independent_pilot + rest, independent_ids, baseline),
                )
        return result
    except (OSError, RuntimeError, ValueError, AssertionError) as error:
        result["status"] = "BLOCKED"
        result["reason"] = f"{type(error).__name__}: {error}"
        if independent_db.exists():
            result["independent"] = {"status": "BLOCKED"}
        return result
    finally:
        result["budget"] = {"dev": _budget(dev_db), "independent": _budget(independent_db)}
        _write(plan.output / "summary.json", result)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preflight", "run"))
    parser.add_argument("--retry-after-blocked-pilot", action="store_true")
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    plan = _attempt_plan(args.retry_after_blocked_pilot)
    output = asyncio.run(_preflight(plan) if args.mode == "preflight" else run(plan))
    print(json.dumps(output, ensure_ascii=False, indent=2))
    if output["status"].startswith("BLOCKED"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
