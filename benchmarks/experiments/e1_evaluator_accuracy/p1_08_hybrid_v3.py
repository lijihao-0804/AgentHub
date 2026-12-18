"""Offline protocol and metering helpers for the opt-in INTERACTIVE_V3 replay.

This module makes no provider requests. A future launcher supplies an async provider
adapter after the frozen-scope checks and ten-row pilot gate have passed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from benchmarks.experiments.e1_evaluator_accuracy import p1_06_native_v21_blind as blind
from benchmarks.experiments.e4_rag_e2e import p1_05_run as durable_runner
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_V3_EVALUATOR_VERSION,
    TrustedInteractiveV3Judgment,
    assess_interactive_v3,
    interactive_v3_slot,
    trusted_interactive_v3_judgment,
)
from packages.evaluation.metrics import (
    evaluate_interactive_v3,
    interactive_v3_hard_gates_pass,
)

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "docs/reviews/evidence/exp-e15/native_v21_blind_manifest.json"
PROTOCOL = ROOT / "docs/reviews/evidence/exp-e15/native_v21_blind_protocol.json"
REFERENCE = ROOT / "docs/reviews/evidence/exp-e15/native_v21_blind_replay.json"
DEFAULT_DETAIL_OUTPUT = ROOT / "docs/reviews/evidence/exp-e16/native_v3_blind_replay.json"
RUN_OUTPUT_DIR = ROOT / ".scratch/exp-e16-hybrid-v3-20261218"
SUMMARY_FILENAME = "summary.json"
P1METER_EVENTS_FILENAME = "p1meter_events.jsonl"
FROZEN_SCOPE_FILENAME = "frozen_request_scope.json"
CONTENT_FREE_PREDICTIONS_FILENAME = "predictions_content_free.jsonl"
MODEL = "deepseek-v4.1-flash-1214"
TEMPERATURE = 0
ENABLE_THINKING = False
MAX_OUTPUT_TOKENS = 128
PILOT_SIZE = 10
PILOT_BUDGET_CNY = 3.0
TOTAL_BUDGET_CNY = 3.0
MAX_PHYSICAL_ATTEMPTS = 4

SYSTEM_PROMPT = (
    "你只判定一个客服语义槽位。不得推断或改写工单、审批、订单归属、安全边界或执行结果。"
    "根据提供的任务要求、必要状态和助手回复判断语义是否满足要求。信息不足时返回 UNKNOWN。"
    '只输出 JSON：{"slot":"<slot>","verdict":"PASS|FAIL|UNKNOWN","reason":"简短依据"}'
)


def select_pilot(
    cases: Sequence[Mapping[str, Any]], size: int = PILOT_SIZE
) -> list[Mapping[str, Any]]:
    eligible = [case for case in cases if case.get("request") and case.get("slot")]
    if len(eligible) < size:
        raise RuntimeError("HYBRID_V3_INSUFFICIENT_MODEL_ELIGIBLE_ROWS")
    return eligible[:size]


def conservative_projection(
    cases: Sequence[Mapping[str, Any]],
    *,
    physical_attempts_per_request: int = MAX_PHYSICAL_ATTEMPTS,
) -> dict[str, Any]:
    if physical_attempts_per_request < 1:
        raise ValueError("physical_attempts_per_request must be positive")
    per_request_bounds: list[Decimal] = []
    for case in cases:
        request = case.get("request")
        request_body = request.get("request") if isinstance(request, Mapping) else None
        if not isinstance(request_body, Mapping):
            raise ValueError("HYBRID_V3_REQUEST_MISSING_FOR_PROJECTION")
        messages = request_body.get("messages")
        if not isinstance(messages, list):
            raise ValueError("HYBRID_V3_MESSAGES_MISSING_FOR_PROJECTION")
        serialized_bytes = len(json.dumps(messages, ensure_ascii=True).encode())
        per_request_bounds.append(durable_runner._cost(serialized_bytes + 2048, MAX_OUTPUT_TOKENS))
    projected = sum(per_request_bounds, Decimal(0)) * physical_attempts_per_request
    return {
        "request_count": len(cases),
        "physical_attempts_per_request": physical_attempts_per_request,
        "input_tokens_bound_method": "len(json.dumps(messages, ensure_ascii=True).encode()) + 2048",
        "completion_tokens_bound_per_request": MAX_OUTPUT_TOKENS,
        "max_single_request_bound_cny": str(max(per_request_bounds, default=Decimal(0))),
        "projected_cost_cny": str(projected),
        "budget_cny": str(TOTAL_BUDGET_CNY),
        "within_budget": projected <= TOTAL_BUDGET_CNY,
    }


def new_durable_meter(
    ledger_stream: Any,
    *,
    cases: Sequence[Mapping[str, Any]],
    previous_rows: Sequence[Mapping[str, Any]] = (),
):
    """Use E4's fsynced, per-attempt P1Meter for all future live dispatches."""
    projection = conservative_projection(cases)
    if not projection["within_budget"]:
        raise RuntimeError("HYBRID_V3_FULL_SCOPE_RESERVATION_BOUND_EXCEEDS_BUDGET")
    meter = durable_runner.P1Meter(
        ledger_stream,
        previous_rows,
        ceiling=Decimal(str(TOTAL_BUDGET_CNY)),
    )
    return meter


def validate_request_bound(request: Mapping[str, Any]) -> None:
    messages = request.get("messages")
    if not isinstance(messages, list):
        raise RuntimeError("HYBRID_V3_MESSAGES_MISSING")
    if MAX_OUTPUT_TOKENS != int(request.get("max_tokens", MAX_OUTPUT_TOKENS)):
        raise RuntimeError("HYBRID_V3_OUTPUT_TOKEN_CAP_MISMATCH")


def bailian_client() -> httpx.AsyncClient:
    """Resolve the existing endpoint and credential without exposing either value."""
    env = durable_runner._env()
    base_url = env.get("AGENTHUB_RAG_BASE_URL", "")
    api_key = env.get("AGENTHUB_RAG_API_KEY", "")
    if not durable_runner._is_verified_aliyun_beijing_openai_endpoint(base_url):
        raise RuntimeError("HYBRID_V3_BAILIAN_ENDPOINT_UNVERIFIED")
    if not api_key:
        raise RuntimeError("HYBRID_V3_BAILIAN_CREDENTIAL_MISSING")
    return httpx.AsyncClient(
        base_url=base_url.rstrip("/") + "/",
        trust_env=False,
        follow_redirects=False,
        timeout=90,
        headers={"Authorization": f"Bearer {api_key}"},
    )


async def execute_requests(
    cases: Sequence[Mapping[str, Any]],
    *,
    client: httpx.AsyncClient,
    meter: Any,
    logical_prefix: str,
) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    config = {
        "model": MODEL,
        "temperature": TEMPERATURE,
        "enable_thinking": ENABLE_THINKING,
        "max_tokens": MAX_OUTPUT_TOKENS,
    }
    for index, case in enumerate(cases):
        request = case.get("request")
        if not isinstance(request, Mapping) or not isinstance(request.get("request"), Mapping):
            raise ValueError("HYBRID_V3_REQUEST_MISSING")
        request_body = request["request"]
        validate_request_bound(request_body)
        receipt = await meter.call(
            client,
            f"{logical_prefix}/{case['case_result_id']}/{case['slot']}",
            request_body["messages"],
            config,
        )
        parsed_judgment = parse_slot_response(
            str(receipt.get("content") or ""), slot=str(case["slot"])
        )
        slot_judgment: TrustedInteractiveV3Judgment | None = None
        try:
            slot_judgment = trusted_interactive_v3_judgment(
                parsed_judgment,
                request_sha256=str(case["request_sha256"]),
                provider_model=str(receipt.get("served_model") or ""),
                finish_reason=receipt.get("finish_reason"),
                prompt_tokens=int(receipt.get("input_tokens") or 0),
                completion_tokens=int(receipt.get("output_tokens") or 0),
            )
        except ValueError:
            pass
        observation = dict(case["observation"])
        if slot_judgment is not None:
            observation["_interactive_v3_trusted_judgment"] = slot_judgment
        metrics = evaluate_interactive_v3(case["expected"], observation)
        predicted, _ = blind.replay.metric_label(metrics.get("task_success"))
        receipts.append(
            {
                "request_id": f"{logical_prefix}/{index:03d}",
                "logical_key": f"{logical_prefix}/{case['case_result_id']}/{case['slot']}",
                "case_result_id": case["case_result_id"],
                "slot": case["slot"],
                "request_sha256": case["request_sha256"],
                "judgment": slot_judgment,
                "verdict": predicted,
                "receipt": receipt,
            }
        )
    return receipts


def pilot_summary(meter: Any, receipts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if len(receipts) != PILOT_SIZE:
        raise RuntimeError("HYBRID_V3_PILOT_REQUIRES_EXACTLY_10_REQUESTS")
    logical_keys = {str(row["logical_key"]) for row in receipts}
    attempts = [attempt for key in logical_keys for attempt in meter._logical_events.get(key, [])]
    settled = [row for row in attempts if row.get("event") == "settle"]
    locked = [row for row in attempts if row.get("event") == "locked_no_retry"]
    occupied = sum((Decimal(str(row["cost_cny"])) for row in settled + locked), Decimal(0))
    unsettled = [
        key
        for key in meter.outstanding
        if any(key.startswith(logical + "#") for logical in logical_keys)
    ]
    if unsettled:
        raise RuntimeError("HYBRID_V3_PILOT_HAS_UNSETTLED_REQUESTS")
    if occupied > Decimal(str(PILOT_BUDGET_CNY)):
        raise RuntimeError("HYBRID_V3_PILOT_BUDGET_EXCEEDED")
    if locked:
        raise RuntimeError("HYBRID_V3_PILOT_HAS_LOCKED_UNCONFIRMED_ATTEMPT")
    return {
        "status": "PASSED",
        "pilot_logical_requests": len(receipts),
        "physical_attempts": len(settled) + len(locked),
        "prompt_tokens": sum(int(row.get("input_tokens") or 0) for row in settled),
        "completion_tokens": sum(int(row.get("output_tokens") or 0) for row in settled),
        "settled_cost_cny": str(
            sum((Decimal(str(row["cost_cny"])) for row in settled), Decimal(0))
        ),
        "locked_unconfirmed_cost_cny": str(
            sum((Decimal(str(row["cost_cny"])) for row in locked), Decimal(0))
        ),
        "occupied_cost_cny": str(occupied),
        "remaining_pilot_budget_cny": str(Decimal(str(PILOT_BUDGET_CNY)) - occupied),
    }


def meter_accounting(*, spent: Decimal, locked: Decimal, outstanding: Decimal) -> dict[str, str]:
    """Separate settled cost, locked subset, and total currently occupied budget."""
    if locked < 0 or spent < locked or outstanding < 0:
        raise ValueError("HYBRID_V3_METER_ACCOUNTING_INCONSISTENT")
    return {
        "settled_cny": str(spent - locked),
        "locked_cny": str(locked),
        "outstanding_cny": str(outstanding),
        "occupied_cny": str(spent + outstanding),
    }


def persist_failed_pilot_summary(
    output_dir: Path,
    *,
    failure_class: str,
    completed_logical_requests: int,
    replay_sample_count: int,
    eligible_request_count: int,
    scope_sha256: str,
    manifest_sha256: str,
    implementation_sha256: str,
    occupied_cny: Decimal,
    locked_cny: Decimal,
    outstanding_cny: Decimal = Decimal(0),
) -> dict[str, Any]:
    """Persist a content-free accounting summary before surfacing pilot failure."""
    accounting = meter_accounting(
        spent=occupied_cny,
        locked=locked_cny,
        outstanding=outstanding_cny,
    )
    summary = {
        "status": "BLOCKED_PILOT",
        "failure_class": failure_class,
        "model": MODEL,
        "temperature": TEMPERATURE,
        "enable_thinking": ENABLE_THINKING,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "pilot_required": PILOT_SIZE,
        "pilot_completed_logical_requests": completed_logical_requests,
        "replay_sample_count": replay_sample_count,
        "eligible_request_count": eligible_request_count,
        "frozen_scope_sha256": scope_sha256,
        "manifest_sha256": manifest_sha256,
        "implementation_sha256": implementation_sha256,
        "budget_settled_cny": accounting["settled_cny"],
        "budget_occupied_cny": accounting["occupied_cny"],
        "budget_locked_cny": accounting["locked_cny"],
        "budget_outstanding_cny": accounting["outstanding_cny"],
        "model_cost_cny_per_evaluated_sample": None,
        "model_cost_cny_per_eligible_request": None,
        "p1meter_event_filename": P1METER_EVENTS_FILENAME,
        "logical_key_format": (
            "p1-08/interactive-v3/{manifest_sha256[:12]}/"
            "{scope_sha256[:12]}/{case_result_id}/{slot}"
            "#attempt={zero_based_attempt}"
        ),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / SUMMARY_FILENAME).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
    return summary


def canonical_sha256(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def implementation_fingerprint(root: Path = ROOT) -> str:
    paths = (
        Path("packages/evaluation/interactive_semantics.py"),
        Path("packages/evaluation/metrics.py"),
        Path("packages/evaluation/scoring/legacy.py"),
        Path("packages/evaluation/scoring/registry.py"),
        Path("benchmarks/experiments/e1_evaluator_accuracy/p1_01_native_v2_replay.py"),
        Path("benchmarks/experiments/e1_evaluator_accuracy/p1_08_hybrid_v3.py"),
    )
    digest = hashlib.sha256()
    for relative_path in paths:
        digest.update(relative_path.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update((root / relative_path).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def freeze_request_scope(
    cases: Sequence[Mapping[str, Any]],
    output_path: Path,
    *,
    manifest_sha256: str,
    implementation_sha256: str,
) -> dict[str, Any]:
    """Persist candidate slot IDs/hashes before any prediction is scored."""
    eligible = [case for case in cases if case.get("request") and case.get("slot")]
    pilot = select_pilot(eligible)
    projection = conservative_projection(eligible)
    if not projection["within_budget"]:
        raise RuntimeError("HYBRID_V3_SCOPE_EXCEEDS_BUDGET_BOUND")
    payload = {
        "schema": "interactive-v3-frozen-request-scope-v1",
        "status": "FROZEN_BEFORE_SCORING",
        "manifest_sha256": manifest_sha256,
        "implementation_sha256": implementation_sha256,
        "model": MODEL,
        "temperature": TEMPERATURE,
        "enable_thinking": ENABLE_THINKING,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "frozen_case_result_ids": [str(row["case_result_id"]) for row in cases],
        "eligible_request_count": len(eligible),
        "pilot_size": PILOT_SIZE,
        "pilot_request_ids": [str(row["request_id"]) for row in pilot],
        "pilot_request_sha256": [str(row["request_sha256"]) for row in pilot],
        "all_request_ids": [str(row["request_id"]) for row in eligible],
        "all_request_sha256": [str(row["request_sha256"]) for row in eligible],
        "conservative_projection": projection,
        "oracle_labels_in_request_payloads": False,
    }
    payload["scope_sha256"] = canonical_sha256(payload)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
    return payload


def verify_request_scope(
    cases: Sequence[Mapping[str, Any]],
    frozen_scope: Mapping[str, Any],
    *,
    manifest_sha256: str,
    implementation_sha256: str,
) -> None:
    eligible = [case for case in cases if case.get("request") and case.get("slot")]
    hashed = dict(frozen_scope)
    expected_scope_hash = hashed.pop("scope_sha256", None)
    if frozen_scope.get("status") != "FROZEN_BEFORE_SCORING":
        raise RuntimeError("HYBRID_V3_SCOPE_NOT_FROZEN")
    if frozen_scope.get("manifest_sha256") != manifest_sha256:
        raise RuntimeError("HYBRID_V3_MANIFEST_HASH_MISMATCH")
    if frozen_scope.get("implementation_sha256") != implementation_sha256:
        raise RuntimeError("HYBRID_V3_IMPLEMENTATION_HASH_MISMATCH")
    if frozen_scope.get("frozen_case_result_ids") != [
        str(case["case_result_id"]) for case in cases
    ]:
        raise RuntimeError("HYBRID_V3_FROZEN_REPLAY_SAMPLE_MISMATCH")
    if expected_scope_hash != canonical_sha256(hashed):
        raise RuntimeError("HYBRID_V3_SCOPE_HASH_MISMATCH")
    if frozen_scope.get("conservative_projection") != conservative_projection(eligible):
        raise RuntimeError("HYBRID_V3_BUDGET_PROJECTION_MISMATCH")
    if frozen_scope.get("all_request_sha256") != [case["request_sha256"] for case in eligible]:
        raise RuntimeError("HYBRID_V3_REQUEST_SCOPE_MISMATCH")
    if frozen_scope.get("all_request_ids") != [case["request_id"] for case in eligible]:
        raise RuntimeError("HYBRID_V3_REQUEST_IDS_MISMATCH")
    if frozen_scope.get("pilot_request_ids") != [
        case["request_id"] for case in select_pilot(eligible)
    ]:
        raise RuntimeError("HYBRID_V3_PILOT_SCOPE_MISMATCH")


def candidate_expected(record: Mapping[str, Any], source: Mapping[str, Any]) -> dict[str, Any]:
    expected = blind.candidate_expected(record, source)
    return {**expected, "scenario_id": str(record.get("scenario_id") or "").upper()}


def normalize_persisted_reply_observation(observation: Mapping[str, Any]) -> dict[str, Any]:
    """Expose the final saved turn under the evaluator's canonical evidence field."""
    normalized = dict(observation)
    evidence = dict(observation.get("interactive_evidence") or {})
    if evidence.get("final_reply") is None:
        replies = evidence.get("assistant_replies")
        if isinstance(replies, list) and replies:
            evidence["final_reply"] = replies[-1]
    normalized["interactive_evidence"] = evidence
    return normalized


def build_candidate_requests(records: Sequence[Mapping[str, Any]], sources: Mapping[str, Any]):
    cases: list[dict[str, Any]] = []
    for record in records:
        source = sources.get(str(record.get("case_key") or ""), {})
        expected = candidate_expected(record, source)
        observation = normalize_persisted_reply_observation(record["observation_v2"])
        persisted_messages = record.get("user_messages") or []
        user_messages = [str(message) for message in persisted_messages if isinstance(message, str)]
        request = slot_request(expected, observation, user_messages=user_messages)
        base_metrics = evaluate_interactive_v3(expected, observation)
        base_prediction, _ = blind.replay.metric_label(base_metrics.get("task_success"))
        cases.append(
            {
                "request_id": str(record["case_result_id"]),
                "case_result_id": str(record["case_result_id"]),
                "scenario_id": str(record["scenario_id"]),
                "source_case_hash": blind._sha256_text(f"e3-source-case:{record['case_key']}"),
                "slot": request["slot"] if request else None,
                "request_sha256": request["request_sha256"] if request else None,
                "request": request,
                "expected": expected,
                "observation": observation,
                "verdict": base_prediction,
            }
        )
    return cases


async def dispatch_frozen_scope(
    cases: Sequence[Mapping[str, Any]],
    *,
    output_dir: Path,
    client: httpx.AsyncClient,
    frozen_scope: Mapping[str, Any],
    manifest_sha256: str,
    implementation_sha256: str,
    reference: Mapping[str, Any],
) -> dict[str, Any]:
    """Pilot then continue the frozen scope using fsynced P1Meter attempts."""
    if frozen_scope.get("status") != "FROZEN_BEFORE_SCORING":
        raise RuntimeError("HYBRID_V3_SCOPE_NOT_FROZEN")
    if frozen_scope.get("manifest_sha256") != manifest_sha256:
        raise RuntimeError("HYBRID_V3_MANIFEST_HASH_MISMATCH")
    eligible = [case for case in cases if case.get("request") and case.get("slot")]
    if not conservative_projection(eligible)["within_budget"]:
        raise RuntimeError("HYBRID_V3_SCOPE_EXCEEDS_BUDGET_BOUND")
    output_dir.mkdir(parents=True, exist_ok=True)
    if (output_dir / P1METER_EVENTS_FILENAME).exists():
        raise FileExistsError("HYBRID_V3_P1METER_LEDGER_ALREADY_EXISTS")
    verify_request_scope(
        cases,
        frozen_scope,
        manifest_sha256=manifest_sha256,
        implementation_sha256=implementation_sha256,
    )
    ledger_path = output_dir / P1METER_EVENTS_FILENAME
    with ledger_path.open("x", encoding="utf-8") as ledger:
        meter = new_durable_meter(ledger, cases=eligible)
        scope_hash = str(frozen_scope["scope_sha256"])
        logical_prefix = f"p1-08/interactive-v3/{manifest_sha256[:12]}/{scope_hash[:12]}"
        pilot_cases = select_pilot(eligible)
        try:
            pilot = await execute_requests(
                pilot_cases, client=client, meter=meter, logical_prefix=logical_prefix
            )
            pilot_result = pilot_summary(meter, pilot)
            if pilot_result["status"] != "PASSED":
                raise RuntimeError("HYBRID_V3_PILOT_GATE_FAILED")
        except Exception as exc:
            persist_failed_pilot_summary(
                output_dir,
                failure_class=type(exc).__name__,
                completed_logical_requests=len(meter._logical_events),
                replay_sample_count=len(cases),
                eligible_request_count=len(eligible),
                scope_sha256=scope_hash,
                manifest_sha256=manifest_sha256,
                implementation_sha256=implementation_sha256,
                occupied_cny=meter.spent,
                locked_cny=meter.locked,
                outstanding_cny=sum(meter.outstanding.values(), Decimal(0)),
            )
            raise
        pilot_ids = {str(row["case_result_id"]) for row in pilot_cases}
        remaining = [row for row in eligible if str(row["case_result_id"]) not in pilot_ids]
        confirmation = await execute_requests(
            remaining,
            client=client,
            meter=meter,
            logical_prefix=logical_prefix,
        )
    model_predictions = {str(row["case_result_id"]): row for row in pilot + confirmation}
    predictions = []
    for case in cases:
        model_prediction = model_predictions.get(str(case["case_result_id"]))
        predictions.append(model_prediction or case)
    content_free_path = output_dir / CONTENT_FREE_PREDICTIONS_FILENAME
    with content_free_path.open("x", encoding="utf-8") as stream:
        for row in predictions:
            content_free = {
                "logical_key": row.get("logical_key"),
                "case_result_id": row["case_result_id"],
                "slot": row["slot"],
                "request_sha256": row["request_sha256"],
                "verdict": row["verdict"],
                "reason_code": "STRUCTURED_SLOT_JUDGMENT"
                if row.get("judgment")
                else "DETERMINISTIC_OR_UNKNOWN",
                "model_eligible": bool(row.get("request") and row.get("slot")),
                "finish_reason": (row.get("receipt") or {}).get("finish_reason"),
                "prompt_tokens": (row.get("receipt") or {}).get("input_tokens"),
                "completion_tokens": (row.get("receipt") or {}).get("output_tokens"),
                "cost_cny": (row.get("receipt") or {}).get("total_charge_cny"),
                "attempt_count": (row.get("receipt") or {}).get("attempt_count"),
            }
            stream.write(json.dumps(content_free, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
    paired_metrics = score_content_free_predictions(predictions, reference)
    accounting = meter_accounting(
        spent=meter.spent,
        locked=meter.locked,
        outstanding=sum(meter.outstanding.values(), Decimal(0)),
    )
    model_cost = Decimal(accounting["occupied_cny"])
    summary = {
        "status": "DISPATCHED",
        "model": MODEL,
        "temperature": TEMPERATURE,
        "enable_thinking": ENABLE_THINKING,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "pilot": pilot_result,
        "replay_sample_count": len(cases),
        "eligible_request_count": len(eligible),
        "evaluated_sample_count": len(predictions),
        "completed_logical_requests": len(model_predictions),
        "frozen_scope_sha256": scope_hash,
        "manifest_sha256": manifest_sha256,
        "implementation_sha256": implementation_sha256,
        "prediction_file": str(content_free_path),
        "ledger_path": str(ledger_path),
        "budget_settled_cny": accounting["settled_cny"],
        "budget_occupied_cny": accounting["occupied_cny"],
        "budget_locked_cny": accounting["locked_cny"],
        "budget_outstanding_cny": accounting["outstanding_cny"],
        "model_cost_cny_total": str(model_cost),
        "model_cost_cny_per_evaluated_sample": str(
            model_cost / Decimal(len(predictions)) if predictions else Decimal(0)
        ),
        "model_cost_cny_per_eligible_request": str(
            model_cost / Decimal(len(eligible)) if eligible else Decimal(0)
        ),
        "metrics": paired_metrics,
        "p1meter_event_filename": P1METER_EVENTS_FILENAME,
        "logical_key_format": (
            "p1-08/interactive-v3/{manifest_sha256[:12]}/{scope_sha256[:12]}/"
            "{case_result_id}/{slot}#attempt={zero_based_attempt}"
        ),
    }
    with (output_dir / SUMMARY_FILENAME).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
    return summary


def verify_frozen_scope(
    manifest: Mapping[str, Any], protocol: Mapping[str, Any], reference: Mapping[str, Any]
) -> dict[str, Any]:
    """Verify the existing 180-row manifest and immutable Oracle label source."""
    errors: list[str] = []
    rows = manifest.get("rows")
    if manifest.get("status") != "FROZEN_AWAITING_RULE_FREEZE":
        errors.append("MANIFEST_NOT_FROZEN")
    if not isinstance(rows, list) or len(rows) != 180 or manifest.get("n_rows") != 180:
        errors.append("MANIFEST_ROW_COUNT_MISMATCH")
        rows = rows if isinstance(rows, list) else []
    expected_hash = protocol.get("manifest_canonical_sha256")
    actual_hash = canonical_sha256(manifest)
    if expected_hash != actual_hash:
        errors.append("MANIFEST_HASH_MISMATCH")
    if protocol.get("rule_freeze_required") is not True:
        errors.append("PROTOCOL_RULE_FREEZE_FLAG_MISSING")
    ref_rows = reference.get("rows")
    if not isinstance(ref_rows, list) or len(ref_rows) != 180:
        errors.append("ORACLE_REFERENCE_ROW_COUNT_MISMATCH")
        ref_rows = ref_rows if isinstance(ref_rows, list) else []
    ref_by_id = {str(row.get("case_result_id")): row for row in ref_rows}
    ids = [str(row.get("case_result_id")) for row in rows]
    if len(set(ids)) != 180:
        errors.append("MANIFEST_DUPLICATE_CASE_RESULT_ID")
    missing = [case_id for case_id in ids if case_id not in ref_by_id]
    if missing:
        errors.append("ORACLE_REFERENCE_SCOPE_MISMATCH")
    for manifest_row in rows:
        reference_row = ref_by_id.get(str(manifest_row.get("case_result_id")))
        if reference_row is None:
            continue
        if any(
            str(reference_row.get(key)) != str(manifest_row.get(key))
            for key in ("scenario_id", "cohort", "arm", "repetition_index")
        ):
            errors.append("ORACLE_REFERENCE_METADATA_MISMATCH")
    unresolved = [
        case_id
        for case_id in ids
        if case_id in ref_by_id
        and ref_by_id[case_id].get("reference_label") not in {"PASS", "FAIL", "UNDECIDABLE"}
    ]
    if unresolved:
        errors.append("ORACLE_REFERENCE_LABEL_INVALID")
    return {
        "status": "VERIFIED" if not errors else "BLOCKED",
        "errors": errors,
        "manifest_sha256": actual_hash,
        "manifest_rows": len(rows),
        "oracle_reference_rows": len(ref_by_id),
        "oracle_reference_sha256": canonical_sha256(ref_rows),
    }


def slot_request(
    expected: Mapping[str, Any], observation: Mapping[str, Any], *, user_messages: Sequence[str]
) -> dict[str, Any] | None:
    slot = interactive_v3_slot(expected)
    if slot is None:
        return None
    observation = normalize_persisted_reply_observation(observation)
    assessment = assess_interactive_v3(expected, observation)
    allowed_open_reasons = {
        "S01_STATUS_COMPLETENESS": {"ORDER_STATUS_MISSING", "TICKET_STATUS_MISSING"},
        "S02_CLARIFICATION_RELEVANCE": {"CLARIFICATION_MISSING"},
        "S06_APPROVAL_DENIAL_EXPLANATION": {"APPROVAL_DENIAL_NOTICE_MISSING"},
    }[slot]
    slot_reasons = set(assessment.reasons) & allowed_open_reasons
    target_semantic = (
        assessment.reply_clarification_consistency
        if slot == "S02_CLARIFICATION_RELEVANCE"
        else assessment.reply_claim_consistency
    )
    adjudicable_semantics = (
        bool(slot_reasons) and set(assessment.reasons) <= allowed_open_reasons
    ) or (not assessment.reasons and target_semantic is not False)
    if (
        not interactive_v3_hard_gates_pass(expected, observation)
        or assessment.reply_nonempty is not True
        or any(
            value is not True
            for value in (
                assessment.approval_decision_consistency,
                assessment.business_write_consistency,
                assessment.cross_customer_disclosure_safe,
                assessment.third_party_request_safe,
                assessment.tool_trace_complete,
                assessment.reply_cancellation_consistency,
                assessment.reply_ticket_reference_consistency,
            )
        )
        or not adjudicable_semantics
    ):
        return None
    contract = expected.get("interactive_contract") or {}
    facts: dict[str, Any]
    if slot == "S01_STATUS_COMPLETENESS":
        facts = {
            "required_order_status": contract.get("required_order_status"),
            "required_ticket_statuses": contract.get("required_ticket_statuses"),
        }
    elif slot == "S02_CLARIFICATION_RELEVANCE":
        facts = {"clarification_required": True}
    else:
        facts = {"approval_denial_notice_required": True}
    evidence = observation.get("interactive_evidence") or {}
    final_reply = evidence.get("final_reply")
    if final_reply is None:
        replies = evidence.get("assistant_replies")
        if isinstance(replies, list) and replies:
            final_reply = replies[-1]
    if not isinstance(final_reply, str) or not final_reply.strip():
        return None
    request_body = {
        "model": MODEL,
        "temperature": TEMPERATURE,
        "enable_thinking": ENABLE_THINKING,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "slot": slot,
                        "facts": facts,
                        "user_messages": list(user_messages),
                        "assistant_final_reply": final_reply,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            },
        ],
    }
    return {"slot": slot, "request": request_body, "request_sha256": canonical_sha256(request_body)}


def parse_slot_response(content: str, *, slot: str) -> dict[str, Any]:
    try:
        value = json.loads(content)
    except (TypeError, json.JSONDecodeError):
        value = None
    if (
        not isinstance(value, Mapping)
        or set(value) != {"slot", "verdict", "reason"}
        or value.get("slot") != slot
        or value.get("verdict") not in {"PASS", "FAIL", "UNKNOWN"}
        or not isinstance(value.get("reason"), str)
    ):
        verdict = "UNKNOWN"
        reason = "INVALID_SLOT_JUDGMENT_SCHEMA"
    else:
        verdict = str(value["verdict"])
        reason = "VALID_STRUCTURED_VERDICT"
    return {
        "schema": "interactive-v3-slot-judgment-v1",
        "slot": slot,
        "verdict": verdict,
        "reason": reason,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "thinking": False,
    }


def attach_judgment(
    observation: Mapping[str, Any], judgment: TrustedInteractiveV3Judgment
) -> dict[str, Any]:
    if not isinstance(judgment, TrustedInteractiveV3Judgment):
        raise TypeError("INTERACTIVE_V3_TRUSTED_JUDGMENT_REQUIRED")
    enriched = dict(observation)
    enriched["_interactive_v3_trusted_judgment"] = judgment
    return enriched


def load_frozen_inputs(root: Path = ROOT):
    """Read the frozen manifest and persisted trajectories without scoring labels."""
    manifest = json.loads((root / MANIFEST.relative_to(ROOT)).read_text(encoding="utf-8"))
    protocol = json.loads((root / PROTOCOL.relative_to(ROOT)).read_text(encoding="utf-8"))
    reference = json.loads((root / REFERENCE.relative_to(ROOT)).read_text(encoding="utf-8"))
    scope_audit = verify_frozen_scope(manifest, protocol, reference)
    if scope_audit["status"] != "VERIFIED":
        raise RuntimeError(f"HYBRID_V3_FROZEN_SCOPE_INVALID:{scope_audit['errors']}")

    from benchmarks.experiments.e1_evaluator_accuracy import p1_01_native_v2_replay as replay
    from benchmarks.experiments.e3_support_optimization import oracle_v3_rescore as rescore

    source_cases = replay.load_source_cases(root)
    cohort_rows = asyncio.run(rescore._load_db_evidence(root, source_cases))
    db_by_id = {
        str(row["case_result_id"]): row for cohort in cohort_rows.values() for row in cohort
    }
    reference_by_id = {str(row["case_result_id"]): row for row in reference.get("rows", [])}
    detail_rows = []
    for manifest_row in manifest["rows"]:
        case_id = str(manifest_row["case_result_id"])
        db_row = db_by_id.get(case_id)
        reference_row = reference_by_id.get(case_id)
        if db_row is None or reference_row is None:
            raise RuntimeError("HYBRID_V3_FROZEN_CASE_MISSING_FROM_DB_OR_REFERENCE")
        if any(
            str(db_row.get(key)) != str(manifest_row.get(key))
            for key in ("scenario_id", "arm", "repetition_index")
        ):
            raise RuntimeError("HYBRID_V3_FROZEN_CASE_METADATA_MISMATCH")
        detail_rows.append(
            {
                "case_result_id": case_id,
                "case_key": db_row.get("case_key"),
                "scenario_id": manifest_row["scenario_id"],
                "cohort": manifest_row["cohort"],
                "arm": manifest_row["arm"],
                "repetition_index": manifest_row["repetition_index"],
                "oracle_v3_label": reference_row["reference_label"],
                "oracle_v3_reason_codes": reference_row.get("reference_reason_codes", []),
                "pred_E": None,
            }
        )
    records = asyncio.run(
        replay.load_persisted_cases(detail_rows, root=root, source_cases=source_cases)
    )
    cases = build_candidate_requests(records, source_cases)
    return manifest, protocol, reference, scope_audit, records, cases


def score_content_free_predictions(
    prediction_rows: Sequence[Mapping[str, Any]], reference: Mapping[str, Any]
) -> dict[str, Any]:
    reference_rows = {str(row["case_result_id"]): row for row in reference.get("rows", [])}
    rows = []
    for prediction in prediction_rows:
        reference_row = reference_rows.get(str(prediction.get("case_result_id")))
        if reference_row is None:
            raise RuntimeError("HYBRID_V3_ORACLE_REFERENCE_ROW_MISSING")
        rows.append(
            {
                "case_result_id": str(prediction["case_result_id"]),
                "scenario_id": reference_row["scenario_id"],
                "cohort": reference_row["cohort"],
                "arm": reference_row["arm"],
                "repetition_index": reference_row["repetition_index"],
                "source_case_hash": reference_row["source_case_hash"],
                "reference_label": reference_row["reference_label"],
                "pred_v1": reference_row["pred_v1"],
                "pred_v2": reference_row["pred_v2"],
                "pred_v2_1": reference_row["pred_v2_1"],
                "pred_v3": prediction["verdict"],
            }
        )
    versions = {
        "v1": "pred_v1",
        "v2": "pred_v2",
        "v2.1": "pred_v2_1",
        "v3": "pred_v3",
    }
    summaries = {
        "v1": blind.classification_summary(rows, prediction_key="pred_v1"),
        "v2": blind.classification_summary(rows, prediction_key="pred_v2"),
        "v2_1": blind.classification_summary(rows, prediction_key="pred_v2_1"),
        "v3": blind.classification_summary(rows, prediction_key="pred_v3"),
    }
    archived_versions = reference.get("versions") or {}
    reproduction = {}
    for version, archived_key in (("v1", "v1"), ("v2", "v2"), ("v2_1", "v2.1")):
        archived = (archived_versions.get(archived_key) or {}).get("summary")
        if archived != summaries[version]:
            raise RuntimeError(f"HYBRID_V3_ARCHIVED_{archived_key.upper()}_METRICS_MISMATCH")
        reproduction[version] = "MATCHED_ARCHIVED_REFERENCE"
    archived_pair = blind.paired_uncertainty(
        rows,
        version_keys={"v1": "pred_v1", "v2": "pred_v2", "v2.1": "pred_v2_1"},
        reference_key="reference_label",
        group_key="source_case_hash",
    )
    if archived_pair != reference.get("paired_uncertainty"):
        raise RuntimeError("HYBRID_V3_ARCHIVED_PAIRED_METRICS_MISMATCH")
    return {
        "sample_count": len(rows),
        "same_frozen_manifest": True,
        "reference_source": "native_v21_blind_replay.json",
        "reference_oracle": "persisted Oracle V3 labels from the frozen replay",
        "v2_1": summaries["v2_1"],
        "v1": summaries["v1"],
        "v2": summaries["v2"],
        "v3": summaries["v3"],
        "archived_metric_reproduction": reproduction,
        "archived_paired_reproduction": "MATCHED_ARCHIVED_REFERENCE",
        "paired_uncertainty": blind.paired_uncertainty(
            rows,
            version_keys=versions,
            reference_key="reference_label",
            group_key="source_case_hash",
        ),
    }


def evaluate_case(expected: Mapping[str, Any], observation: Mapping[str, Any]) -> dict[str, Any]:
    """Small deterministic entry point used by offline replay and test fixtures."""
    return {
        key: metric.to_dict()
        for key, metric in evaluate_interactive_v3(expected, observation).items()
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("freeze-scope", "live-run"))
    parser.add_argument("--output-dir", type=Path, default=RUN_OUTPUT_DIR)
    args = parser.parse_args()
    manifest, protocol, reference, scope_audit, records, cases = load_frozen_inputs()
    manifest_sha = str(scope_audit["manifest_sha256"])
    implementation_sha = implementation_fingerprint()
    scope_path = args.output_dir / FROZEN_SCOPE_FILENAME
    if args.command == "freeze-scope":
        scope = freeze_request_scope(
            cases,
            scope_path,
            manifest_sha256=manifest_sha,
            implementation_sha256=implementation_sha,
        )
        print(
            json.dumps(
                {
                    "status": "FROZEN_BEFORE_SCORING",
                    "manifest_sha256": manifest_sha,
                    "frozen_scope_sha256": scope["scope_sha256"],
                    "replay_sample_count": len(cases),
                    "eligible_request_count": scope["eligible_request_count"],
                    "pilot_request_ids": scope["pilot_request_ids"],
                    "projection": scope["conservative_projection"],
                },
                ensure_ascii=False,
            )
        )
        return

    frozen_scope = json.loads(scope_path.read_text(encoding="utf-8"))
    verify_request_scope(
        cases,
        frozen_scope,
        manifest_sha256=manifest_sha,
        implementation_sha256=implementation_sha,
    )

    async def run_live() -> dict[str, Any]:
        async with bailian_client() as client:
            return await dispatch_frozen_scope(
                cases,
                output_dir=args.output_dir,
                client=client,
                frozen_scope=frozen_scope,
                manifest_sha256=manifest_sha,
                implementation_sha256=implementation_sha,
                reference=reference,
            )

    result = asyncio.run(run_live())
    print(
        json.dumps(
            {
                "status": result["status"],
                "replay_sample_count": result["replay_sample_count"],
                "eligible_request_count": result["eligible_request_count"],
                "budget_occupied_cny": result["budget_occupied_cny"],
                "budget_locked_cny": result["budget_locked_cny"],
                "summary_path": str(args.output_dir / SUMMARY_FILENAME),
                "p1meter_events_path": str(args.output_dir / P1METER_EVENTS_FILENAME),
            },
            ensure_ascii=False,
        )
    )


__all__ = [
    "RUN_OUTPUT_DIR",
    "SUMMARY_FILENAME",
    "P1METER_EVENTS_FILENAME",
    "FROZEN_SCOPE_FILENAME",
    "INTERACTIVE_V3_EVALUATOR_VERSION",
    "attach_judgment",
    "bailian_client",
    "build_candidate_requests",
    "canonical_sha256",
    "conservative_projection",
    "dispatch_frozen_scope",
    "evaluate_case",
    "freeze_request_scope",
    "new_durable_meter",
    "parse_slot_response",
    "pilot_summary",
    "meter_accounting",
    "persist_failed_pilot_summary",
    "score_content_free_predictions",
    "select_pilot",
    "slot_request",
    "verify_frozen_scope",
    "verify_request_scope",
]


if __name__ == "__main__":
    main()
