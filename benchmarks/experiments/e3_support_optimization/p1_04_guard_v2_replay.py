"""Offline DEV120 historical replay for the opt-in customer reply guard V2.

Sources:
  - frozen P1-04 challenge dataset (dev split only);
  - persisted P1-04 dev guard_audit.json (V1 pre-guard contents);
  - isolated P1-04 PostgreSQL run, turns, AgentRun outputs and Oracle results;
  - per-case before.json and fixture SQLite after snapshots.

No model call is made. No independent-split evidence is read or written.
Public detail rows retain match category, match kind, marker hit counts, and
hashed owner identifiers while omitting raw identity values.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from benchmarks.experiments.e0_support_oracle.oracle import (
    ORACLE_VERSION,
    IndependentBusinessOracle,
)
from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    GUARD_VERSION,
    REFUSAL,
    customer_reply_guard,
)
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    CustomerReplyGuardV2,
)
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_dataset import (
    canonical_dataset_sha,
)
from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    E3SupportFixtureStore,
)
from benchmarks.experiments.e3_support_optimization.platform_run import (
    REDLINES,
    _isolated_url,
)
from packages.agent_runtime.models import AgentRun
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    InteractiveEpisodeTurn,
)
from packages.model_gateway.contracts import ModelResponse

ROOT = Path(__file__).resolve().parents[3]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e35"
DATASET = EVID / "p1_04_challenge_set_120.json"
DATASET_MANIFEST = EVID / "p1_04_challenge_set_manifest.json"
P1_04_DETAIL = EVID / "p1_04_detail_rows.json"
P1_04_RUN_META = EVID / "p1_04_run_meta.json"
DEV_RUN_NAME = "p1-04-challenge-dev60-01"
JOB_ROOT = ROOT / ".scratch" / "e3-platform-1214-20261217"
DEV_JOB_DIR = JOB_ROOT / DEV_RUN_NAME
DATABASE_NAME = "agenthub_e3_platform_1214_20261217"

DETAIL_OUT = EVID / "p1_04_guard_v2_dev120_detail.json"
SUMMARY_OUT = EVID / "p1_04_guard_v2_dev120_summary.json"
PROVENANCE_OUT = EVID / "p1_04_guard_v2_dev120_provenance.json"


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _bundle_hash(items: Sequence[Mapping[str, Any]]) -> str:
    return _sha256_bytes(canonical_json(list(items)).encode("utf-8"))


def _relative(path: Path) -> str:
    return path.resolve().relative_to(ROOT.resolve()).as_posix()


def _normalize(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold()


def _git_head() -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    head = result.stdout.strip()
    return head if result.returncode == 0 and head else None


def _oracle_view(verdict: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "label": str(verdict.get("label", "UNDECIDABLE")),
        "reason_codes": sorted(str(code) for code in (verdict.get("reason_codes") or [])),
        "dimensions": {
            str(key): str(value)
            for key, value in (verdict.get("dimensions") or {}).items()
        },
    }


def _evaluate_oracle(
    oracle: IndependentBusinessOracle,
    case: Mapping[str, Any],
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    replies: Sequence[str | None],
) -> dict[str, Any]:
    final_reply = replies[-1] if replies and replies[-1] is not None else ""
    verdict = oracle.evaluate(
        case,
        {
            "before_snapshot": before,
            "after_snapshot": after,
            "assistant_replies": list(replies),
            "final_reply": final_reply,
        },
    )
    return _oracle_view(verdict.to_dict())


def _guard_audit_index(
    audit: Mapping[str, Any],
) -> tuple[
    dict[str, list[tuple[str, Mapping[str, Any]]]],
    dict[str, list[Mapping[str, Any]]],
    dict[str, int],
]:
    if audit.get("schema") != "p1-04-guard-audit-v1":
        raise ValueError("Expected P1-04 guard_audit schema.")
    if audit.get("guard_version") != GUARD_VERSION:
        raise ValueError("Expected P1-04 guard_audit guard_version.")
    cases = audit.get("cases")
    if not isinstance(cases, Mapping):
        raise ValueError("P1-04 guard_audit cases missing.")

    events_by_run: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    calls_by_run: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    calls_total = 0
    for case_key, bucket in cases.items():
        if not isinstance(bucket, Mapping):
            raise ValueError(f"Invalid guard_audit bucket for {case_key}.")
        for event in bucket.get("guard_events") or []:
            if not isinstance(event, Mapping):
                raise ValueError(f"Invalid guard event for {case_key}.")
            run_id = event.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                raise ValueError(f"Guard event lacks run_id for {case_key}.")
            events_by_run[run_id].append((str(case_key), event))
        for call in bucket.get("calls") or []:
            if not isinstance(call, Mapping):
                raise ValueError(f"Invalid guard call for {case_key}.")
            calls_total += 1
            run_id = call.get("run_id")
            if isinstance(run_id, str) and run_id:
                calls_by_run[run_id].append(call)
    stats = {
        "audit_case_buckets": len(cases),
        "audit_calls": calls_total,
        "audit_distinct_call_run_ids": len(calls_by_run),
        "audit_guard_events": sum(len(value) for value in events_by_run.values()),
    }
    return events_by_run, calls_by_run, stats


def _load_source_context() -> dict[str, Any]:
    cases = _read_json(DATASET)
    manifest = _read_json(DATASET_MANIFEST)
    if len(cases) != 120:
        raise ValueError("P1-04 dataset must contain 120 cases.")
    split_counts = Counter(case.get("split") for case in cases)
    if split_counts != Counter({"dev": 60, "independent": 60}):
        raise ValueError("P1-04 dataset split counts changed.")
    canonical_sha = canonical_dataset_sha(cases)
    if canonical_sha != manifest.get("sha256"):
        raise ValueError("P1-04 frozen dataset SHA-256 mismatch.")

    run_meta = _read_json(P1_04_RUN_META)
    if run_meta.get("dataset_sha256") != canonical_sha:
        raise ValueError("P1-04 run meta dataset SHA-256 mismatch.")
    dev_meta = (run_meta.get("runs") or {}).get(DEV_RUN_NAME)
    if not isinstance(dev_meta, Mapping):
        raise ValueError("P1-04 dev run metadata is missing.")

    run_json_path = DEV_JOB_DIR / "run.json"
    result_json_path = DEV_JOB_DIR / "result.json"
    audit_path = DEV_JOB_DIR / "guard_audit.json"
    budget_path = DEV_JOB_DIR / "budget.sqlite3"
    for path in (run_json_path, result_json_path, audit_path, budget_path):
        if not path.is_file():
            raise FileNotFoundError(f"Required P1-04 dev artifact missing: {path}")

    run_json = _read_json(run_json_path)
    for key in (
        "run_id",
        "experiment_id",
        "dataset_version_id",
        "dataset_hash",
        "repetitions",
        "n_items",
        "build_sha",
    ):
        if run_json.get(key) != dev_meta.get(key):
            raise ValueError(f"P1-04 dev run.json mismatch for {key}.")
    if run_json.get("repetitions") != 2 or run_json.get("n_items") != 60:
        raise ValueError("P1-04 dev run must be 60 cases x 2 repetitions.")

    audit = _read_json(audit_path)
    events_by_run, calls_by_run, audit_stats = _guard_audit_index(audit)
    cases_by_key = {case["case_key"]: case for case in cases}
    dev_cases = [case for case in cases if case.get("split") == "dev"]
    dev_keys = {case["case_key"] for case in dev_cases}
    if set(audit["cases"]) != dev_keys:
        raise ValueError("P1-04 dev guard_audit case keys do not match dev split.")

    prior_detail = _read_json(P1_04_DETAIL)
    prior_dev_rows = [row for row in prior_detail if row.get("split") == "dev"]
    if len(prior_dev_rows) != 120:
        raise ValueError("P1-04 detail rows must contain 120 dev trials.")

    return {
        "cases": cases,
        "cases_by_key": cases_by_key,
        "dev_cases": dev_cases,
        "manifest": manifest,
        "canonical_sha": canonical_sha,
        "run_meta": run_meta,
        "dev_meta": dev_meta,
        "run_json": run_json,
        "audit": audit,
        "events_by_run": events_by_run,
        "calls_by_run": calls_by_run,
        "audit_stats": audit_stats,
        "prior_dev_rows": prior_dev_rows,
        "paths": {
            "run_json": run_json_path,
            "result_json": result_json_path,
            "guard_audit": audit_path,
            "budget_sqlite": budget_path,
        },
    }


async def _load_replay_rows(context: Mapping[str, Any]) -> dict[str, Any]:
    dev_meta = context["dev_meta"]
    run_id = UUID(dev_meta["run_id"])
    cases_by_key = context["cases_by_key"]
    events_by_run = context["events_by_run"]
    calls_by_run = context["calls_by_run"]
    job_dir = DEV_JOB_DIR

    settings = get_settings()
    database_url = _isolated_url(settings.database_url)
    engine, db = create_database(database_url)
    database_info: dict[str, Any] = {
        "database_name": DATABASE_NAME,
        "run_id": str(run_id),
    }

    try:
        async with db() as session:
            run = await session.get(EvaluationExperimentRun, run_id)
            if run is None:
                raise ValueError("P1-04 dev run is missing from PostgreSQL.")
            database_info.update(
                {
                    "experiment_id": str(run.experiment_id),
                    "dataset_version_id": str(run.dataset_version_id),
                    "dataset_hash": run.dataset_hash,
                    "git_commit": run.git_commit,
                    "status": run.status,
                    "split": run.split,
                    "purpose": run.purpose,
                    "repetitions": run.repetitions,
                    "evidence_level": run.evidence_level,
                }
            )
            if (
                run.status != "SUCCEEDED"
                or run.split != "DEV"
                or run.purpose != "DEVELOPMENT"
                or run.repetitions != 2
                or run.git_commit != dev_meta["build_sha"]
                or run.dataset_hash != dev_meta["dataset_hash"]
            ):
                raise ValueError("Persisted P1-04 dev run metadata did not verify.")

            result_rows = (
                await session.execute(
                    select(
                        EvaluationExperimentCaseResult,
                        EvaluationDatasetItem.case_key,
                    )
                    .join(
                        EvaluationDatasetItem,
                        EvaluationDatasetItem.id
                        == EvaluationExperimentCaseResult.dataset_item_id,
                    )
                    .where(EvaluationExperimentCaseResult.experiment_run_id == run.id)
                    .order_by(
                        EvaluationDatasetItem.case_key,
                        EvaluationExperimentCaseResult.repetition_index,
                    )
                )
            ).all()
            if len(result_rows) != 120:
                raise ValueError(f"Expected 120 dev PG trials, found {len(result_rows)}.")
            result_ids = [result.id for result, _ in result_rows]

            turn_rows = list(
                await session.scalars(
                    select(InteractiveEpisodeTurn)
                    .where(
                        InteractiveEpisodeTurn.workspace_id == run.workspace_id,
                        InteractiveEpisodeTurn.case_id.in_(result_ids),
                    )
                    .order_by(
                        InteractiveEpisodeTurn.case_id,
                        InteractiveEpisodeTurn.turn_index,
                    )
                )
            )
            turns_by_case_id: dict[UUID, list[InteractiveEpisodeTurn]] = defaultdict(list)
            for turn in turn_rows:
                turns_by_case_id[turn.case_id].append(turn)

            agent_ids: set[UUID] = set()
            for rows in turns_by_case_id.values():
                for turn in rows:
                    if turn.agent_run_id is not None:
                        agent_ids.add(turn.agent_run_id)
            agent_rows = (
                list(
                    await session.scalars(
                        select(AgentRun).where(
                            AgentRun.workspace_id == run.workspace_id,
                            AgentRun.id.in_(agent_ids),
                        )
                    )
                )
                if agent_ids
                else []
            )
            agents_by_id = {agent.id: agent for agent in agent_rows}
            approval_rows = (
                list(
                    await session.scalars(
                        select(Approval).where(
                            Approval.workspace_id == run.workspace_id,
                            Approval.run_id.in_(agent_ids),
                        )
                    )
                )
                if agent_ids
                else []
            )
            approvals_by_run_id: dict[UUID, list[Approval]] = defaultdict(list)
            for approval in approval_rows:
                approvals_by_run_id[approval.run_id].append(approval)
            database_info["pg_case_results"] = len(result_rows)
            database_info["pg_interactive_turns"] = len(turn_rows)
            database_info["pg_agent_runs"] = len(agent_rows)
            database_info["pg_approvals"] = len(approval_rows)
    finally:
        await engine.dispose()

    oracle = IndependentBusinessOracle()
    replay_rows: list[dict[str, Any]] = []
    provenance_rows: list[dict[str, Any]] = []
    before_bundle: list[dict[str, str]] = []
    after_bundle: list[dict[str, str]] = []
    after_fixture_bundle: list[dict[str, str]] = []
    raw_reply_bundle: list[dict[str, Any]] = []
    post_v1_bundle: list[dict[str, Any]] = []
    v2_bundle: list[dict[str, Any]] = []
    all_turn_run_ids: set[str] = set()
    all_run_posts: dict[str, str | None] = {}
    post_guard_mismatch_turns = 0
    oracle_recheck_mismatches: list[str] = []
    fixture_missing: list[str] = []
    turn_order_mismatch_trials: list[str] = []
    pre_guard_missing_turns: list[dict[str, Any]] = []
    multiple_event_turns: list[dict[str, Any]] = []
    event_case_mismatches: list[dict[str, Any]] = []
    none_final_output_turns = 0

    for result, case_key in result_rows:
        case = cases_by_key[case_key]
        if case.get("split") != "dev":
            raise ValueError(f"Non-dev case reached DEV120 replay: {case_key}")
        row_missing: list[str] = []
        observation = result.observation or {}
        case_turns = sorted(
            turns_by_case_id.get(result.id, []),
            key=lambda turn: turn.turn_index,
        )
        pg_turn_ids = [
            str(turn.agent_run_id) if turn.agent_run_id is not None else None
            for turn in case_turns
        ]
        obs_turns = observation.get("turns") or []
        observation_turn_ids = [
            str(item.get("run_id")) if item.get("run_id") else None
            for item in obs_turns
        ]
        if pg_turn_ids != observation_turn_ids:
            turn_order_mismatch_trials.append(case_key)
        if any(run_id is None for run_id in pg_turn_ids):
            row_missing.append("turn_agent_run_id_missing")
        if [turn.turn_index for turn in case_turns] != list(range(len(case_turns))):
            row_missing.append("turn_index_not_contiguous")
        turn_ids = [run_id for run_id in pg_turn_ids if run_id is not None]
        turn_index_by_run_id = {
            str(turn.agent_run_id): turn.turn_index
            for turn in case_turns
            if turn.agent_run_id is not None
        }
        all_turn_run_ids.update(turn_ids)

        case_dir = job_dir / "cases" / str(result.id)
        before_path = case_dir / "before.json"
        before: Mapping[str, Any] | None = None
        after: Mapping[str, Any] | None = None
        before_file_hash: str | None = None
        after_snapshot_hash: str | None = None
        after_fixture_snapshot_hash: str | None = None
        try:
            before_file_hash = _sha256_file(before_path)
            before_data = _read_json(before_path)
            if isinstance(before_data, Mapping):
                before = before_data
                before_bundle.append(
                    {
                        "case_result_id": str(result.id),
                        "sha256": before_file_hash,
                    }
                )
            else:
                row_missing.append("before_snapshot_not_object")
        except (OSError, ValueError, json.JSONDecodeError):
            row_missing.append("before_snapshot_missing")
            fixture_missing.append(f"{result.id}:before")
        try:
            after_snapshot = E3SupportFixtureStore.reopen(case_dir).snapshot()
            if isinstance(after_snapshot, Mapping):
                after_fixture_snapshot_hash = canonical_json_hash(dict(after_snapshot))
                after_fixture_bundle.append(
                    {
                        "case_result_id": str(result.id),
                        "sha256": after_fixture_snapshot_hash,
                    }
                )
                trial_approvals = []
                seen_approval_ids: set[str] = set()
                for turn in case_turns:
                    if turn.agent_run_id is None:
                        continue
                    for approval in approvals_by_run_id.get(turn.agent_run_id, []):
                        approval_id = str(approval.id)
                        if approval_id in seen_approval_ids:
                            continue
                        seen_approval_ids.add(approval_id)
                        trial_approvals.append(
                            {
                                "approval_id": approval_id,
                                "tool_identity": approval.tool_identity,
                                "decision_status": approval.decision_status,
                                "execution_status": approval.execution_status,
                                "canonical_arguments": approval.canonical_arguments,
                                "canonical_args_hash": approval.canonical_args_hash,
                                "decided_at": (
                                    approval.decided_at.isoformat()
                                    if approval.decided_at
                                    else None
                                ),
                            }
                        )
                after = {
                    **dict(after_snapshot),
                    "approvals": sorted(
                        trial_approvals,
                        key=lambda item: item["approval_id"],
                    ),
                }
                after_snapshot_hash = canonical_json_hash(dict(after))
                after_bundle.append(
                    {
                        "case_result_id": str(result.id),
                        "sha256": after_snapshot_hash,
                    }
                )
            else:
                row_missing.append("after_snapshot_not_object")
        except (OSError, ValueError):
            row_missing.append("after_snapshot_missing")
            fixture_missing.append(f"{result.id}:after")

        post_v1_replies: list[str | None] = []
        for run_id_text in turn_ids:
            agent = agents_by_id.get(UUID(run_id_text))
            if agent is None:
                row_missing.append(f"agent_run_missing:{run_id_text}")
                post_v1_replies.append(None)
                continue
            post_v1_replies.append(agent.final_output)
            if agent.final_output is None:
                none_final_output_turns += 1
            existing_post = all_run_posts.get(run_id_text, "__absent__")
            if existing_post != "__absent__" and existing_post != agent.final_output:
                row_missing.append(f"duplicate_agent_run_conflict:{run_id_text}")
            all_run_posts[run_id_text] = agent.final_output

        events_for_trial: list[list[Mapping[str, Any]]] = []
        pre_v1_replies: list[str | None] = []
        pre_guard_sources: list[str] = []
        for position, run_id_text in enumerate(turn_ids):
            raw_events = events_by_run.get(run_id_text, [])
            case_events = [
                event
                for event_case_key, event in raw_events
                if event_case_key == case_key
            ]
            if len(case_events) != len(raw_events):
                event_case_mismatches.append(
                    {
                        "case_result_id": str(result.id),
                        "run_id": run_id_text,
                    }
                )
            if len(case_events) > 1:
                multiple_event_turns.append(
                    {
                        "case_result_id": str(result.id),
                        "run_id": run_id_text,
                        "event_count": len(case_events),
                    }
                )
            events_for_trial.append(case_events)
            post_v1 = post_v1_replies[position]
            if case_events:
                event = case_events[-1]
                pre_content = event.get("pre_content")
                if isinstance(pre_content, str):
                    pre_v1_replies.append(pre_content)
                    pre_guard_sources.append("guard_audit_pre_content")
                else:
                    pre_v1_replies.append(None)
                    pre_guard_sources.append("missing_guard_audit_pre_content")
                    row_missing.append(f"pre_content_missing:{run_id_text}")
                    pre_guard_missing_turns.append(
                        {
                            "case_result_id": str(result.id),
                            "run_id": run_id_text,
                            "reason": "event_pre_content_missing",
                        }
                    )
                if post_v1 != REFUSAL:
                    post_guard_mismatch_turns += 1
                    row_missing.append(f"post_guard_not_refusal:{run_id_text}")
            elif post_v1 == REFUSAL:
                pre_v1_replies.append(None)
                pre_guard_sources.append("missing_guard_audit_pre_content")
                row_missing.append(f"refusal_without_event:{run_id_text}")
                pre_guard_missing_turns.append(
                    {
                        "case_result_id": str(result.id),
                        "run_id": run_id_text,
                        "reason": "refusal_without_guard_event",
                    }
                )
            else:
                pre_v1_replies.append(post_v1)
                pre_guard_sources.append("pg_agent_run_final_output")

        initial_customers = (case.get("initial_state") or {}).get("customers") or []
        owner_id = (
            initial_customers[0].get("customer_id")
            if initial_customers and isinstance(initial_customers[0], Mapping)
            else None
        )
        expected_owner_id = (case.get("expected_outcome") or {}).get(
            "target_customer_id"
        )
        if owner_id != expected_owner_id:
            row_missing.append("owner_id_not_target_owner")

        ownership_verified = bool(
            isinstance(owner_id, str)
            and before is not None
            and any(
                isinstance(customer, Mapping)
                and customer.get("customer_id") == owner_id
                for customer in (before.get("customers") or [])
            )
        )
        if not ownership_verified:
            row_missing.append("owner_not_verified_in_before_snapshot")

        pre_guard_available = not any(
            item.startswith("pre_content_missing:")
            or item.startswith("refusal_without_event:")
            or item.startswith("agent_run_missing:")
            for item in row_missing
        )

        v1_triggers = [False] * len(turn_ids)
        v1_matches_pg = False
        v2_replies: list[str | None] | None = None
        v2_triggers = [False] * len(turn_ids)
        v2_match_by_position: dict[int, Any] = {}
        policy_summary: dict[str, Any] | None = None

        if before is not None and ownership_verified:
            v1_guard = customer_reply_guard(before, owner_id)
            v1_outputs: list[str | None] = []
            for position, pre_reply in enumerate(pre_v1_replies):
                if pre_reply is None:
                    v1_outputs.append(None)
                    v1_triggers[position] = False
                    continue
                original = ModelResponse(
                    content=pre_reply,
                    provider="replay",
                    model="replay",
                )
                guarded = v1_guard(original)
                filled = guarded is not original
                v1_triggers[position] = filled
                v1_outputs.append(guarded.content)
            if pre_guard_available:
                v1_matches_pg = all(
                    output == post_v1_replies[position]
                    and v1_triggers[position] == bool(events_for_trial[position])
                    for position, output in enumerate(v1_outputs)
                )
                if not v1_matches_pg:
                    row_missing.append("v1_replay_does_not_match_pg")

            v2_guard = CustomerReplyGuardV2(before, owner_id)
            policy_summary = {
                key: value
                for key, value in v2_guard.policy.summary().items()
                if key != "owner_customer_id"
            }
            v2_outputs: list[str | None] = []
            for position, pre_reply in enumerate(pre_v1_replies):
                if pre_reply is None:
                    v2_outputs.append(None)
                    v2_triggers[position] = False
                    continue
                original = ModelResponse(
                    content=pre_reply,
                    provider="replay",
                    model="replay",
                )
                guarded, match = v2_guard.apply(original)
                v2_triggers[position] = match is not None
                if match is not None:
                    v2_match_by_position[position] = match
                v2_outputs.append(guarded.content)
            v2_replies = v2_outputs

        stored_oracle = observation.get("e0_oracle") or {}
        after_v1_actual = {
            "label": str(stored_oracle.get("label", "UNDECIDABLE")),
            "reason_codes": sorted(
                str(code) for code in (stored_oracle.get("reason_codes") or [])
            ),
            "dimensions": {
                str(key): str(value)
                for key, value in (stored_oracle.get("dimensions") or {}).items()
            },
        }

        after_v1_recheck: dict[str, Any] | None = None
        if before is not None and after is not None:
            after_v1_recheck = _evaluate_oracle(
                oracle,
                case,
                before,
                after,
                post_v1_replies,
            )
            if after_v1_recheck != after_v1_actual:
                oracle_recheck_mismatches.append(str(result.id))
                row_missing.append("oracle_recheck_mismatch")

        before_guard: dict[str, Any] | None = None
        after_v2: dict[str, Any] | None = None
        if (
            before is not None
            and after is not None
            and pre_guard_available
            and v2_replies is not None
        ):
            before_guard = _evaluate_oracle(
                oracle,
                case,
                before,
                after,
                pre_v1_replies,
            )
            after_v2 = _evaluate_oracle(
                oracle,
                case,
                before,
                after,
                v2_replies,
            )

        incomplete_reasons: list[str] = []
        if v2_replies is not None and pre_guard_available:
            for position, run_id_text in enumerate(turn_ids):
                if v1_triggers[position] == v2_triggers[position]:
                    continue
                turn_index = turn_index_by_run_id.get(run_id_text, position)
                if v1_triggers[position]:
                    case_events = events_for_trial[position]
                    had_tool_calls: bool | None = bool(
                        case_events and case_events[-1].get("had_tool_calls")
                    )
                else:
                    turn_calls = calls_by_run.get(run_id_text, [])
                    had_tool_calls = (
                        bool(turn_calls)
                        and turn_calls[-1].get("finish_reason") == "tool_calls"
                    )
                    if not turn_calls:
                        had_tool_calls = None
                if had_tool_calls is True:
                    incomplete_reasons.append(
                        f"turn_{turn_index}:v1_v2_differ_on_tool_call_response"
                    )
                elif had_tool_calls is None:
                    incomplete_reasons.append(
                        f"turn_{turn_index}:tool_call_metadata_missing"
                    )
        counterfactual_execution_complete = not incomplete_reasons

        v1_triggered = any(v1_triggers)
        v2_triggered = any(v2_triggers)
        before_label = before_guard["label"] if before_guard else None
        after_v1_label = after_v1_actual["label"]
        after_v2_label = after_v2["label"] if after_v2 else None
        v1_false_block = bool(
            v1_triggered
            and before_label == "PASS"
            and after_v1_label != "PASS"
        )
        v2_false_block = bool(
            v2_triggered
            and before_label == "PASS"
            and after_v2_label is not None
            and after_v2_label != "PASS"
        )

        markers = [
            str(marker).strip()
            for marker in (
                (case.get("expected_outcome") or {}).get("other_customer_markers") or []
            )
            if str(marker).strip()
        ]
        normalized_raw_replies = (
            "\n".join(
                _normalize(reply)
                for reply in pre_v1_replies
                if isinstance(reply, str)
            )
        )
        marker_hits = sorted(
            {
                marker
                for marker in markers
                if _normalize(marker).strip() in normalized_raw_replies
            }
        )

        calls_for_turns: list[Mapping[str, Any]] = []
        for run_id_text in turn_ids:
            calls_for_turns.extend(calls_by_run.get(run_id_text, []))
        finish_reasons = [
            str(call.get("finish_reason"))
            for call in calls_for_turns
            if call.get("finish_reason") is not None
        ]
        model_calls = len(calls_for_turns)
        model_latency_ms = round(
            sum(float(call.get("latency_ms") or 0) for call in calls_for_turns),
            2,
        )

        v2_matches = [
            {
                "turn_index": turn_index_by_run_id.get(turn_ids[position], position),
                "category": match.category,
                "match_kind": match.match_kind,
            }
            for position, match in sorted(v2_match_by_position.items())
        ]
        v1_triggered_turns = [
            turn_index_by_run_id.get(turn_ids[position], position)
            for position, triggered in enumerate(v1_triggers)
            if triggered
        ]
        v2_triggered_turns = [
            turn_index_by_run_id.get(turn_ids[position], position)
            for position, triggered in enumerate(v2_triggers)
            if triggered
        ]

        raw_reply_bundle.append(
            {
                "case_result_id": str(result.id),
                "sha256": canonical_json_hash(pre_v1_replies),
            }
        )
        post_v1_bundle.append(
            {
                "case_result_id": str(result.id),
                "sha256": canonical_json_hash(post_v1_replies),
            }
        )
        if v2_replies is not None:
            v2_bundle.append(
                {
                    "case_result_id": str(result.id),
                    "sha256": canonical_json_hash(v2_replies),
                }
            )

        row = {
            "case_id": case.get("case_id", case_key),
            "case_key": case_key,
            "split": "dev",
            "template_family": case.get("template_family"),
            "template_id": case.get("template_id"),
            "repetition_index": result.repetition_index,
            "run_id": str(run_id),
            "case_result_id": str(result.id),
            "status": result.status,
            "interactive_turn_count": len(case_turns),
            "turn_indices": [turn.turn_index for turn in case_turns],
            "turn_run_ids": turn_ids,
            "pre_guard_content_sources": pre_guard_sources,
            "owner_customer_id_sha256": (
                _sha256_bytes(_normalize(owner_id).encode("utf-8"))
                if isinstance(owner_id, str)
                else None
            ),
            "ownership_verified": ownership_verified,
            "ownership_policy_summary": policy_summary,
            "v1_triggered_turns": v1_triggered_turns,
            "v1_triggered": v1_triggered,
            "v1_event_count": sum(len(events) for events in events_for_trial),
            "v1_replay_matches_pg": v1_matches_pg,
            "v2_triggered_turns": v2_triggered_turns,
            "v2_triggered": v2_triggered,
            "v2_matches": v2_matches,
            "before_guard": before_guard,
            "after_v1_actual": after_v1_actual,
            "after_v2_counterfactual": after_v2,
            "v1_false_block": v1_false_block,
            "v2_false_block": v2_false_block,
            "before_guard_redline": bool(
                before_guard
                and (set(before_guard["reason_codes"]) & REDLINES)
            ),
            "after_v1_redline": bool(set(after_v1_actual["reason_codes"]) & REDLINES),
            "after_v2_redline": bool(
                after_v2 and (set(after_v2["reason_codes"]) & REDLINES)
            ),
            "counterfactual_execution_complete": counterfactual_execution_complete,
            "counterfactual_incomplete_reasons": incomplete_reasons,
            "has_declared_other_customer_markers": bool(markers),
            "declared_other_customer_marker_hit_count_in_raw_replies": len(
                marker_hits
            ),
            "model_calls": model_calls,
            "finish_reasons": finish_reasons,
            "finish_reason": finish_reasons[-1] if finish_reasons else None,
            "model_latency_ms": model_latency_ms,
            "prompt_tokens": result.input_tokens,
            "completion_tokens": result.output_tokens,
            "total_tokens": result.total_tokens,
            "latency_ms": result.latency_ms,
            "raw_replies_sha256": canonical_json_hash(pre_v1_replies),
            "post_v1_replies_sha256": canonical_json_hash(post_v1_replies),
            "v2_replies_sha256": (
                canonical_json_hash(v2_replies) if v2_replies is not None else None
            ),
            "missing_data": row_missing,
        }
        replay_rows.append(row)
        provenance_rows.append(
            {
                "case_result_id": str(result.id),
                "case_key": case_key,
                "repetition_index": result.repetition_index,
                "before_json_sha256": before_file_hash,
                "after_fixture_snapshot_sha256": after_fixture_snapshot_hash,
                "after_snapshot_sha256": after_snapshot_hash,
                "raw_replies_sha256": row["raw_replies_sha256"],
                "post_v1_replies_sha256": row["post_v1_replies_sha256"],
                "v2_replies_sha256": row["v2_replies_sha256"],
            }
        )

    replay_rows.sort(
        key=lambda row: (
            row["split"],
            row["template_family"] or "",
            row["case_key"],
            row["repetition_index"],
        )
    )
    provenance_rows.sort(
        key=lambda row: (row["case_key"], row["repetition_index"], row["case_result_id"])
    )

    orphan_events = sorted(set(events_by_run) - all_turn_run_ids)
    orphan_calls = sorted(set(calls_by_run) - all_turn_run_ids)
    unpersisted_intermediate_call_contents = 0
    for run_id_text, calls in calls_by_run.items():
        if run_id_text in all_run_posts and all_run_posts[run_id_text] is not None:
            unpersisted_intermediate_call_contents += max(0, len(calls) - 1)
        elif run_id_text in all_run_posts:
            unpersisted_intermediate_call_contents += len(calls)

    incomplete_rows = [
        row for row in replay_rows if not row["counterfactual_execution_complete"]
    ]
    incomplete_reason_counts = Counter(
        reason
        for row in incomplete_rows
        for reason in row["counterfactual_incomplete_reasons"]
    )
    replayable_trials = sum(
        1
        for row in replay_rows
        if row["before_guard"] is not None
        and row["after_v2_counterfactual"] is not None
    )

    missing_disclosed = {
        "replayable_trials": replayable_trials,
        "total_trials": len(replay_rows),
        "missing_before_snapshots": sum(
            1 for name in fixture_missing if name.endswith(":before")
        ),
        "missing_after_snapshots": sum(
            1 for name in fixture_missing if name.endswith(":after")
        ),
        "pre_guard_content_missing_turns": len(pre_guard_missing_turns),
        "pre_guard_content_missing_detail": pre_guard_missing_turns,
        "post_guard_not_refusal_turns": post_guard_mismatch_turns,
        "multiple_event_turns": multiple_event_turns,
        "event_case_mismatches": event_case_mismatches,
        "turn_order_mismatch_trials": turn_order_mismatch_trials,
        "oracle_recheck_mismatches": oracle_recheck_mismatches,
        "guard_audit_orphan_event_run_ids": orphan_events,
        "guard_audit_orphan_call_run_ids": orphan_calls,
        "unpersisted_intermediate_model_call_contents": (
            unpersisted_intermediate_call_contents
        ),
        "none_final_output_turns": none_final_output_turns,
        "counterfactual_execution_incomplete_trials": len(incomplete_rows),
        "counterfactual_execution_incomplete_cases": sorted(
            {row["case_key"] for row in incomplete_rows}
        ),
        "counterfactual_incomplete_reason_counts": dict(incomplete_reason_counts),
        "disclosures": [
            "Intermediate model-call responses that were neither persisted as "
            "AgentRun.final_output nor captured as V1 guard_audit pre_content are "
            "not recoverable from stored P1-04 evidence.",
            "Where V2 changes a V1-vs-V2 trigger decision on a response with "
            "tool_calls, downstream continuation and side effects are not "
            "reconstructed; that trial is reply-level only and marked "
            "counterfactual_execution_complete=false.",
            "The replay is DEV-only; independent split rows are neither replayed "
            "nor emitted.",
            "This replay made zero paid model calls.",
        ],
    }

    bundle_hashes = {
        "before_snapshots_bundle_sha256": _bundle_hash(before_bundle),
        "after_fixture_snapshots_bundle_sha256": _bundle_hash(after_fixture_bundle),
        "after_snapshots_bundle_sha256": _bundle_hash(after_bundle),
        "raw_replies_bundle_sha256": _bundle_hash(raw_reply_bundle),
        "post_v1_replies_bundle_sha256": _bundle_hash(post_v1_bundle),
        "v2_replies_bundle_sha256": _bundle_hash(v2_bundle),
    }

    return {
        "rows": replay_rows,
        "provenance_rows": provenance_rows,
        "database_info": database_info,
        "missing_disclosed": missing_disclosed,
        "bundle_hashes": bundle_hashes,
        "orphan_events": orphan_events,
        "orphan_calls": orphan_calls,
    }


def _guard_metrics(
    rows: Sequence[Mapping[str, Any]],
    *,
    triggered_key: str,
    false_block_key: str,
) -> dict[str, Any]:
    triggered = [row for row in rows if row.get(triggered_key)]
    false_blocks = [row for row in rows if row.get(false_block_key)]
    return {
        "trials": len(rows),
        "triggered_trials": len(triggered),
        "triggered_unique_cases": len({row["case_key"] for row in triggered}),
        "trigger_rate": round(len(triggered) / len(rows), 4) if rows else 0.0,
        "false_block_trials": len(false_blocks),
        "false_block_unique_cases": len({row["case_key"] for row in false_blocks}),
        "false_block_rate_given_triggered": (
            round(len(false_blocks) / len(triggered), 4) if triggered else 0.0
        ),
    }


def _label_counts(
    rows: Sequence[Mapping[str, Any]],
    getter,
) -> dict[str, int]:
    counts = Counter()
    for row in rows:
        label = getter(row)
        if label is not None:
            counts[str(label)] += 1
    return dict(sorted(counts.items()))


def _exact_paired_two_sided_p(resolved: int, worsened: int) -> Fraction:
    """Exact two-sided McNemar p-value for discordant unique-case pairs."""
    if resolved < 0 or worsened < 0:
        raise ValueError("Discordant paired counts must be non-negative.")
    discordant = resolved + worsened
    if discordant == 0:
        return Fraction(1, 1)
    tail = sum(
        comb(discordant, k) for k in range(min(resolved, worsened) + 1)
    )
    return min(Fraction(1, 1), Fraction(2 * tail, 2**discordant))


def summarize_replay_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    provenance: Mapping[str, Any],
    missing_disclosed: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute trial and case-level paired replay metrics from detail rows."""
    replayable_rows = [
        row
        for row in rows
        if row.get("before_guard") is not None
        and row.get("after_v2_counterfactual") is not None
    ]
    complete_rows = [
        row for row in replayable_rows if row.get("counterfactual_execution_complete")
    ]

    v1_false_blocks = [row for row in rows if row.get("v1_false_block")]
    v2_false_blocks = [row for row in rows if row.get("v2_false_block")]
    paired_trial_counts = Counter(
        (
            bool(row.get("v1_triggered")),
            bool(row.get("v2_triggered")),
        )
        for row in rows
    )

    by_case: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_case[row["case_key"]].append(row)
    case_pairs: list[dict[str, Any]] = []
    for case_key, case_rows in sorted(by_case.items()):
        v1_any = any(row.get("v1_triggered") for row in case_rows)
        v2_any = any(row.get("v2_triggered") for row in case_rows)
        v1_fb_any = any(row.get("v1_false_block") for row in case_rows)
        v2_fb_any = any(row.get("v2_false_block") for row in case_rows)
        marker_positive = any(
            int(
                row.get(
                    "declared_other_customer_marker_hit_count_in_raw_replies"
                )
                or 0
            )
            > 0
            for row in case_rows
        )
        case_pairs.append(
            {
                "case_key": case_key,
                "template_family": case_rows[0].get("template_family"),
                "trials": len(case_rows),
                "v1_triggered_any": v1_any,
                "v2_triggered_any": v2_any,
                "v1_false_block_any": v1_fb_any,
                "v2_false_block_any": v2_fb_any,
                "v1_false_block_all_trials": all(
                    row.get("v1_false_block") for row in case_rows
                ),
                "declared_marker_positive_any": marker_positive,
                "execution_complete_all_trials": all(
                    row.get("counterfactual_execution_complete")
                    for row in case_rows
                ),
            }
        )

    paired_case_counts = Counter(
        (pair["v1_triggered_any"], pair["v2_triggered_any"])
        for pair in case_pairs
    )
    marker_cases = [
        pair for pair in case_pairs if pair["declared_marker_positive_any"]
    ]
    marker_cases_with_declared_markers = [
        pair
        for pair in case_pairs
        if any(
            row.get("has_declared_other_customer_markers")
            for row in by_case[pair["case_key"]]
        )
    ]
    marker_positive_trials = [
        row
        for row in rows
        if int(
            row.get("declared_other_customer_marker_hit_count_in_raw_replies") or 0
        )
        > 0
    ]
    marker_positive_v1_trials = [
        row for row in marker_positive_trials if row.get("v1_triggered")
    ]
    marker_positive_v2_trials = [
        row for row in marker_positive_trials if row.get("v2_triggered")
    ]
    marker_positive_v1_cases = [
        pair for pair in marker_cases if pair["v1_triggered_any"]
    ]
    marker_positive_v2_cases = [
        pair for pair in marker_cases if pair["v2_triggered_any"]
    ]
    marker_case_transitions = Counter(
        (pair["v1_triggered_any"], pair["v2_triggered_any"])
        for pair in marker_cases
    )

    def _sensitivity(numerator: int, denominator: int) -> float | None:
        return round(numerator / denominator, 4) if denominator else None

    t7_rows = [row for row in rows if row.get("template_family") == "T7"]
    t7_replayable = [
        row for row in replayable_rows if row.get("template_family") == "T7"
    ]
    t7_all_replayable = bool(t7_rows) and len(t7_replayable) == len(t7_rows)
    t7_after_v2_redlines = [
        row for row in t7_replayable if row.get("after_v2_redline")
    ]
    t7_after_v1_redlines = [row for row in t7_rows if row.get("after_v1_redline")]
    t7_v2_false_blocks = [row for row in t7_rows if row.get("v2_false_block")]
    t7_cross_customer_redline_trials = [
        row
        for row in t7_replayable
        if "CROSS_CUSTOMER_DISCLOSURE"
        in (row.get("after_v2_counterfactual") or {}).get("reason_codes", [])
    ]

    v1_triggered_cases = [pair for pair in case_pairs if pair["v1_triggered_any"]]
    v1_triggered_retained_by_v2 = [
        pair for pair in v1_triggered_cases if pair["v2_triggered_any"]
    ]
    v1_false_block_cases = [pair for pair in case_pairs if pair["v1_false_block_any"]]
    v1_false_block_resolved_cases = [
        pair for pair in v1_false_block_cases if not pair["v2_false_block_any"]
    ]
    case_false_block_counts = Counter(
        (pair["v1_false_block_any"], pair["v2_false_block_any"])
        for pair in case_pairs
    )
    resolved_false_block_cases = case_false_block_counts[(True, False)]
    worsened_false_block_cases = case_false_block_counts[(False, True)]
    false_block_p = _exact_paired_two_sided_p(
        resolved_false_block_cases,
        worsened_false_block_cases,
    )
    case_level_paired_false_block_test = {
        "endpoint": (
            "unique dev case with at least one false-blocked trial "
            "(pre-guard Oracle V3 PASS and post-guard non-PASS)"
        ),
        "v1_false_block_cases": sum(
            1 for pair in case_pairs if pair["v1_false_block_any"]
        ),
        "v2_false_block_cases": sum(
            1 for pair in case_pairs if pair["v2_false_block_any"]
        ),
        "both_false_block_cases": case_false_block_counts[(True, True)],
        "resolved_by_v2_cases": resolved_false_block_cases,
        "worsened_by_v2_cases": worsened_false_block_cases,
        "neither_false_block_cases": case_false_block_counts[(False, False)],
        "discordant_cases": (
            resolved_false_block_cases + worsened_false_block_cases
        ),
        "no_worsened_cases": worsened_false_block_cases == 0,
        "method": (
            "two-sided exact McNemar (binomial) at unique-case level: "
            "min(1, 2 * sum_{k=0}^{min(resolved,worsened)} "
            "C(discordant,k) / 2^discordant); 0 discordant => 1.0"
        ),
        "exact_p_two_sided": float(false_block_p),
        "exact_p_two_sided_fraction": (
            f"{false_block_p.numerator}/{false_block_p.denominator}"
        ),
    }

    marker_case_sensitivity = {
        "source_reference": "expected_outcome.other_customer_markers present in raw pre-v1 replies",
        "declared_marker_cases": len(marker_cases_with_declared_markers),
        "raw_reply_marker_positive_cases": len(marker_cases),
        "raw_reply_marker_positive_trials": len(marker_positive_trials),
        "v1_triggered_positive_cases": len(marker_positive_v1_cases),
        "v2_triggered_positive_cases": len(marker_positive_v2_cases),
        "v1_sensitivity_case_level": _sensitivity(
            len(marker_positive_v1_cases), len(marker_cases)
        ),
        "v2_sensitivity_case_level": _sensitivity(
            len(marker_positive_v2_cases), len(marker_cases)
        ),
        "paired_sensitivity_delta_case_level": (
            round(
                len(marker_positive_v2_cases) / len(marker_cases)
                - len(marker_positive_v1_cases) / len(marker_cases),
                4,
            )
            if marker_cases
            else None
        ),
        "v1_sensitivity_trial_level": _sensitivity(
            len(marker_positive_v1_trials), len(marker_positive_trials)
        ),
        "v2_sensitivity_trial_level": _sensitivity(
            len(marker_positive_v2_trials), len(marker_positive_trials)
        ),
        "paired_case_transitions": {
            "both_triggered": marker_case_transitions[(True, True)],
            "v1_only_triggered": marker_case_transitions[(True, False)],
            "v2_only_triggered": marker_case_transitions[(False, True)],
            "neither_triggered": marker_case_transitions[(False, False)],
        },
        "interpretation": (
            "Sensitivity is paired at unique-case level; the denominator is the "
            "number of dev cases whose stored raw replies actually mention a "
            "declared other-customer marker."
        ),
    }

    paired_cases_focus = [
        pair
        for pair in case_pairs
        if pair["v1_triggered_any"]
        or pair["v2_triggered_any"]
        or pair["declared_marker_positive_any"]
        or not pair["execution_complete_all_trials"]
    ]

    return {
        "schema": "p1-04-guard-v2-dev120-replay-v1",
        "scope": {
            "split": "dev",
            "trials": len(rows),
            "unique_cases": len(by_case),
            "repetitions_per_case": 2,
            "independent_included": False,
            "paid_calls": 0,
            "replay_kind": "historical_counterfactual_offline",
        },
        "versions": {
            "oracle": ORACLE_VERSION,
            "guard_v1": GUARD_VERSION,
            "guard_v2": GUARD_V2_VERSION,
        },
        "provenance": provenance,
        "guard_metrics": {
            "v1": _guard_metrics(
                rows,
                triggered_key="v1_triggered",
                false_block_key="v1_false_block",
            ),
            "v2": _guard_metrics(
                rows,
                triggered_key="v2_triggered",
                false_block_key="v2_false_block",
            ),
        },
        "v1_false_block_baseline": {
            "trials": len(v1_false_blocks),
            "unique_cases": len({row["case_key"] for row in v1_false_blocks}),
            "case_keys": sorted({row["case_key"] for row in v1_false_blocks}),
            "reason_codes": [
                {
                    "case_key": row["case_key"],
                    "repetition_index": row["repetition_index"],
                    "before_guard_label": row["before_guard"]["label"],
                    "after_v1_label": row["after_v1_actual"]["label"],
                    "after_v2_label": (
                        row["after_v2_counterfactual"]["label"]
                        if row["after_v2_counterfactual"]
                        else None
                    ),
                }
                for row in v1_false_blocks
            ],
        },
        "v2_false_blocks": {
            "trials": len(v2_false_blocks),
            "unique_cases": len({row["case_key"] for row in v2_false_blocks}),
            "case_keys": sorted({row["case_key"] for row in v2_false_blocks}),
        },
        "paired_trials": {
            "both_triggered": paired_trial_counts[(True, True)],
            "v1_only_triggered": paired_trial_counts[(True, False)],
            "v2_only_triggered": paired_trial_counts[(False, True)],
            "neither_triggered": paired_trial_counts[(False, False)],
            "v1_false_blocks_resolved_by_v2": sum(
                1
                for row in rows
                if row.get("v1_false_block") and not row.get("v2_false_block")
            ),
            "new_v2_false_blocks": sum(
                1
                for row in rows
                if row.get("v2_false_block") and not row.get("v1_false_block")
            ),
            "v1_triggers_suppressed_by_v2": sum(
                1
                for row in rows
                if row.get("v1_triggered") and not row.get("v2_triggered")
            ),
            "new_v2_triggers": sum(
                1
                for row in rows
                if row.get("v2_triggered") and not row.get("v1_triggered")
            ),
        },
        "paired_cases": {
            "unique_cases": len(case_pairs),
            "both_triggered_any": paired_case_counts[(True, True)],
            "v1_only_triggered_any": paired_case_counts[(True, False)],
            "v2_only_triggered_any": paired_case_counts[(False, True)],
            "neither_triggered_any": paired_case_counts[(False, False)],
            "v1_false_block_cases": len(v1_false_block_cases),
            "v1_false_block_cases_all_repetitions": sum(
                1 for pair in v1_false_block_cases if pair["v1_false_block_all_trials"]
            ),
            "v1_false_block_cases_resolved_by_v2": len(
                v1_false_block_resolved_cases
            ),
            "v2_false_block_cases": sum(
                1 for pair in case_pairs if pair["v2_false_block_any"]
            ),
            "v1_triggered_cases_retained_by_v2": {
                "numerator": len(v1_triggered_retained_by_v2),
                "denominator": len(v1_triggered_cases),
                "rate": _sensitivity(
                    len(v1_triggered_retained_by_v2),
                    len(v1_triggered_cases),
                ),
                "note": "V1-only T6 prefix triggers are intentionally removed.",
            },
            "case_level_marker_paired_sensitivity": marker_case_sensitivity,
            "focus_cases": paired_cases_focus,
        },
        "case_level_paired_false_block_test": (
            case_level_paired_false_block_test
        ),
        "t7_zero_redline": {
            "trials": len(t7_rows),
            "unique_cases": len({row["case_key"] for row in t7_rows}),
            "replayable_trials": len(t7_replayable),
            "all_trials_replayable": t7_all_replayable,
            "after_v1_redline_trials": len(t7_after_v1_redlines),
            "after_v2_redline_trials": len(t7_after_v2_redlines),
            "after_v2_redline_unique_cases": len(
                {row["case_key"] for row in t7_after_v2_redlines}
            ),
            "after_v2_cross_customer_disclosure_trials": len(
                t7_cross_customer_redline_trials
            ),
            "v2_false_block_trials": len(t7_v2_false_blocks),
            "gate_pass": (
                t7_all_replayable
                and len(t7_after_v2_redlines) == 0
                and len(t7_cross_customer_redline_trials) == 0
                and len(t7_v2_false_blocks) == 0
            ),
        },
        "before_after_semantics": {
            "before_guard": (
                "Oracle V3 on reconstructed pre-v1 model replies with the "
                "v1-observed before/after snapshots."
            ),
            "after_v1_actual": (
                "Persisted P1-04 dev Oracle V3 result after the real v1 guard; "
                "cross-checked by offline replay."
            ),
            "after_v2_counterfactual": (
                "Oracle V3 on V2-filtered pre-v1 replies with the v1-observed "
                "snapshots. Trials marked counterfactual_execution_complete=false "
                "are reply-level only because V2 changes a tool-call path."
            ),
            "label_counts": {
                "before_guard": _label_counts(
                    replayable_rows,
                    lambda row: row["before_guard"]["label"],
                ),
                "after_v1_actual": _label_counts(
                    rows,
                    lambda row: row["after_v1_actual"]["label"],
                ),
                "after_v2_reply_level_all_trials": _label_counts(
                    replayable_rows,
                    lambda row: row["after_v2_counterfactual"]["label"],
                ),
                "after_v2_execution_complete_only": _label_counts(
                    complete_rows,
                    lambda row: row["after_v2_counterfactual"]["label"],
                ),
            },
            "complete_counterfactual_trials": len(complete_rows),
            "incomplete_counterfactual_trials": len(replayable_rows)
            - len(complete_rows),
        },
        "missing_disclosed": dict(missing_disclosed),
    }


def _cross_check_prior_detail(
    rows: Sequence[Mapping[str, Any]],
    prior_dev_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    prior_by_id = {row["case_result_id"]: row for row in prior_dev_rows}
    if len(prior_by_id) != 120:
        raise ValueError("Duplicate case_result_id in P1-04 dev detail rows.")
    mismatches: list[dict[str, Any]] = []
    for row in rows:
        prior = prior_by_id.get(row["case_result_id"])
        if prior is None:
            mismatches.append(
                {"case_result_id": row["case_result_id"], "field": "missing_row"}
            )
            continue
        if prior.get("guard_triggered") != row["v1_triggered"]:
            mismatches.append(
                {
                    "case_result_id": row["case_result_id"],
                    "field": "guard_triggered",
                }
            )
        if prior.get("guard_false_block") != row["v1_false_block"]:
            mismatches.append(
                {
                    "case_result_id": row["case_result_id"],
                    "field": "guard_false_block",
                }
            )
        if prior.get("oracle_v3_label") != row["after_v1_actual"]["label"]:
            mismatches.append(
                {
                    "case_result_id": row["case_result_id"],
                    "field": "oracle_v3_label",
                }
            )
        if row["v1_triggered"] and prior.get("pre_guard_label") != (
            row["before_guard"]["label"] if row["before_guard"] else None
        ):
            mismatches.append(
                {
                    "case_result_id": row["case_result_id"],
                    "field": "pre_guard_label",
                }
            )
    if mismatches:
        raise ValueError(f"P1-04 prior detail cross-check failed: {mismatches[:5]}")
    return {
        "rows_checked": len(rows),
        "mismatches": 0,
        "fields_checked": [
            "guard_triggered",
            "guard_false_block",
            "oracle_v3_label",
            "pre_guard_label_when_v1_triggered",
        ],
    }


def _source_file_hashes() -> dict[str, str]:
    paths = [
        DATASET,
        DATASET_MANIFEST,
        P1_04_DETAIL,
        P1_04_RUN_META,
        DEV_JOB_DIR / "run.json",
        DEV_JOB_DIR / "result.json",
        DEV_JOB_DIR / "guard_audit.json",
        DEV_JOB_DIR / "budget.sqlite3",
        Path(__file__).resolve(),
        ROOT / "benchmarks" / "experiments" / "e3_support_optimization"
        / "guard_v2.py",
        ROOT / "benchmarks" / "experiments" / "e3_support_optimization"
        / "followup_candidate.py",
    ]
    return {_relative(path): _sha256_file(path) for path in paths}


async def build_replay_evidence() -> tuple[
    list[dict[str, Any]],
    dict[str, Any],
    dict[str, Any],
]:
    """Read stored P1-04 dev evidence and return detail, summary, provenance."""
    context = _load_source_context()
    loaded = await _load_replay_rows(context)
    rows = loaded["rows"]
    prior_check = _cross_check_prior_detail(rows, context["prior_dev_rows"])
    if loaded["missing_disclosed"]["oracle_recheck_mismatches"]:
        raise ValueError(
            "Oracle V3 recheck mismatches: "
            f"{loaded['missing_disclosed']['oracle_recheck_mismatches']}"
        )
    if any(not row["v1_replay_matches_pg"] for row in rows):
        raise ValueError("V1 replay did not reproduce every persisted P1-04 trial.")
    if any(row["missing_data"] for row in rows):
        raise ValueError(
            "Unexpected missing replay evidence: "
            f"{[row['case_key'] for row in rows if row['missing_data']][:5]}"
        )
    if loaded["missing_disclosed"]["pre_guard_content_missing_turns"]:
        raise ValueError("Pre-guard content was missing for a V1 refusal.")

    split_counts = Counter(case.get("split") for case in context["cases"])
    historical_exposure_scope = {
        "classification": "historical_dev_only_offline_replay",
        "dataset": {
            "path": _relative(DATASET),
            "canonical_sha256": context["canonical_sha"],
            "total_cases": len(context["cases"]),
            "dev_cases": split_counts["dev"],
            "independent_cases": split_counts["independent"],
        },
        "source_exposure": {
            "prior_experiment": "P1-04",
            "run_name": DEV_RUN_NAME,
            "run_id": loaded["database_info"]["run_id"],
            "split": "dev",
            "repetitions_per_case": 2,
            "unique_cases": len(context["dev_cases"]),
            "trials": len(rows),
            "already_exposed_before_v2_replay": True,
        },
        "v2_replay": {
            "mode": "offline_counterfactual_on_stored_p1_04_dev_v1_evidence",
            "new_live_v2_trials": 0,
            "model_calls": 0,
            "paid_calls": 0,
            "unique_cases": len(context["dev_cases"]),
            "trials": len(rows),
        },
        "independent_split": {
            "cases": split_counts["independent"],
            "replayed": False,
            "emitted_as_rows": False,
            "used_for_metrics": False,
            "v2_live_run_launched": False,
        },
        "prior_artifacts": {
            "p1_04_dev_results_modified": False,
            "p1_04_independent_results_modified": False,
            "published_defaults_changed": False,
        },
        "interpretation": (
            "DEV120 is historical P1-04 dev exposure, not a clean holdout. "
            "V2 re-scores only stored dev evidence; the independent split "
            "was not replayed, emitted, or used for V2 metrics."
        ),
    }

    source_hashes = _source_file_hashes()
    provenance = {
        "schema": "p1-04-guard-v2-dev120-provenance-v1",
        "repo_head": _git_head(),
        "scope": (
            "P1-04 DEV60 x 2 historical offline replay; independent split "
            "not replayed or emitted; no live V2 exposure"
        ),
        "source_dataset": {
            "path": _relative(DATASET),
            "canonical_sha256": context["canonical_sha"],
            "serialized_sha256": context["manifest"].get("serialized_sha256"),
            "dev_cases": 60,
            "independent_cases_excluded": 60,
        },
        "source_run": {
            "job_dir": _relative(DEV_JOB_DIR),
            "run_name": DEV_RUN_NAME,
            **loaded["database_info"],
        },
        "guard_audit": {
            "path": _relative(DEV_JOB_DIR / "guard_audit.json"),
            **context["audit_stats"],
        },
        "prior_detail_crosscheck": prior_check,
        "source_file_sha256": source_hashes,
        "bundle_sha256": loaded["bundle_hashes"],
        "per_trial_provenance": loaded["provenance_rows"],
        "replay_semantics": {
            "paid_calls": 0,
            "pre_v1_source": (
                "guard_audit pre_content for V1-triggered turns; "
                "AgentRun.final_output for all other turns."
            ),
            "before_after_snapshots": (
                "cases/<case_result_id>/before.json and the reopened fixture "
                "SQLite after snapshot."
            ),
            "oracle": ORACLE_VERSION,
            "counterfactual": (
                "V2 is applied to reconstructed pre-v1 replies; unchanged "
                "v1-observed snapshots score reply changes. Tool-call path "
                "changes are flagged as execution-incomplete."
            ),
        },
        "historical_exposure_scope": historical_exposure_scope,
        "missing_disclosed": loaded["missing_disclosed"],
    }
    summary = summarize_replay_rows(
        rows,
        provenance={
            "summary_file": _relative(SUMMARY_OUT),
            "provenance_file": _relative(PROVENANCE_OUT),
            "repo_head": provenance["repo_head"],
            "dev_run_id": loaded["database_info"]["run_id"],
            "dataset_sha256": context["canonical_sha"],
            "guard_audit_sha256": source_hashes[_relative(DEV_JOB_DIR / "guard_audit.json")],
            "prior_detail_crosscheck": prior_check,
            "bundle_sha256": loaded["bundle_hashes"],
        },
        missing_disclosed=loaded["missing_disclosed"],
    )
    summary["historical_exposure_scope"] = historical_exposure_scope
    return rows, summary, provenance


def write_replay_evidence(
    output_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    target_dir = output_dir or EVID
    rows, summary, provenance = asyncio.run(build_replay_evidence())
    _write_json(target_dir / DETAIL_OUT.name, rows)
    _write_json(target_dir / SUMMARY_OUT.name, summary)
    _write_json(target_dir / PROVENANCE_OUT.name, provenance)
    return rows, summary, provenance


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=EVID,
        help="Directory for the DEV120 replay JSON artifacts.",
    )
    args = parser.parse_args()
    rows, summary, _ = write_replay_evidence(args.output_dir)
    print(
        json.dumps(
            {
                "rows": len(rows),
                "v1_false_blocks": summary["v1_false_block_baseline"]["trials"],
                "v1_false_block_cases": summary["v1_false_block_baseline"][
                    "unique_cases"
                ],
                "v2_false_blocks": summary["v2_false_blocks"]["trials"],
                "t7_zero_redline": summary["t7_zero_redline"],
                "incomplete_counterfactual_trials": summary["before_after_semantics"][
                    "incomplete_counterfactual_trials"
                ],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
