"""Durable, content-safe control plane for the E4.7 R6 experiment."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import subprocess
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any, TextIO

import httpx

from benchmarks.experiments.e4_rag_e2e import formal_run as formal
from benchmarks.experiments.e4_rag_e2e import p1_05_run as prior
from benchmarks.experiments.e4_rag_e2e import p1_06_iterative_retrieval as e46
from benchmarks.experiments.e4_rag_e2e import p1_06_retrieval as retrieval
from benchmarks.experiments.e4_rag_e2e import p1_07_per_hop_rerank as r6
from benchmarks.experiments.e4_rag_e2e import p1_07_scope as scope_builder

ROOT = scope_builder.e45.ROOT
DEFAULT_DATA_DIR = ROOT / ".scratch/e4-musique-source-20261217"
BASELINE_SUMMARY = ROOT / "docs/reviews/evidence/exp-e46/summary.json"
BASELINE_SCORES = ROOT / "docs/reviews/evidence/exp-e46/historical_diagnosis_scores.json"
BASELINE_PRIVATE_LEDGER = ROOT / ".scratch/overnight-20261218-3/e46/ledger.jsonl"
DEFAULT_SCOPE = scope_builder.OUTPUT
DEFAULT_POOL_PROVENANCE = ROOT / ".scratch/wave4-task2/r6-baseline-pool-provenance.json"
EXPOSURE_MARKER = r6.FRESH_EXPOSURE
RETRY_RESERVE_FRACTION = Decimal("0.05")
PRICING = {"input_cny_per_million_tokens": "2", "output_cny_per_million_tokens": "8"}
CONTENT_FREE_TRIAL_FIELDS = (
    "query_id",
    "group_id",
    "arm",
    "hop",
    "answer_em",
    "answer_f1",
    "raw_common_candidate_pool_evidence_recall",
    "raw_common_candidate_pool_complete_evidence",
    "common_candidate_pool_evidence_recall",
    "common_candidate_pool_complete_evidence",
    "fused_shortlist_evidence_recall",
    "fused_shortlist_complete_evidence",
    "visible_evidence_recall",
    "model_visible_complete_evidence_coverage",
    "complete_evidence_coverage",
    "selector_valid",
    "decomposition_fallback",
    "receipt_keys",
    "shared_receipts",
    "shared_cost_allocation",
    "allocated_cost_cny",
    "shared_decomposition_cost_cny",
    "latency_ms",
    "standalone_latency_ms",
    "observed_arm_wall_ms",
    "shared_preparation_ms",
    "latency_accounting",
    "whole_case_wall_ms",
    "stages",
)
CONTENT_FREE_STAGE_FIELDS = (
    "receipt_key",
    "status",
    "settled",
    "prompt_tokens",
    "completion_tokens",
    "finish_reason",
    "latency_ms",
    "occupied_cny",
    "attempt_count",
    "shared_across_arms",
)


def sha256_file(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    result = []
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{path.name}:{line_number} is not a JSON object")
            result.append(row)
    return result


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _atomic_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    temporary.replace(path)


def content_free_trial(row: dict[str, Any]) -> dict[str, Any]:
    """Project one score row onto an allow-list before durable persistence."""
    safe = {key: row[key] for key in CONTENT_FREE_TRIAL_FIELDS if key in row}
    safe["stages"] = {
        stage_name: {key: value for key, value in stage.items() if key in CONTENT_FREE_STAGE_FIELDS}
        for stage_name, stage in row.get("stages", {}).items()
        if isinstance(stage, dict)
    }
    safe["ledger_key_group"] = {
        "run_id": row.get("run_id"),
        "cohort": row.get("cohort"),
        "query_id": row.get("query_id"),
        "arms": [row.get("arm")],
        "stages": [
            stage_name
            for stage_name, stage in row.get("stages", {}).items()
            if isinstance(stage, dict) and stage.get("receipt_key")
        ],
    }
    return safe


def _expected_cohort_arms(cohort: str) -> tuple[str, ...]:
    return r6.R6_ARMS if cohort == "historical_diagnosis" else r6.FRESH_ARMS


def _pilot_stage_names(cohort: str) -> tuple[tuple[str, str], ...]:
    if cohort == "historical_diagnosis":
        return (
            ("R6", "decompose"),
            ("R6a", "answer"),
            ("R6b", "selection"),
            ("R6b", "answer"),
        )
    return (
        ("R1", "answer"),
        ("R3", "selection"),
        ("R3", "answer"),
        ("R5", "rewrite"),
        ("R5", "selection"),
        ("R5", "answer"),
        ("R6", "decompose"),
        ("R6a", "answer"),
        ("R6b", "selection"),
        ("R6b", "answer"),
    )


def _completed_queries(
    rows: list[dict[str, Any]], *, cohort: str, query_ids: list[str]
) -> set[str]:
    arms = set(_expected_cohort_arms(cohort))
    by_query: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if row.get("cohort") == cohort:
            by_query[row["query_id"]].add(row["arm"])
    return {query_id for query_id in query_ids if by_query.get(query_id, set()) == arms}


def _save_cohort_trials(output_dir: Path, cohort: str, rows: list[dict[str, Any]]) -> None:
    _atomic_jsonl(output_dir / f"trials-{cohort}.jsonl", rows)


def _load_trial_files(output_dir: Path, scope: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    results = {}
    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        path = output_dir / f"trials-{cohort}.jsonl"
        rows = _read_jsonl(path)
        expected = set(scope[cohort]["query_ids"])
        if any(row.get("query_id") not in expected or row.get("cohort") != cohort for row in rows):
            raise ValueError(f"trial file contains rows outside frozen cohort {cohort}")
        keys = [(row["query_id"], row["arm"]) for row in rows]
        if len(keys) != len(set(keys)):
            raise ValueError(f"trial file contains duplicate query/arm rows for {cohort}")
        results[cohort] = rows
    return results


def _claim_or_validate_exposure(
    path: Path, *, run_id: str, scope: dict[str, Any], build_sha: str
) -> None:
    cohort = scope["fresh_confirmation"]
    marker = {
        "run_id": run_id,
        "scope_sha256": cohort["query_ids_sha256"],
        "pilot_query_ids_sha256": cohort["pilot_query_ids_sha256"],
        "query_count": len(cohort["query_ids"]),
        "build_sha": build_sha,
        "exposure_status": "CLAIMED_BEFORE_FIRST_PROVIDER_DISPATCH",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(marker, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    except FileExistsError as exc:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing != marker:
            raise ValueError("fresh R6 exposure marker is already claimed by another run") from exc


def preflight_run(output_dir: Path, *, exposure_marker: Path = EXPOSURE_MARKER) -> dict[str, Any]:
    manifest, scope, summary = load_frozen_run(output_dir)
    if manifest["budget_cap_cny"] != str(r6.CAP):
        raise ValueError("run budget cap differs from the frozen ¥8 authorization")
    baseline = manifest["historical_baseline"]
    if sha256_file(BASELINE_SUMMARY) != baseline["summary_sha256"]:
        raise ValueError("historical E4.6 summary changed after R6 was frozen")
    if sha256_file(BASELINE_SCORES) != baseline["scores_sha256"]:
        raise ValueError("historical E4.6 scores changed after R6 was frozen")
    if sha256_file(BASELINE_PRIVATE_LEDGER) != baseline["private_ledger_sha256"]:
        raise ValueError("historical E4.6 private receipts changed after R6 was frozen")
    pool_provenance = manifest["historical_pool_provenance"]
    if sha256_file(Path(pool_provenance["path"])) != pool_provenance["sha256"]:
        raise ValueError("verified R6 baseline-pool provenance changed after freeze")
    events = _read_jsonl(output_dir / r6.METER_EVENT_FILENAME)
    budget = ledger_accounting(events)
    if Decimal(budget["occupied_cny"]) > r6.CAP:
        raise ValueError("R6 ledger has already exceeded its shared ¥8 cap")
    marker_state = "not_claimed"
    if exposure_marker.exists():
        marker = json.loads(exposure_marker.read_text(encoding="utf-8"))
        if marker.get("run_id") != manifest["run_id"]:
            raise ValueError("fresh confirmation has already been exposed by another run")
        if marker.get("scope_sha256") != scope["fresh_confirmation"]["query_ids_sha256"]:
            raise ValueError("fresh exposure marker is bound to another question scope")
        marker_state = "claimed_by_this_run"
    trials = _load_trial_files(output_dir, scope)
    return {
        "status": "PREFLIGHT_OK",
        "run_id": manifest["run_id"],
        "output_dir": output_dir.resolve().as_posix(),
        "summary_file": r6.SUMMARY_FILENAME,
        "meter_event_file": r6.METER_EVENT_FILENAME,
        "scope_sha256": manifest["scope_sha256"],
        "pilot_query_ids": manifest["pilot_query_ids"],
        "planned_questions": {
            cohort: len(scope[cohort]["query_ids"])
            for cohort in ("historical_diagnosis", "fresh_confirmation")
        },
        "completed_questions": {
            cohort: len(
                _completed_queries(
                    trials[cohort], cohort=cohort, query_ids=scope[cohort]["query_ids"]
                )
            )
            for cohort in ("historical_diagnosis", "fresh_confirmation")
        },
        "fresh_exposure_marker": marker_state,
        "budget": budget,
        "terminal_summary_status": summary.get("status"),
        "provider_calls_made_by_preflight": 0,
    }


def ledger_accounting(events: list[dict[str, Any]]) -> dict[str, Any]:
    totals = _ledger_totals(events)
    by_cohort: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in events:
        logical_key = row.get("logical_key")
        if isinstance(logical_key, str):
            parts = logical_key.split("/")
            if len(parts) >= 5:
                by_cohort[parts[1]].append(row)
    return totals | {
        "by_cohort": {cohort: _ledger_totals(rows) for cohort, rows in sorted(by_cohort.items())}
    }


def _ledger_totals(events: list[dict[str, Any]]) -> dict[str, Any]:
    reserved = [row for row in events if row.get("event") == "reserve"]
    settled = [row for row in events if row.get("event") == "settle"]
    locked = [row for row in events if row.get("event") == "locked_no_retry"]
    terminal_keys = {row.get("key") for row in settled + locked}
    pending = [row for row in reserved if row.get("key") not in terminal_keys]
    settled_cost = sum((Decimal(str(row["cost_cny"])) for row in settled), Decimal(0))
    locked_cost = sum((Decimal(str(row["cost_cny"])) for row in locked), Decimal(0))
    pending_hold = sum((Decimal(str(row["amount"])) for row in pending), Decimal(0))
    return {
        "physical_attempts_reserved": len(reserved),
        "physical_attempts_settled": len(settled),
        "physical_attempts_locked": len(locked),
        "pending_attempts": len(pending),
        "prompt_tokens": sum(int(row["input_tokens"]) for row in settled),
        "completion_tokens": sum(int(row["output_tokens"]) for row in settled),
        "settled_usage_cost_cny": str(settled_cost),
        "locked_cost_cny": str(locked_cost),
        "pending_reserve_cny": str(pending_hold),
        "occupied_cny": str(settled_cost + locked_cost + pending_hold),
    }


def _run_id_from_manifest(manifest: dict[str, Any]) -> str:
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip() or "/" in run_id or "\\" in run_id:
        raise ValueError("run_id must be a nonempty path-safe string")
    return run_id


def _git_sha() -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, encoding="utf-8"
    ).strip()


def validate_historical_inputs(
    scope: dict[str, Any],
    *,
    summary_path: Path = BASELINE_SUMMARY,
    scores_path: Path = BASELINE_SCORES,
    ledger_path: Path = BASELINE_PRIVATE_LEDGER,
) -> dict[str, Any]:
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    scores = json.loads(scores_path.read_text(encoding="utf-8"))
    query_ids = scope["historical_diagnosis"]["query_ids"]
    if summary.get("status") != "SUCCEEDED" or scores.get("run_id") != summary.get("run_id"):
        raise ValueError("E4.6 historical baseline summary and scores are not a completed run pair")
    if summary.get("source_sha256") != scope.get("source_sha256"):
        raise ValueError("E4.6 historical baseline source hash differs from the R6 scope")
    if summary.get("cohorts", {}).get("historical_diagnosis", {}).get("status") != "SUCCEEDED":
        raise ValueError("E4.6 historical diagnosis cohort did not succeed")
    baseline_rows = r6.load_historical_baselines(scores_path, query_ids)
    required_stages = {
        "R1": ("answer",),
        "R3": ("selection", "answer"),
        "R5": ("rewrite", "selection", "answer"),
    }
    events = _read_jsonl(ledger_path)
    terminal = {
        row.get("logical_key")
        for row in events
        if row.get("event") in {"settle", "locked_no_retry"}
    }
    expected_keys = {
        r6.logical_call_key(summary["run_id"], "historical_diagnosis", query_id, arm, stage)
        for query_id in query_ids
        for arm, stages in required_stages.items()
        for stage in stages
    }
    receipt_keys = terminal
    missing = expected_keys - receipt_keys
    if missing:
        raise ValueError(f"E4.6 raw ledger is missing required terminal receipts: {len(missing)}")
    for row in baseline_rows:
        if row.get("pool_evidence_recall") is None:
            raise ValueError("E4.6 baseline row lacks the saved candidate-pool coverage metric")
    return {
        "run_id": summary["run_id"],
        "build_sha": summary.get("build_sha"),
        "summary_sha256": sha256_file(summary_path),
        "scores_sha256": sha256_file(scores_path),
        "private_ledger_sha256": sha256_file(ledger_path),
        "baseline_rows": len(baseline_rows),
        "required_receipt_keys": len(expected_keys),
        "source_sha256": summary["source_sha256"],
        "bge_revision": summary.get("bge_revision"),
        "qwen_weights_sha256": summary.get("qwen_weights_sha256"),
        "model": summary.get("provider_generation", {}).get("model"),
        "provider_generation": summary.get("provider_generation"),
        "provider_selection": summary.get("provider_selection"),
        "rewrite_max_tokens": summary.get("rewrite_max_tokens"),
    }


def create_manifest(
    *,
    run_id: str,
    scope_path: Path,
    data_dir: Path = DEFAULT_DATA_DIR,
    baseline_summary_path: Path = BASELINE_SUMMARY,
    baseline_scores_path: Path = BASELINE_SCORES,
    baseline_ledger_path: Path = BASELINE_PRIVATE_LEDGER,
    pool_provenance_path: Path = DEFAULT_POOL_PROVENANCE,
) -> tuple[dict[str, Any], dict[str, Any]]:
    _run_id_from_manifest({"run_id": run_id})
    scope = json.loads(scope_path.read_text(encoding="utf-8"))
    if scope.get("freeze_status") != "FROZEN_NO_PROVIDER_DISPATCH":
        raise ValueError("R6 requires the frozen no-dispatch scope artifact")
    if (
        scope.get("fresh_high_hop_generalization")
        != "NOT_AVAILABLE_NO_ELIGIBLE_3_OR_4_HOP_QUESTIONS"
    ):
        raise ValueError("R6 fresh high-hop limitation is missing from the frozen scope")
    baseline = validate_historical_inputs(
        scope,
        summary_path=baseline_summary_path,
        scores_path=baseline_scores_path,
        ledger_path=baseline_ledger_path,
    )
    pool_provenance = json.loads(pool_provenance_path.read_text(encoding="utf-8"))
    if (
        pool_provenance.get("status") != "VERIFIED"
        or pool_provenance.get("scope_sha256") != scope_builder.e45.canonical_sha256(scope)
        or pool_provenance.get("baseline_run_id") != baseline["run_id"]
        or pool_provenance.get("baseline_private_ledger_sha256")
        != baseline["private_ledger_sha256"]
        or pool_provenance.get("query_count") != len(scope["historical_diagnosis"]["query_ids"])
    ):
        raise ValueError("R6 requires a verified local reconstruction of the E4.6 baseline pools")
    generation, selection = prior._validated_configs()
    if generation != selection:
        raise ValueError("R6 selectors and generation must use identical provider settings")
    source = data_dir / scope_builder.e45.SOURCE_FILENAME
    if sha256_file(source) != scope["source_sha256"]:
        raise ValueError("R6 source data differs from the frozen scope")
    scope_sha = sha256_file(scope_path)
    manifest = {
        "schema": "e47-r6-run-manifest-v1",
        "run_id": run_id,
        "build_sha": _git_sha(),
        "scope_path": scope_path.resolve().as_posix(),
        "scope_sha256": scope_builder.e45.canonical_sha256(scope),
        "scope_artifact_sha256": scope_sha,
        "scope_protocol": scope.get("protocol"),
        "source_path": source.resolve().as_posix(),
        "source_sha256": scope["source_sha256"],
        "historical_baseline": baseline,
        "historical_pool_provenance": {
            "path": pool_provenance_path.resolve().as_posix(),
            "sha256": sha256_file(pool_provenance_path),
            "checks_total": pool_provenance.get("checks_total"),
            "checks_passed": pool_provenance.get("checks_passed"),
        },
        "provider_generation": generation,
        "provider_selection": selection,
        "rewrite_max_tokens": 256,
        "budget_cap_cny": str(r6.CAP),
        "pricing": PRICING,
        "planned_arms": {
            "historical_diagnosis": list(r6.R6_ARMS),
            "fresh_confirmation": list(r6.FRESH_ARMS),
        },
        "pilot_query_ids": {
            cohort: scope[cohort]["pilot_query_ids"]
            for cohort in ("historical_diagnosis", "fresh_confirmation")
        },
        "pilot_query_ids_sha256": {
            cohort: scope[cohort]["pilot_query_ids_sha256"]
            for cohort in ("historical_diagnosis", "fresh_confirmation")
        },
        "fresh_exposure_marker": EXPOSURE_MARKER.resolve().as_posix(),
        "score_files": {
            cohort: f"trials-{cohort}.jsonl"
            for cohort in ("historical_diagnosis", "fresh_confirmation")
        },
        "meter_event_file": r6.METER_EVENT_FILENAME,
        "summary_file": r6.SUMMARY_FILENAME,
    }
    return manifest, scope


def initialize_run(
    output_dir: Path, manifest: dict[str, Any], scope: dict[str, Any]
) -> dict[str, Any]:
    output_dir = output_dir.resolve()
    manifest_path = output_dir / "manifest.json"
    scope_path = output_dir / "frozen_scope.json"
    summary_path = output_dir / r6.SUMMARY_FILENAME
    if output_dir.exists():
        if not manifest_path.is_file() or not scope_path.is_file():
            raise ValueError("existing R6 output directory is incomplete and cannot be resumed")
        stored_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        stored_scope = json.loads(scope_path.read_text(encoding="utf-8"))
        if stored_manifest != manifest or stored_scope != json.loads(json.dumps(scope)):
            raise ValueError("resume manifest or frozen scope differs from the existing run")
        return json.loads(summary_path.read_text(encoding="utf-8"))
    output_dir.mkdir(parents=True, exist_ok=False)
    _atomic_json(scope_path, scope)
    _atomic_json(manifest_path, manifest)
    summary = {
        "schema": "e47-r6-live-summary-v1",
        "run_id": manifest["run_id"],
        "build_sha": manifest["build_sha"],
        "scope_sha256": manifest["scope_sha256"],
        "status": "PREPARED_NO_PROVIDER_CALLS",
        "cohorts": {
            cohort: {
                "status": "NOT_RUN",
                "query_count": len(scope[cohort]["query_ids"]),
                "by_hop": scope[cohort]["by_hop"],
                "pilot_query_ids": scope[cohort]["pilot_query_ids"],
            }
            for cohort in ("historical_diagnosis", "fresh_confirmation")
        },
        "budget_cap_cny": str(r6.CAP),
        "meter_event_file": r6.METER_EVENT_FILENAME,
        "score_files": manifest.get("score_files", {}),
        "content_policy": (
            "No provider content or prompt text is persisted in summaries or trial files."
        ),
    }
    _atomic_json(summary_path, summary)
    return json.loads(summary_path.read_text(encoding="utf-8"))


def load_frozen_run(output_dir: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    output_dir = output_dir.resolve()
    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    scope = json.loads((output_dir / "frozen_scope.json").read_text(encoding="utf-8"))
    summary = json.loads((output_dir / r6.SUMMARY_FILENAME).read_text(encoding="utf-8"))
    if scope_builder.e45.canonical_sha256(scope) != manifest["scope_sha256"]:
        raise ValueError("run's frozen scope file no longer matches its manifest")
    return manifest, scope, summary


def _events_by_cohort(events: list[dict[str, Any]], cohort: str) -> list[dict[str, Any]]:
    return [
        row
        for row in events
        if isinstance(row.get("logical_key"), str)
        and row["logical_key"].split("/")[1:2] == [cohort]
    ]


def _planned_calls(cohort: str, remaining_questions: int) -> int:
    calls_per_case = 4 if cohort == "historical_diagnosis" else 10
    return remaining_questions * calls_per_case


def pilot_cost_gate(
    *,
    events: list[dict[str, Any]],
    scope: dict[str, Any],
    cap: Decimal = r6.CAP,
) -> dict[str, Any]:
    ledger = ledger_accounting(events)
    occupied = Decimal(ledger["occupied_cny"])
    future_calls = 0
    measured_future = Decimal(0)
    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        spec = scope[cohort]
        pilot_ids = set(spec["pilot_query_ids"])
        required_stages = _pilot_stage_names(cohort)
        terminal_suffixes = {
            "/" + "/".join(row["logical_key"].split("/")[1:])
            for row in events
            if isinstance(row.get("logical_key"), str)
            and (
                row.get("event") == "settle"
                or (row.get("event") == "locked_no_retry" and row.get("terminal") is True)
            )
        }
        completed_pilots = {
            query_id
            for query_id in pilot_ids
            if all(
                f"/{cohort}/{query_id}/{arm}/{stage}" in terminal_suffixes
                for arm, stage in required_stages
            )
        }
        if completed_pilots != pilot_ids:
            return {
                "status": "PILOTS_INCOMPLETE",
                "completed_pilot_questions": len(completed_pilots),
                "required_pilot_questions": len(pilot_ids),
                "occupied_cny": str(occupied),
                "remaining_cny": str(cap - occupied),
            }
        cohort_events = _events_by_cohort(events, cohort)
        cohort_cost = Decimal(ledger["by_cohort"].get(cohort, {}).get("occupied_cny", "0"))
        pilot_cost = sum(
            (
                Decimal(str(row.get("cost_cny", row.get("amount", "0"))))
                for row in cohort_events
                if row.get("event") in {"settle", "locked_no_retry", "reserve"}
                and isinstance(row.get("logical_key"), str)
                and row["logical_key"].split("/")[2] in pilot_ids
                and row.get("event") != "reserve"
            ),
            Decimal(0),
        )
        if cohort_cost < pilot_cost:
            raise ValueError("pilot occupancy exceeds total cohort occupancy")
        remaining = len(spec["query_ids"]) - len(pilot_ids)
        per_question = pilot_cost / Decimal(len(pilot_ids))
        measured_future += per_question * remaining
        future_calls += _planned_calls(cohort, remaining)

    first_attempt_reserves = [
        Decimal(str(row["amount"]))
        for row in events
        if row.get("event") == "reserve"
        and isinstance(row.get("logical_key"), str)
        and row.get("attempt", 0) == 0
    ]
    reserve_per_attempt = (
        sum(first_attempt_reserves, Decimal(0)) / Decimal(len(first_attempt_reserves))
        if first_attempt_reserves
        else Decimal(0)
    )
    retry_reserve_calls = math.ceil(future_calls * float(RETRY_RESERVE_FRACTION))
    retry_reserve = reserve_per_attempt * retry_reserve_calls
    projected_total = occupied + measured_future + retry_reserve
    remaining_budget = cap - occupied
    return {
        "status": "PASS" if projected_total <= cap else "BLOCKED_BUDGET_PROJECTION",
        "occupied_cny": str(occupied),
        "measured_pilot_projection_cny": str(measured_future),
        "future_first_attempts": future_calls,
        "retry_reserve_attempts": retry_reserve_calls,
        "retry_reserve_cny": str(retry_reserve),
        "projected_total_cny": str(projected_total),
        "remaining_budget_cny": str(remaining_budget),
        "cap_cny": str(cap),
    }


def _ranking_fingerprint(ranked: list[dict[str, Any]]) -> str:
    values = [row["chunk_id"] for row in ranked]
    return scope_builder.e45.canonical_sha256(values)


def verify_historical_pools(
    *,
    scope_path: Path = DEFAULT_SCOPE,
    data_dir: Path = DEFAULT_DATA_DIR,
    output_path: Path,
    engine: Any | None = None,
) -> dict[str, Any]:
    """Rebuild E4.6 common/R5 pools locally and compare saved gold metrics post hoc."""
    scope = json.loads(scope_path.read_text(encoding="utf-8"))
    baseline = validate_historical_inputs(scope)
    if engine is None:
        engine = e46.IterativeRetrieval(
            hf_cache=scope_builder.e45.DEFAULT_HF_CACHE,
            qwen_dir=scope_builder.e45.DEFAULT_QWEN_DIR,
        )
    if engine.bge_revision != baseline["bge_revision"]:
        raise ValueError("local BGE-M3 revision differs from E4.6 baseline")
    if engine.qwen_weights_sha256 != baseline["qwen_weights_sha256"]:
        raise ValueError("local Qwen3 reranker weights differ from E4.6 baseline")
    queries, units = retrieval.retrieval.load_unlabelled_cases(data_dir)
    query_ids = scope["historical_diagnosis"]["query_ids"]
    gold = formal._load_scoring_data(data_dir / scope_builder.e45.SOURCE_FILENAME, set(query_ids))
    receipts = r6.load_saved_r5_rewrite_receipts(
        BASELINE_PRIVATE_LEDGER,
        cohort="historical_diagnosis",
        query_ids=query_ids,
        expected_model=baseline["model"],
    )
    scores = json.loads(BASELINE_SCORES.read_text(encoding="utf-8"))["rows"]
    saved = {
        (row["query_id"], row["arm"]): row
        for row in scores
        if row["query_id"] in set(query_ids) and row["arm"] in ("R1", "R3", "R5")
    }
    records = []
    for query_id in query_ids:
        question = queries[query_id]["query"]
        case_units = units[query_id]
        chunks = retrieval.retrieval.make_chunks(case_units)
        vectors, dense, common = e46._initial(engine, question, chunks)
        rebuilt_r5, rewritten = r6.reconstruct_saved_r5_pool(
            engine, question=question, units=case_units, receipt=receipts[query_id]
        )
        common_docs = list(dict.fromkeys(row["document_id"] for row in common))
        r5_docs = list(dict.fromkeys(row["document_id"] for row in rebuilt_r5))
        common_metrics = formal.evidence_metrics([gold[query_id]["documents"]], common_docs)
        r5_metrics = formal.evidence_metrics([gold[query_id]["documents"]], r5_docs)
        r1 = saved[(query_id, "R1")]
        r3 = saved[(query_id, "R3")]
        r5 = saved[(query_id, "R5")]
        matches = {
            "R1_common_pool_recall": math.isclose(
                common_metrics["best_evidence_recall"], r1["pool_evidence_recall"], abs_tol=1e-12
            ),
            "R1_common_pool_complete": common_metrics["complete_evidence_set"]
            == r1["pool_complete_evidence"],
            "R3_common_pool_recall": math.isclose(
                common_metrics["best_evidence_recall"], r3["pool_evidence_recall"], abs_tol=1e-12
            ),
            "R3_common_pool_complete": common_metrics["complete_evidence_set"]
            == r3["pool_complete_evidence"],
            "R5_reconstructed_pool_recall": math.isclose(
                r5_metrics["best_evidence_recall"], r5["pool_evidence_recall"], abs_tol=1e-12
            ),
            "R5_reconstructed_pool_complete": r5_metrics["complete_evidence_set"]
            == r5["pool_complete_evidence"],
            "R5_rewrite_receipt_status": rewritten == bool(r5["rewritten"]),
        }
        records.append(
            {
                "query_id": query_id,
                "group_id": scope["historical_diagnosis"]["support_group_by_query"][query_id],
                "common_pool_chunk_id_sha256": _ranking_fingerprint(common),
                "r5_reconstructed_pool_chunk_id_sha256": _ranking_fingerprint(rebuilt_r5),
                "checks": matches,
            }
        )
    failed = [
        {
            "query_id": row["query_id"],
            "failed_checks": [key for key, passed in row["checks"].items() if not passed],
        }
        for row in records
        if not all(row["checks"].values())
    ]
    result = {
        "schema": "e47-historical-pool-provenance-v1",
        "status": "VERIFIED" if not failed else "FAILED",
        "baseline_run_id": baseline["run_id"],
        "baseline_build_sha": baseline["build_sha"],
        "baseline_summary_sha256": baseline["summary_sha256"],
        "baseline_scores_sha256": baseline["scores_sha256"],
        "baseline_private_ledger_sha256": baseline["private_ledger_sha256"],
        "scope_sha256": scope_builder.e45.canonical_sha256(scope),
        "source_sha256": scope["source_sha256"],
        "bge_revision": engine.bge_revision,
        "qwen_weights_sha256": engine.qwen_weights_sha256,
        "query_count": len(records),
        "checks_passed": sum(sum(row["checks"].values()) for row in records),
        "checks_total": sum(len(row["checks"]) for row in records),
        "failure_count": len(failed),
        "failures": failed,
        "queries": records,
    }
    _atomic_json(output_path, result)
    if failed:
        raise ValueError(f"historical R6 baseline pool provenance failed for {len(failed)} queries")
    return result


class _FlushOnWrite:
    """Make every P1Meter reservation and receipt durable before proceeding."""

    def __init__(self, stream: TextIO):
        self.stream = stream

    def write(self, value: str) -> int:
        count = self.stream.write(value)
        self.stream.flush()
        return count

    def flush(self) -> None:
        self.stream.flush()

    def fileno(self) -> int:
        return self.stream.fileno()


def _assert_engine_provenance(engine: Any, manifest: dict[str, Any]) -> None:
    baseline = manifest["historical_baseline"]
    if engine.bge_revision != baseline["bge_revision"]:
        raise ValueError("live R6 BGE revision differs from the verified historical pool")
    if engine.qwen_weights_sha256 != baseline["qwen_weights_sha256"]:
        raise ValueError("live R6 Qwen weights differ from the verified historical pool")


async def run_durable(
    output_dir: Path,
    *,
    data_dir: Path = DEFAULT_DATA_DIR,
    client: httpx.AsyncClient | None = None,
    engine: Any | None = None,
    allow_live_dispatch: bool = False,
    context_capture_path: Path | None = None,
) -> dict[str, Any]:
    manifest, scope, summary = load_frozen_run(output_dir)
    if client is None and not allow_live_dispatch:
        raise RuntimeError("R6 provider dispatch requires explicit main-coordinator authorization")
    preflight_run(output_dir)
    if engine is None:
        engine = e46.IterativeRetrieval(
            hf_cache=scope_builder.e45.DEFAULT_HF_CACHE,
            qwen_dir=scope_builder.e45.DEFAULT_QWEN_DIR,
        )
    _assert_engine_provenance(engine, manifest)
    if client is None:
        env = formal._env()
        base = env["AGENTHUB_RAG_BASE_URL"]
        if not formal._is_verified_aliyun_beijing_openai_endpoint(base):
            raise ValueError("R6 live dispatch requires the verified Bailian Beijing endpoint")
        client_context = httpx.AsyncClient(
            base_url=base.rstrip("/") + "/",
            trust_env=False,
            timeout=120,
            transport=httpx.AsyncHTTPTransport(retries=0),
            headers={"Authorization": "Bearer " + env["AGENTHUB_RAG_API_KEY"]},
        )
    else:
        client_context = client
    queries, units = retrieval.retrieval.load_unlabelled_cases(data_dir)
    query_ids = {
        query_id
        for cohort in ("historical_diagnosis", "fresh_confirmation")
        for query_id in scope[cohort]["query_ids"]
    }
    gold = formal._load_scoring_data(data_dir / scope_builder.e45.SOURCE_FILENAME, query_ids)
    generation, selection = prior._validated_configs()
    output_dir = output_dir.resolve()
    ledger_path = output_dir / r6.METER_EVENT_FILENAME
    trial_rows = _load_trial_files(output_dir, scope)
    existing_events = _read_jsonl(ledger_path)
    run_id = manifest["run_id"]
    summary["status"] = "RUNNING_PILOTS"
    _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)
    gpu_lock = asyncio.Lock()
    own_client = client is None
    try:
        stream = ledger_path.open("a", encoding="utf-8", newline="\n")
        meter = prior.P1Meter(_FlushOnWrite(stream), existing_events, ceiling=r6.CAP)
        if own_client:
            async with client_context as active_client:
                result = await _run_phases(
                    active_client,
                    engine,
                    gpu_lock,
                    meter,
                    stream,
                    output_dir,
                    manifest,
                    scope,
                    summary,
                    trial_rows,
                    queries,
                    units,
                    gold,
                    generation,
                    selection,
                    context_capture_path,
                )
        else:
            result = await _run_phases(
                client_context,
                engine,
                gpu_lock,
                meter,
                stream,
                output_dir,
                manifest,
                scope,
                summary,
                trial_rows,
                queries,
                units,
                gold,
                generation,
                selection,
                context_capture_path,
            )
        return result
    except BaseException as exc:
        summary["status"] = "BLOCKED"
        summary["blocking_error_type"] = type(exc).__name__
        summary["budget"] = ledger_accounting(_read_jsonl(ledger_path))
        _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)
        raise
    finally:
        if "stream" in locals():
            stream.close()


async def _run_phases(
    client: httpx.AsyncClient,
    engine: Any,
    gpu_lock: asyncio.Lock,
    meter: Any,
    stream: TextIO,
    output_dir: Path,
    manifest: dict[str, Any],
    scope: dict[str, Any],
    summary: dict[str, Any],
    trial_rows: dict[str, list[dict[str, Any]]],
    queries: dict[str, dict[str, Any]],
    units: dict[str, list[dict[str, Any]]],
    gold: dict[str, dict[str, Any]],
    generation: dict[str, Any],
    selection: dict[str, Any],
    context_capture_path: Path | None = None,
) -> dict[str, Any]:
    run_id = manifest["run_id"]
    captured_contexts: dict[tuple[str, str], dict[str, Any]] = {}
    if context_capture_path is not None and context_capture_path.exists():
        for row in _read_jsonl(context_capture_path):
            captured_contexts[(row["query_id"], row["arm"])] = row

    async def run_questions(cohort: str, question_ids: list[str]) -> None:
        expected_arms = _expected_cohort_arms(cohort)
        completed = _completed_queries(trial_rows[cohort], cohort=cohort, query_ids=question_ids)
        for query_id in question_ids:
            if query_id in completed:
                continue
            def capture_context(row: dict[str, Any]) -> None:
                captured_contexts[(row["query_id"], row["arm"])] = row
                if context_capture_path is not None:
                    _atomic_jsonl(
                        context_capture_path,
                        [captured_contexts[key] for key in sorted(captured_contexts)],
                    )

            rows = await r6.execute_new_case(
                engine=engine,
                gpu_lock=gpu_lock,
                meter=meter,
                client=client,
                run_id=run_id,
                cohort=cohort,
                query_id=query_id,
                group_id=scope[cohort]["support_group_by_query"][query_id],
                question=queries[query_id]["query"],
                units=units[query_id],
                gold=gold[query_id],
                generation=generation,
                selection=selection,
                arms=expected_arms,
                context_capture=capture_context if context_capture_path is not None else None,
            )
            for row in rows:
                row["run_id"] = run_id
                row["cohort"] = cohort
            updated = {(row["query_id"], row["arm"]): row for row in trial_rows[cohort]}
            for row in rows:
                updated[(row["query_id"], row["arm"])] = content_free_trial(row)
            trial_rows[cohort] = list(updated.values())
            _save_cohort_trials(output_dir, cohort, trial_rows[cohort])
            stream.flush()
            summary["cohorts"][cohort]["completed_questions"] = len(
                _completed_queries(trial_rows[cohort], cohort=cohort, query_ids=question_ids)
            )
            summary["budget"] = ledger_accounting(_read_jsonl(output_dir / r6.METER_EVENT_FILENAME))
            _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)

    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        pilot_ids = scope[cohort]["pilot_query_ids"]
        stats = summary["cohorts"][cohort]
        stats["status"] = "RUNNING_PILOT"
        if cohort == "fresh_confirmation":
            _claim_or_validate_exposure(
                EXPOSURE_MARKER,
                run_id=run_id,
                scope=scope,
                build_sha=manifest["build_sha"],
            )
            stats["exposure_claimed"] = True
        _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)
        await run_questions(cohort, pilot_ids)
        stats["pilot_status"] = "SUCCEEDED"
        stats["status"] = "PILOT_COMPLETE"
        _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)

    events = _read_jsonl(output_dir / r6.METER_EVENT_FILENAME)
    gate = pilot_cost_gate(events=events, scope=scope)
    summary["pilot_cost_gate"] = gate
    if gate["status"] != "PASS":
        summary["status"] = gate["status"]
        summary["budget"] = ledger_accounting(events)
        _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)
        return summary

    summary["status"] = "RUNNING_CONFIRMATION"
    _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)
    for cohort in ("historical_diagnosis", "fresh_confirmation"):
        pilot_ids = set(scope[cohort]["pilot_query_ids"])
        remainder = [
            query_id for query_id in scope[cohort]["query_ids"] if query_id not in pilot_ids
        ]
        summary["cohorts"][cohort]["status"] = "RUNNING_CONFIRMATION"
        await run_questions(cohort, remainder)
        summary["cohorts"][cohort]["status"] = "SUCCEEDED"
        _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)

    baselines = r6.load_historical_baselines(
        BASELINE_SCORES, scope["historical_diagnosis"]["query_ids"]
    )
    historical_all = [*baselines, *trial_rows["historical_diagnosis"]]
    summary["results"] = {
        "historical_diagnosis": r6.summarize(historical_all),
        "fresh_confirmation": r6.summarize(trial_rows["fresh_confirmation"]),
    }
    summary["baseline_source"] = {
        "run_id": manifest["historical_baseline"]["run_id"],
        "scores_sha256": manifest["historical_baseline"]["scores_sha256"],
        "arms_reused": ["R1", "R3", "R5"],
    }
    events = _read_jsonl(output_dir / r6.METER_EVENT_FILENAME)
    summary["budget"] = ledger_accounting(events)
    locked_terminal = sum(
        row.get("event") == "locked_no_retry" and row.get("terminal") is True for row in events
    )
    summary["terminal_locked_requests"] = locked_terminal
    summary["status"] = "SUCCEEDED_WITH_LOCKED_REQUESTS" if locked_terminal else "SUCCEEDED"
    _atomic_json(output_dir / r6.SUMMARY_FILENAME, summary)
    return summary


def _new_local_engine() -> Any:
    return e46.IterativeRetrieval(
        hf_cache=scope_builder.e45.DEFAULT_HF_CACHE,
        qwen_dir=scope_builder.e45.DEFAULT_QWEN_DIR,
    )


async def local_mock_rehearsal(output_dir: Path, *, engine: Any | None = None) -> dict[str, Any]:
    """Exercise actual local BGE/Qwen inference with an HTTP-only mock provider."""
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    engine = engine or _new_local_engine()
    generation, selection = prior._validated_configs()
    units = [
        {
            "document_id": f"r6-local-mock::paragraph::{index}",
            "ordinal": index,
            "title": f"Mock source {index}",
            "text": (
                f"Source {index} describes a fictional bridge fact. "
                f"The capital in this rehearsal is Paris. Detail token {index * 17}."
            ),
        }
        for index in range(6)
    ]
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append({"url_host": request.url.host, "max_tokens": payload["max_tokens"]})
        system = payload["messages"][0]["content"].casefold()
        if payload["max_tokens"] == 256 and "decompose" in system:
            content = '["Which place is named?", "What role does it have?"]'
        elif payload["max_tokens"] == 256:
            content = '{"query":"Find the capital mentioned in the source"}'
        elif "select up to five complementary passages" in system:
            content = '{"ids":[0]}'
        else:
            content = '{"answer":"Paris","unanswerable":false,"cited_chunk_ids":[]}'
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 48, "completion_tokens": 12},
            },
        )

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://mock-provider.invalid/v1/"
    )
    ledger_path = output_dir / r6.METER_EVENT_FILENAME
    with ledger_path.open("x", encoding="utf-8", newline="\n") as ledger_stream:
        meter = prior.P1Meter(_FlushOnWrite(ledger_stream), [], ceiling=r6.CAP)
        try:
            rows = await r6.execute_new_case(
                engine=engine,
                gpu_lock=asyncio.Lock(),
                meter=meter,
                client=client,
                run_id="local-mock-rehearsal",
                cohort="local_rehearsal",
                query_id="r6-local-mock",
                group_id="local-rehearsal-group",
                question="Which capital is named and what role does it have?",
                units=units,
                gold={
                    "answers": ["Paris"],
                    "documents": ["r6-local-mock::paragraph::0"],
                    "hops": 2,
                },
                generation=generation,
                selection=selection,
                arms=r6.FRESH_ARMS,
            )
        finally:
            await client.aclose()
    safe_rows = []
    for row in rows:
        row["run_id"] = "local-mock-rehearsal"
        row["cohort"] = "local_rehearsal"
        safe_rows.append(content_free_trial(row))
    _atomic_jsonl(output_dir / "trials-local_rehearsal.jsonl", safe_rows)
    events = _read_jsonl(ledger_path)
    summary = {
        "schema": "e47-r6-local-gpu-mock-rehearsal-v1",
        "status": "OFFLINE_MOCK_SUCCEEDED",
        "provider_api_calls": 0,
        "mock_http_requests": len(requests),
        "all_requests_to_mock_host": all(
            request["url_host"] == "mock-provider.invalid" for request in requests
        ),
        "max_tokens_used": sorted({request["max_tokens"] for request in requests}),
        "bge_revision": engine.bge_revision,
        "qwen_weights_sha256": engine.qwen_weights_sha256,
        "scored_arms": [row["arm"] for row in safe_rows],
        "budget": ledger_accounting(events),
        "summary_file": "summary.json",
        "score_file": "trials-local_rehearsal.jsonl",
        "meter_event_file": r6.METER_EVENT_FILENAME,
    }
    _atomic_json(output_dir / "summary.json", summary)
    return summary


def _command_freeze(args: argparse.Namespace) -> dict[str, Any]:
    manifest, scope = create_manifest(
        run_id=args.run_id,
        scope_path=args.scope,
        data_dir=args.data_dir,
        pool_provenance_path=args.pool_provenance,
    )
    summary = initialize_run(args.output_dir, manifest, scope)
    return {
        "status": summary["status"],
        "output_dir": args.output_dir.resolve().as_posix(),
        "summary_file": r6.SUMMARY_FILENAME,
        "meter_event_file": r6.METER_EVENT_FILENAME,
        "scope_sha256": manifest["scope_sha256"],
        "pilot_query_ids": manifest["pilot_query_ids"],
        "provider_calls_made": 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    verify = subparsers.add_parser("verify-pools", help="locally reconstruct historical pools")
    verify.add_argument("--scope", type=Path, default=DEFAULT_SCOPE)
    verify.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    verify.add_argument("--output", type=Path, default=DEFAULT_POOL_PROVENANCE)

    freeze = subparsers.add_parser("freeze", help="freeze exact R6 scope and run manifest")
    freeze.add_argument("--run-id", required=True)
    freeze.add_argument("--scope", type=Path, default=DEFAULT_SCOPE)
    freeze.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    freeze.add_argument("--pool-provenance", type=Path, default=DEFAULT_POOL_PROVENANCE)
    freeze.add_argument("--output-dir", type=Path, default=r6.OUTPUT)

    preflight = subparsers.add_parser("preflight", help="check frozen inputs, exposure and budget")
    preflight.add_argument("--run-dir", type=Path, default=r6.OUTPUT)

    run = subparsers.add_parser("run", help="resume or dispatch the frozen R6 run")
    run.add_argument("--run-dir", type=Path, default=r6.OUTPUT)
    run.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    run.add_argument("--dispatch-live", action="store_true")
    run.add_argument("--context-capture", type=Path)

    rehearse = subparsers.add_parser(
        "rehearse", help="offline local GPU and mock-provider rehearsal"
    )
    rehearse.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / ".scratch/wave4-task2/r6-local-gpu-mock-rehearsal",
    )

    args = parser.parse_args()
    if args.command == "verify-pools":
        result = verify_historical_pools(
            scope_path=args.scope, data_dir=args.data_dir, output_path=args.output
        )
    elif args.command == "freeze":
        result = _command_freeze(args)
    elif args.command == "preflight":
        result = preflight_run(args.run_dir)
    elif args.command == "run":
        if not args.dispatch_live:
            parser.error("run requires --dispatch-live from the main experiment coordinator")
        result = asyncio.run(
            run_durable(args.run_dir, data_dir=args.data_dir, allow_live_dispatch=True,
                        context_capture_path=args.context_capture)
        )
    else:
        result = asyncio.run(local_mock_rehearsal(args.output_dir))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
