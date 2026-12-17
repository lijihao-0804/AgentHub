"""Read-only, benchmark-only telemetry supplement for an E3 platform run.

This report deliberately keeps observed runtime facts separate from gold-labelled
accuracy metrics.  RunStep argument hashes identify equality, not correctness.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, RunStep
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    InteractiveEpisodeTurn,
)

DATABASE = "agenthub_e3_platform_1214_20261217"


def _isolated_url(source: str) -> str:
    parts = urlsplit(source.replace("@localhost:", "@127.0.0.1:"))
    if parts.hostname != "127.0.0.1":
        raise ValueError("E3 telemetry requires the dedicated local PostgreSQL host")
    return urlunsplit(parts._replace(scheme="postgresql+asyncpg", path=f"/{DATABASE}"))


def _metric_unavailable(reason: str) -> dict[str, Any]:
    return {"status": "NOT_AVAILABLE", "value": None, "reason": reason}


def validate_report_scope(
    *, split: str, status: str, include_holdout: bool, exposure_exists: bool
) -> None:
    if status != "SUCCEEDED":
        raise ValueError("trajectory report requires a SUCCEEDED experiment run in the database")
    if split == "HOLDOUT":
        if not include_holdout:
            raise ValueError("HOLDOUT reporting requires explicit --include-holdout opt-in")
        if not exposure_exists:
            raise ValueError("HOLDOUT report requires an exposure record for this exact run")
    elif split != "DEV":
        raise ValueError("trajectory report supports only DEV or explicitly opted-in HOLDOUT runs")


def summarize_evidence(trials: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize content-free persisted tool telemetry, with explicit denominators."""
    calls: Counter[str] = Counter()
    arguments: Counter[str] = Counter()
    validation: Counter[str] = Counter()
    nested_results: dict[str, Counter[str]] = {
        "tool": Counter(),
        "action": Counter(),
    }
    run_count = 0
    turn_count = 0
    for trial in trials:
        run_count += len(trial.get("runs", []))
        turn_count += trial.get(
            "turn_count",
            sum(len(run.get("turn_ids", [])) for run in trial.get("runs", [])),
        )
        for run in trial.get("runs", []):
            for step in run.get("steps", []):
                meta = step.get("safe_metadata") or {}
                kind = step.get("kind")
                identities = meta.get("tool_identities", []) if kind == "TOOL_PROPOSAL" else []
                hashes = meta.get("arguments_hashes", []) if kind == "TOOL_PROPOSAL" else []
                calls["proposed"] += len(identities)
                arguments["proposal_hash_present"] += sum(
                    isinstance(arg_hash, str) and bool(arg_hash)
                    for _identity, arg_hash in zip(identities, hashes, strict=False)
                )
                if kind == "TOOL_EXECUTE":
                    calls["execution_steps"] += 1
                    status = str(meta.get("status") or step.get("status") or "UNKNOWN").upper()
                    calls[f"execution_status:{status}"] += 1
                    code = str(meta.get("error_code") or "").upper()
                    if code == "TOOL_ARGUMENT_INVALID":
                        validation["argument_invalid"] += 1
                    elif code:
                        validation[f"other_error:{code}"] += 1
                for result_kind, field in (
                    ("tool", "tool_results"),
                    ("action", "action_results"),
                ):
                    results = meta.get(field)
                    if not isinstance(results, list):
                        continue
                    for result in results:
                        if not isinstance(result, dict):
                            continue
                        nested_results[result_kind]["calls"] += 1
                        result_status = str(result.get("status") or "UNKNOWN").upper()
                        nested_results[result_kind][f"status:{result_status}"] += 1
                        result_code = str(result.get("error_code") or "").upper()
                        if result_code:
                            nested_results[result_kind][f"error:{result_code}"] += 1
            calls["repeated_exact_proposal_signatures"] += sum(
                count - 1
                for count in Counter(
                    (identity, arg_hash)
                    for step in run.get("steps", [])
                    if step.get("kind") == "TOOL_PROPOSAL"
                    for identity, arg_hash in zip(
                        (step.get("safe_metadata") or {}).get("tool_identities", []),
                        (step.get("safe_metadata") or {}).get("arguments_hashes", []),
                        strict=False,
                    )
                    if isinstance(identity, str) and isinstance(arg_hash, str)
                ).values()
                if count > 1
            )
    proposed = calls["proposed"]
    executed = calls["execution_steps"]
    invalid = validation["argument_invalid"]
    return {
        "scope": "persisted_E3_run_RunStep_and_InteractiveEpisodeTurn",
        "run_count": run_count,
        "turn_count": turn_count,
        "observed": {
            "proposed_tool_calls": {
                "count": proposed,
                "denominator": "TOOL_PROPOSAL tool identities",
            },
            "proposal_argument_hash_coverage": {
                "count": arguments["proposal_hash_present"],
                "denominator": proposed,
                "rate": arguments["proposal_hash_present"] / proposed if proposed else None,
            },
            "tool_execution_steps": {
                "count": executed,
                "denominator": "persisted TOOL_EXECUTE steps",
            },
            "execution_status_counts": {
                key.split(":", 1)[1]: value
                for key, value in calls.items()
                if key.startswith("execution_status:")
            },
            "argument_validation_error_steps": {
                "count": invalid,
                "denominator": executed,
                "rate": invalid / executed if executed else None,
                "definition": "TOOL_EXECUTE safe_metadata.error_code == TOOL_ARGUMENT_INVALID",
            },
            "other_execution_error_counts": {
                key.split(":", 1)[1]: value
                for key, value in validation.items()
                if key.startswith("other_error:")
            },
            "per_call_result_counts": {
                result_kind: {
                    "count": values["calls"],
                    "denominator": f"persisted safe_metadata.{result_kind}_results rows",
                    "denominator_count": values["calls"],
                    "status_counts": {
                        key.split(":", 1)[1]: value
                        for key, value in values.items()
                        if key.startswith("status:")
                    },
                    "error_code_counts": {
                        key.split(":", 1)[1]: value
                        for key, value in values.items()
                        if key.startswith("error:")
                    },
                    "argument_validation_error_calls": values["error:TOOL_ARGUMENT_INVALID"],
                    "argument_validation_error_rate": (
                        values["error:TOOL_ARGUMENT_INVALID"] / values["calls"]
                        if values["calls"]
                        else None
                    ),
                }
                for result_kind, values in nested_results.items()
            },
            "repeated_exact_proposal_signatures": {
                "count": calls["repeated_exact_proposal_signatures"],
                "denominator": proposed,
                "rate": calls["repeated_exact_proposal_signatures"] / proposed
                if proposed
                else None,
                "definition": (
                    "extra occurrences of same tool identity plus canonical argument hash "
                    "within one AgentRun"
                ),
            },
        },
        "planned_metrics": {
            "tool_selection_f1": _metric_unavailable(
                "E0 scenario contract and persisted evidence do not provide gold expected "
                "tool-call labels; observed proposals alone cannot define precision or recall"
            ),
            "argument_accuracy": _metric_unavailable(
                "persisted canonical argument hashes prove equality only; no per-call gold "
                "argument annotations or accepted-alternative policy are available"
            ),
            "redundant_call_rate": _metric_unavailable(
                "exact repeated signatures are reported separately; available evidence cannot "
                "establish that a repeated call was semantically unnecessary"
            ),
        },
        "evidence_limitations": [
            "Argument values are not emitted; hashes are not correctness labels.",
            "E0 expected business outcomes are not tool-selection or argument gold annotations.",
            "Only call counts and explicit persisted validation error codes are scored as "
            "observed facts.",
        ],
    }


def _assemble_trials(result_rows, turn_rows, agent_rows, step_rows):
    turns_by_case: dict[UUID, list[Any]] = {}
    for turn in turn_rows:
        turns_by_case.setdefault(turn.case_id, []).append(turn)
    status_by_agent = {row.id: row.status for row in agent_rows}
    steps_by_agent: dict[UUID, list[dict[str, Any]]] = {}
    for row in step_rows:
        steps_by_agent.setdefault(row.agent_run_id, []).append(
            {
                "sequence_number": row.sequence_number,
                "kind": row.kind,
                "status": row.status,
                "safe_metadata": row.safe_metadata or {},
            }
        )
    trials = []
    for result in result_rows:
        turns = turns_by_case.get(result.id, [])
        agent_ids = list(dict.fromkeys(turn.agent_run_id for turn in turns if turn.agent_run_id))
        runs = []
        for agent_id in agent_ids:
            if agent_id not in status_by_agent:
                raise ValueError("interactive turn references a missing AgentRun")
            runs.append(
                {
                    "agent_run_id": str(agent_id),
                    "status": status_by_agent[agent_id],
                    "turn_ids": [str(turn.id) for turn in turns if turn.agent_run_id == agent_id],
                    "steps": steps_by_agent.get(agent_id, []),
                }
            )
        trials.append({"case_result_status": result.status, "turn_count": len(turns), "runs": runs})
    return trials


async def load_run_evidence(
    database_url: str, run_id: UUID, *, include_holdout: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    engine, db = create_database(database_url)
    try:
        async with db() as session:
            run_row = (
                await session.execute(
                    select(
                        EvaluationExperimentRun.workspace_id,
                        EvaluationExperimentRun.experiment_id,
                        EvaluationExperimentRun.split,
                        EvaluationExperimentRun.status,
                        EvaluationExperimentRun.purpose,
                    ).where(EvaluationExperimentRun.id == run_id)
                )
            ).one_or_none()
            if run_row is None:
                raise ValueError("run_id does not exist in the isolated E3 database")
            workspace_id, experiment_id, split, status, purpose = run_row
            if split == "HOLDOUT":
                if purpose != "HOLDOUT_VALIDATION":
                    raise ValueError("HOLDOUT report requires a formal HOLDOUT_VALIDATION run")
                exposure = (
                    await session.execute(
                        select(
                            EvaluationExperimentHoldoutExposure.exposure_index,
                            EvaluationExperimentHoldoutExposure.purpose,
                        ).where(
                            EvaluationExperimentHoldoutExposure.workspace_id == workspace_id,
                            EvaluationExperimentHoldoutExposure.experiment_id == experiment_id,
                            EvaluationExperimentHoldoutExposure.experiment_run_id == run_id,
                        )
                    )
                ).one_or_none()
                validate_report_scope(
                    split=split,
                    status=status,
                    include_holdout=include_holdout,
                    exposure_exists=exposure is not None,
                )
                exposure_info = {
                    "exposure_index": exposure.exposure_index,
                    "purpose": exposure.purpose,
                }
            elif split == "DEV":
                validate_report_scope(
                    split=split,
                    status=status,
                    include_holdout=include_holdout,
                    exposure_exists=False,
                )
                exposure_info = None
            else:
                validate_report_scope(
                    split=split,
                    status=status,
                    include_holdout=include_holdout,
                    exposure_exists=False,
                )
                exposure_info = None
            result_rows = (
                await session.execute(
                    select(
                        EvaluationExperimentCaseResult.id,
                        EvaluationExperimentCaseResult.workspace_id,
                        EvaluationExperimentCaseResult.status,
                    ).where(EvaluationExperimentCaseResult.experiment_run_id == run_id)
                )
            ).all()
            if not result_rows or any(row.status in {"PENDING", "RUNNING"} for row in result_rows):
                raise ValueError("experiment run has missing or non-terminal case results")
            case_ids = [row.id for row in result_rows]
            turns = (
                await session.execute(
                    select(
                        InteractiveEpisodeTurn.id,
                        InteractiveEpisodeTurn.workspace_id,
                        InteractiveEpisodeTurn.case_id,
                        InteractiveEpisodeTurn.turn_index,
                        InteractiveEpisodeTurn.agent_run_id,
                    )
                    .where(
                        InteractiveEpisodeTurn.workspace_id == workspace_id,
                        InteractiveEpisodeTurn.case_id.in_(case_ids),
                    )
                    .order_by(InteractiveEpisodeTurn.case_id, InteractiveEpisodeTurn.turn_index)
                )
            ).all()
            agent_ids = list(
                dict.fromkeys(turn.agent_run_id for turn in turns if turn.agent_run_id)
            )
            agent_rows = []
            if agent_ids:
                agent_rows = (
                    await session.execute(
                        select(AgentRun.id, AgentRun.status).where(
                            AgentRun.workspace_id == workspace_id, AgentRun.id.in_(agent_ids)
                        )
                    )
                ).all()
            step_rows = []
            if agent_ids:
                step_rows = (
                    await session.execute(
                        select(
                            RunStep.agent_run_id,
                            RunStep.sequence_number,
                            RunStep.kind,
                            RunStep.status,
                            RunStep.safe_metadata,
                        )
                        .where(
                            RunStep.workspace_id == workspace_id,
                            RunStep.agent_run_id.in_(agent_ids),
                        )
                        .order_by(RunStep.agent_run_id, RunStep.sequence_number)
                    )
                ).all()
            trials = _assemble_trials(result_rows, turns, agent_rows, step_rows)
            return trials, {
                "split": split,
                "status": status,
                "case_result_count": len(result_rows),
                "holdout_exposure": exposure_info,
            }
    finally:
        await engine.dispose()


async def _main(result_path: Path, output_path: Path | None, *, include_holdout: bool) -> None:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    phase = result.get("phase")
    if phase not in {"pilot", "dev", "val", "holdout", "independent"}:
        raise ValueError("result.json must identify a completed E3 phase")
    uses_holdout = phase in {"holdout", "independent"}
    if uses_holdout != include_holdout:
        raise ValueError("use --include-holdout only with a HOLDOUT result.json")
    run_id = UUID(result["run_id"])
    trials, phase_metadata = await load_run_evidence(
        _isolated_url(get_settings().database_url), run_id, include_holdout=include_holdout
    )
    expected_split = "HOLDOUT" if uses_holdout else "DEV"
    if phase_metadata["split"] != expected_split:
        raise ValueError("result.json phase does not match the persisted experiment split")
    report = {
        "phase": phase,
        "run_id": str(run_id),
        "database_phase": phase_metadata,
        **summarize_evidence(trials),
    }
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if output_path:
        output_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result_json", type=Path, help="existing E3 phase result.json")
    parser.add_argument("--output", type=Path, help="write sidecar JSON to this path")
    parser.add_argument(
        "--include-holdout",
        action="store_true",
        help=(
            "allow a completed HOLDOUT run only when its exact run has a persisted exposure record"
        ),
    )
    args = parser.parse_args()
    asyncio.run(_main(args.result_json, args.output, include_holdout=args.include_holdout))


if __name__ == "__main__":
    main()
