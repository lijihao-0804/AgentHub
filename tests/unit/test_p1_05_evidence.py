"""Unit tests for sanitized P1-05 evidence publication."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from benchmarks.experiments.e4_rag_e2e.p1_05_evidence import (
    publish_p1_05_evidence,
)

MODEL = "deepseek-v4.1-flash-1214"
RAW_LEDGER_SENTINEL = "RAW_LEDGER_CONTENT_SENTINEL"
RAW_SCORE_SENTINEL = "RAW_FOUR_ARM_SENTINEL"


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_fixture(run_dir: Path) -> None:
    run_dir.mkdir(parents=True)
    build_sha = "a" * 40
    scope = "confirmation-test"
    config = {
        "model": MODEL,
        "temperature": 0,
        "enable_thinking": False,
        "max_tokens": 1024,
    }
    bootstrap = {"method": "group_cluster_bootstrap", "samples": 2000, "seed": 7}
    arms = ["R1", "R4.1", "R4.2", "R3"]
    calls: list[tuple[str, str, str, str, str, int, int]] = []
    for query_id in ("q0", "q1"):
        for arm in arms:
            calls.append((query_id, arm, "answer", "0.01", "100", 100, 10))
        calls.append((query_id, "R3", "selector", "0.005", "50", 50, 5))
    for query_id, arm in (("q0", "R4.1"), ("q0", "R4.2")):
        calls.append((query_id, arm, "selector", "0.005", "50", 50, 5))

    ledger_rows = []
    for query_id, arm, stage, cost, _amount, input_tokens, output_tokens in calls:
        logical_key = f"{scope}/{query_id}/{arm}/{stage}"
        attempt_key = f"{logical_key}#attempt=0"
        ledger_rows.append(
            {
                "event": "reserve",
                "key": attempt_key,
                "logical_key": logical_key,
                "attempt": 0,
                "amount": cost,
            }
        )
        ledger_rows.append(
            {
                "event": "settle",
                "key": attempt_key,
                "logical_key": logical_key,
                "attempt": 0,
                "status": "OK",
                "cost_cny": cost,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "served_model": MODEL,
                "finish_reason": "stop",
                "content": RAW_LEDGER_SENTINEL,
                "latency_ms": 123.45,
            }
        )
    (run_dir / "ledger.jsonl").write_text(
        "\n".join(json.dumps(row) for row in ledger_rows) + "\n", encoding="utf-8"
    )
    (run_dir / "scores.jsonl").write_text(RAW_SCORE_SENTINEL, encoding="utf-8")
    (run_dir / "pilot_scores.jsonl").write_text(RAW_SCORE_SENTINEL, encoding="utf-8")

    def arm_metrics(
        cases: int, selector_calls: int, answer_cost: str, selector_cost: str
    ) -> dict[str, object]:
        return {
            "cases": cases,
            "total_physical_attempts": cases + selector_calls,
            "answer_prompt_tokens": cases * 100,
            "answer_completion_tokens": cases * 10,
            "selector_prompt_tokens": selector_calls * 50,
            "selector_completion_tokens": selector_calls * 5,
            "total_cost_cny": answer_cost,
            "extra_llm_call_share": selector_calls / cases,
        }

    manifest = {
        "schema": "p1-05-e45-run-v1",
        "experiment": "P1-05",
        "build_sha": build_sha,
        "scope": scope,
        "cases": 2,
        "groups": 2,
        "arms": arms,
        "candidate_artifact_sha256": "1" * 64,
        "candidate_sha256": "2" * 64,
        "source_sha256": "3" * 64,
        "route_artifact_sha256": "4" * 64,
        "route_trigger_counts": {"R4.1": 1, "R4.2": 1},
        "generation": config,
        "selector": config,
        "pricing": {"input": "2", "output": "8"},
        "max_cny": "15",
        "timeout_seconds": 90.0,
        "retry": {"max_retries": 3, "delay_seconds": [2, 6, 15]},
        "concurrency": 4,
        "bootstrap": bootstrap,
    }
    pilot_ledger = {
        "reserve_events": 7,
        "settle_events": 7,
        "locked_events": 0,
        "pending_reserve_events": 0,
        "pending_reserved_cny": "0",
        "confirmed_usage_cost_cny": "0.055",
        "locked_unconfirmed_cost_cny": "0",
        "total_occupied_cny": "0.055",
    }
    pilot = {
        "schema": "p1-05-e45-pilot-v1",
        "status": "SUCCEEDED",
        "experiment": "P1-05",
        "build_sha": build_sha,
        "scope": scope,
        "pilot_mode": "confirmation_prefix",
        "concurrency": 4,
        "timeout_seconds": 90.0,
        "cases": 1,
        "case_ids": ["q0"],
        "cost_cny": "0.055",
        "method": "linear_scale_from_10_case_pilot",
        "projected_total_cost_cny": "0.11",
        "max_cny": "15",
        "within_budget": True,
        "ledger_after_pilot": pilot_ledger,
        "metrics": {"R1": arm_metrics(1, 0, "0.01", "0")},
        "paid_api_calls": 7,
    }
    metrics = {
        "R1": arm_metrics(2, 0, "0.02", "0"),
        "R4.1": arm_metrics(2, 1, "0.025", "0"),
        "R4.2": arm_metrics(2, 1, "0.025", "0"),
        "R3": arm_metrics(2, 2, "0.03", "0"),
    }
    points = [
        {
            "arm": arm,
            "mean_f1": 0.4 + index * 0.05,
            "mean_em": 0.25,
            "cost_per_item_cny": "0.01",
            "total_cost_cny": "0.02",
            "p50_latency_ms": 100.0,
            "p95_latency_ms": 200.0,
            "extra_llm_call_share": 0.0,
            "answer_f1_ci_95": [0.3, 0.5],
            "pareto_optimal": True,
            "dominated_by": [],
        }
        for index, arm in enumerate(arms)
    ]
    summary = {
        "schema": "p1-05-e45-summary-v1",
        "status": "SUCCEEDED",
        "experiment": "P1-05",
        "build_sha": build_sha,
        "scope": scope,
        "cases": 2,
        "groups": 2,
        "arms": arms,
        "concurrency": 4,
        "timeout_seconds": 90.0,
        "model": config,
        "selector": config,
        "max_cny": "15",
        "bootstrap": bootstrap,
        "pilot": pilot,
        "metrics": metrics,
        "paired_comparisons": {},
        "pareto": {
            "quality_metric": "answer_f1",
            "cost_metric": "cost_per_item_cny",
            "points": points,
            "frontier": points,
            "svg": "pareto.svg",
        },
        "cost": {
            "reserve_events": 12,
            "settle_events": 12,
            "locked_events": 0,
            "pending_reserve_events": 0,
            "pending_reserved_cny": "0",
            "confirmed_usage_cost_cny": "0.10",
            "locked_unconfirmed_cost_cny": "0",
            "total_occupied_cny": "0.10",
            "pilot_cost_cny": "0.055",
            "confirmation_rows_cost_cny": "0.10",
            "pilot_counted_once_in_confirmation": True,
            "known_prompt_tokens": 1000,
            "known_completion_tokens": 100,
            "reconciliation_matches": True,
        },
    }
    _write_json(run_dir / "manifest.json", manifest)
    _write_json(run_dir / "pilot.json", pilot)
    _write_json(run_dir / "summary.json", summary)


def test_publishes_sanitized_derived_evidence_and_reconciles(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    evidence_dir = tmp_path / "evidence"
    _write_fixture(run_dir)

    digest = publish_p1_05_evidence(
        run_dir=run_dir,
        evidence_dir=evidence_dir,
        expected_cases=2,
        expected_pilot_cases=1,
    )

    formal_path = evidence_dir / "p1_05_formal_100.json"
    pilot_path = evidence_dir / "p1_05_pilot_10.json"
    svg_path = evidence_dir / "p1_05_pareto.svg"
    assert formal_path.is_file() and pilot_path.is_file() and svg_path.is_file()
    assert digest["ledger"]["physical_attempts"] == 12
    formal = json.loads(formal_path.read_text(encoding="utf-8"))
    pilot = json.loads(pilot_path.read_text(encoding="utf-8"))
    assert formal["schema"] == "p1-05-e45-formal-evidence-v1"
    assert pilot["schema"] == "p1-05-e45-pilot-evidence-v1"
    assert formal["summary"]["status"] == "SUCCEEDED"
    audit = formal["ledger_audit"]
    assert audit["event_counts"] == {"reserve": 12, "settle": 12}
    assert audit["physical_attempts"] == 12
    assert audit["logical_calls"] == 12
    assert audit["retries"] == 0
    assert audit["attempts_per_logical_call"] == {"1": 12}
    assert Decimal(audit["total_occupied_cny"]) == Decimal("0.10")
    assert audit["pilot_prefix"]["reserve_events"] == 7
    assert Decimal(audit["pilot_prefix"]["total_occupied_cny"]) == Decimal("0.055")
    assert audit["by_arm_stage"]["R4.1"]["answer_stage"]["logical_calls"] == 2
    assert audit["by_arm_stage"]["R4.1"]["selector_stage"]["logical_calls"] == 1
    assert audit["by_arm_stage"]["R3"]["selector_stage"]["logical_calls"] == 2
    assert audit["by_arm_stage"]["R1"]["selector_stage"]["logical_calls"] == 0
    assert audit["reconciliation"] == {
        "summary_cost_matches_ledger": True,
        "summary_tokens_match_ledger": True,
        "summary_arm_metrics_match_ledger": True,
        "manifest_route_counts_match_ledger": True,
        "pilot_artifact_matches_ledger": True,
        "pilot_counted_once_in_confirmation": True,
    }
    assert formal["publication_policy"]["raw_text_included"] is False
    assert formal["publication_policy"]["per_trial_scores_included"] is False
    assert pilot["pilot"]["status"] == "SUCCEEDED"
    assert pilot["pilot"]["paid_api_calls"] == 7

    published_text = (
        formal_path.read_text(encoding="utf-8")
        + pilot_path.read_text(encoding="utf-8")
        + svg_path.read_text(encoding="utf-8")
    )
    assert RAW_LEDGER_SENTINEL not in published_text
    assert RAW_SCORE_SENTINEL not in published_text
    assert '"content"' not in published_text
    assert '"logical_key"' not in published_text
    assert svg_path.read_text(encoding="utf-8").startswith("<svg")


def test_refuses_provisional_summary_and_writes_nothing(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    evidence_dir = tmp_path / "evidence"
    _write_fixture(run_dir)
    summary_path = run_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["status"] = "RUNNING"
    _write_json(summary_path, summary)

    with pytest.raises(ValueError, match="not SUCCEEDED"):
        publish_p1_05_evidence(
            run_dir=run_dir,
            evidence_dir=evidence_dir,
            expected_cases=2,
            expected_pilot_cases=1,
        )
    assert not evidence_dir.exists()


def test_ledger_mismatch_fails_before_writing_outputs(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    evidence_dir = tmp_path / "evidence"
    _write_fixture(run_dir)
    ledger_path = run_dir / "ledger.jsonl"
    rows = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    next(row for row in rows if row["event"] == "settle")["cost_cny"] = "0.02"
    ledger_path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="confirmed_usage_cost_cny"):
        publish_p1_05_evidence(
            run_dir=run_dir,
            evidence_dir=evidence_dir,
            expected_cases=2,
            expected_pilot_cases=1,
        )
    assert not evidence_dir.exists()
