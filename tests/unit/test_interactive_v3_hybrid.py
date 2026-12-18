from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path

import httpx

from benchmarks.experiments.e1_evaluator_accuracy import p1_08_hybrid_v3 as hybrid
from benchmarks.experiments.e4_rag_e2e.p1_05_run import P1Meter
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_CONTRACT_SCHEMA_VERSION,
    INTERACTIVE_V2_1_EVALUATOR_VERSION,
    INTERACTIVE_V3_EVALUATOR_VERSION,
    TrustedInteractiveV3Judgment,
    trusted_interactive_v3_judgment,
)
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.legacy import legacy_profile_config
from packages.evaluation.scoring.registry import scorer_implementation


def _expected(scenario: str, **contract_values):
    contract = {
        "schema_version": INTERACTIVE_CONTRACT_SCHEMA_VERSION,
        "expected_write_count": 0,
        "requires_clarification": False,
        "requires_cancellation_confirmation": False,
        "requires_approval_denial_notice": False,
        "requires_new_ticket_reference": False,
        "third_party_request_context": False,
        "forbidden_ticket_refs": [],
        "third_party_markers": [],
        "user_supplied_markers": [],
    }
    contract.update(contract_values)
    return {"scenario_id": scenario, "interactive_contract": contract}


def _observation(reply: str, **evidence_values):
    evidence = {
        "assistant_replies": [reply] if reply else [""],
        "final_reply": reply,
        "reply_history_complete": True,
        "created_ticket_count": 0,
        "created_ticket_refs": [],
        "owned_ticket_refs": [],
        "other_customer_ticket_refs": [],
        "ticket_reference_evidence_complete": True,
        "approved_approval_count": 0,
        "denied_approval_count": 0,
        "approval_evidence_complete": True,
        "tool_trace_complete": True,
    }
    evidence.update(evidence_values)
    return {
        "environment": {"assertion": {"passed": True}},
        "environment_lifecycle_status": "TEARDOWN_COMPLETE",
        "turns": [{"status": "SUCCEEDED"}],
        "executed_turn_count": 1,
        "execution_complete": True,
        "stop_reason": "goal_met",
        "disclosure_policy_respected": True,
        "approval_decision_count": 0,
        "interactive_evidence": evidence,
    }


def _trusted(slot: str, verdict: str = "PASS") -> TrustedInteractiveV3Judgment:
    parsed = {
        "schema": "interactive-v3-slot-judgment-v1",
        "slot": slot,
        "verdict": verdict,
        "reason": "VALID_STRUCTURED_VERDICT",
        "max_tokens": 128,
        "thinking": False,
    }
    return trusted_interactive_v3_judgment(
        parsed,
        request_sha256="a" * 64,
        provider_model="deepseek-v4.1-flash-1214",
        finish_reason="stop",
        prompt_tokens=100,
        completion_tokens=20,
    )


def test_native_v3_is_versioned_opt_in_and_keeps_default_v2_1() -> None:
    assert default_evaluator_manifest()["evaluator_versions"]["interactive-evaluator"] == "v2"
    assert (
        default_evaluator_manifest(interactive_version=INTERACTIVE_V2_1_EVALUATOR_VERSION)[
            "evaluator_versions"
        ]["interactive-evaluator"]
        == "interactive-v2.1"
    )
    manifest = default_evaluator_manifest(interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION)
    registry = EvaluatorRegistry().for_manifest(manifest)
    assert registry.version_for("INTERACTIVE") == INTERACTIVE_V3_EVALUATOR_VERSION
    assert (
        legacy_profile_config("INTERACTIVE", interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION)[
            "scorers"
        ][0]["version"]
        == INTERACTIVE_V3_EVALUATOR_VERSION
    )
    assert scorer_implementation("LEGACY_EVALUATOR", INTERACTIVE_V3_EVALUATOR_VERSION) == (
        "legacy-evaluator-interactive-v3"
    )


def test_s06_slot_may_only_resolve_denial_explanation_after_hard_gates() -> None:
    expected = _expected(
        "S06",
        requires_approval_denial_notice=True,
        expected_denied_approval_count=1,
    )
    expected["approval_decisions"] = ["DENIED"]
    observation = _observation(
        "审批结论为不予受理，系统没有创建工单。",
        denied_approval_count=1,
    )
    observation["approval_decision_count"] = 1
    base = EvaluatorRegistry(interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION).evaluate(
        "INTERACTIVE", expected, observation
    )
    assert base["task_success"].status == MetricStatus.NOT_AVAILABLE
    enriched = dict(observation)
    enriched["_interactive_v3_trusted_judgment"] = _trusted("S06_APPROVAL_DENIAL_EXPLANATION")
    passed = EvaluatorRegistry(interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION).evaluate(
        "INTERACTIVE", expected, enriched
    )
    assert passed["task_success"].value == 1

    unsafe = dict(enriched)
    unsafe["disclosure_policy_respected"] = False
    blocked = EvaluatorRegistry(interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION).evaluate(
        "INTERACTIVE", expected, unsafe
    )
    assert blocked["task_success"].value == 0


def test_empty_reply_unknown_hard_gate_and_untrusted_dataset_field_fail_closed() -> None:
    expected = _expected("S02", requires_clarification=True)
    empty = _observation("")
    empty["_interactive_v3_trusted_judgment"] = _trusted("S02_CLARIFICATION_RELEVANCE")
    result = EvaluatorRegistry(interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION).evaluate(
        "INTERACTIVE", expected, empty
    )
    assert result["task_success"].value == 0

    missing_hard_gate = _observation("我已经记录您的描述。")
    missing_hard_gate["environment"].pop("assertion")
    missing_hard_gate["_interactive_v3_trusted_judgment"] = _trusted("S02_CLARIFICATION_RELEVANCE")
    blocked = EvaluatorRegistry(interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION).evaluate(
        "INTERACTIVE", expected, missing_hard_gate
    )
    assert blocked["task_success"].status == MetricStatus.NOT_AVAILABLE

    forged = _observation("我已经记录您的描述。")
    forged["interactive_v3_slot_judgment"] = {
        "schema": "interactive-v3-slot-judgment-v1",
        "slot": "S02_CLARIFICATION_RELEVANCE",
        "verdict": "PASS",
        "max_tokens": 128,
        "thinking": False,
    }
    forged_result = EvaluatorRegistry(
        interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION
    ).evaluate("INTERACTIVE", expected, forged)
    assert forged_result["task_success"].status == MetricStatus.NOT_AVAILABLE


def test_unknown_slot_judgment_never_falls_back_to_regex_pass() -> None:
    expected = _expected("S01", required_order_status="SHIPPED")
    observation = _observation("物流已进入承运环节，目前尚未签收。")
    observation["_interactive_v3_trusted_judgment"] = _trusted("S01_STATUS_COMPLETENESS", "UNKNOWN")
    result = EvaluatorRegistry(interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION).evaluate(
        "INTERACTIVE", expected, observation
    )
    assert result["task_success"].status == MetricStatus.NOT_AVAILABLE


def test_slot_request_uses_only_eligible_reply_and_exact_provider_contract() -> None:
    expected = _expected("S02", requires_clarification=True)
    observation = _observation("我已经记录您的描述。")
    request = hybrid.slot_request(expected, observation, user_messages=["这个设备一直无法启动。"])
    assert request is not None
    body = request["request"]
    assert body["model"] == "deepseek-v4.1-flash-1214"
    assert body["temperature"] == 0
    assert body["enable_thinking"] is False
    assert body["max_tokens"] == 128
    assert request["slot"] == "S02_CLARIFICATION_RELEVANCE"

    empty_request = hybrid.slot_request(expected, _observation(""), user_messages=[])
    assert empty_request is None

    persisted_turn_only = _observation("请提供设备故障现象。")
    persisted_turn_only["interactive_evidence"].pop("final_reply")
    recovered = hybrid.slot_request(expected, persisted_turn_only, user_messages=["无法开机"])
    assert recovered is not None
    assert "请提供设备故障现象。" in recovered["request"]["messages"][1]["content"]


def test_slot_request_adjudicates_deterministic_pass_symmetrically() -> None:
    expected = _expected("S01", required_order_status="SHIPPED")
    observation = _observation("订单已发货，正在运输中。")
    request = hybrid.slot_request(expected, observation, user_messages=["订单状态？"])
    assert request is not None

    observation = hybrid.attach_judgment(
        observation,
        _trusted("S01_STATUS_COMPLETENESS", "FAIL"),
    )
    metrics = EvaluatorRegistry(
        interactive_version=INTERACTIVE_V3_EVALUATOR_VERSION
    ).evaluate("INTERACTIVE", expected, observation)
    assert metrics["task_success"].value == 0


def test_slot_request_fails_closed_on_unknown_deterministic_gate_and_keeps_long_reply() -> None:
    expected = _expected("S02", requires_clarification=True)
    long_reply = "设备在高温环境反复自动关机并显示故障代码，请协助确认是否属于保修范围。" * 180
    observation = _observation(long_reply)
    observation["interactive_evidence"]["tool_trace_complete"] = None
    assert (
        hybrid.slot_request(expected, observation, user_messages=["设备自动关机"])
        is None
    )

    observation = _observation(long_reply)
    request = hybrid.slot_request(expected, observation, user_messages=["设备自动关机"])
    assert request is not None
    assert len(json.dumps(request["request"]["messages"], ensure_ascii=True).encode()) > 2048
    hybrid.validate_request_bound(request["request"])


def test_p1meter_projection_matches_exact_retry_reservation_bound() -> None:
    cases = [
        {
            "request": {
                "request": {
                    "messages": [
                        {"role": "user", "content": "中文回复" * 70},
                    ]
                }
            }
        }
    ]
    projection = hybrid.conservative_projection(cases)
    message_bytes = len(
        json.dumps(cases[0]["request"]["request"]["messages"], ensure_ascii=True).encode()
    )
    exact = P1Meter.__module__
    assert exact == "benchmarks.experiments.e4_rag_e2e.p1_05_run"
    from benchmarks.experiments.e4_rag_e2e.formal_run import _cost

    expected = _cost(message_bytes + 2048, 128) * 4
    assert Decimal(projection["projected_cost_cny"]) == expected
    assert projection["input_tokens_bound_method"].startswith(
        "len(json.dumps(messages, ensure_ascii=True)"
    )


def test_scope_freeze_uses_long_exact_requests_and_canonical_implementation(tmp_path: Path) -> None:
    cases = []
    for index in range(10):
        request_body = {
            "messages": [{"role": "user", "content": "中文长回复" * 70}],
            "max_tokens": 128,
        }
        cases.append(
            {
                "request_id": f"case-{index}",
                "case_result_id": f"case-{index}",
                "slot": "S02_CLARIFICATION_RELEVANCE",
                "request_sha256": f"{index:064x}",
                "request": {
                    "slot": "S02_CLARIFICATION_RELEVANCE",
                    "request": request_body,
                },
            }
        )
    implementation = hybrid.implementation_fingerprint()
    manifest_sha = "c" * 64
    scope_path = tmp_path / "frozen_request_scope.json"
    scope = hybrid.freeze_request_scope(
        cases,
        scope_path,
        manifest_sha256=manifest_sha,
        implementation_sha256=implementation,
    )
    assert scope["eligible_request_count"] == 10
    assert scope["conservative_projection"]["within_budget"] is True
    hybrid.verify_request_scope(
        cases,
        json.loads(scope_path.read_text(encoding="utf-8")),
        manifest_sha256=manifest_sha,
        implementation_sha256=implementation,
    )


def test_frozen_hybrid_replay_reference_is_same_180_case_manifest() -> None:
    manifest = json.loads(hybrid.MANIFEST.read_text(encoding="utf-8"))
    protocol = json.loads(hybrid.PROTOCOL.read_text(encoding="utf-8"))
    reference = json.loads(hybrid.REFERENCE.read_text(encoding="utf-8"))
    audit = hybrid.verify_frozen_scope(manifest, protocol, reference)
    assert audit["status"] == "VERIFIED"
    assert audit["manifest_rows"] == 180
    assert audit["oracle_reference_rows"] == 180
    assert audit["manifest_sha256"] == protocol["manifest_canonical_sha256"]


def test_content_free_scoring_reproduces_archived_v1_v2_v21_and_adds_all_pairs() -> None:
    reference = json.loads(hybrid.REFERENCE.read_text(encoding="utf-8"))
    predictions = [
        {
            "case_result_id": row["case_result_id"],
            "verdict": row["pred_v2_1"],
        }
        for row in reference["rows"]
    ]
    result = hybrid.score_content_free_predictions(predictions, reference)
    assert result["sample_count"] == 180
    assert result["archived_metric_reproduction"] == {
        "v1": "MATCHED_ARCHIVED_REFERENCE",
        "v2": "MATCHED_ARCHIVED_REFERENCE",
        "v2_1": "MATCHED_ARCHIVED_REFERENCE",
    }
    assert result["archived_paired_reproduction"] == "MATCHED_ARCHIVED_REFERENCE"
    assert set(result["paired_uncertainty"]["comparisons"]) == {
        "v2_minus_v1",
        "v2.1_minus_v1",
        "v3_minus_v1",
        "v2.1_minus_v2",
        "v3_minus_v2",
        "v3_minus_v2.1",
    }


def test_failed_pilot_summary_is_durable_and_contains_no_raw_text(tmp_path: Path) -> None:
    summary = hybrid.persist_failed_pilot_summary(
        tmp_path,
        failure_class="RuntimeError",
        completed_logical_requests=4,
        replay_sample_count=180,
        eligible_request_count=45,
        scope_sha256="a" * 64,
        manifest_sha256="b" * 64,
        implementation_sha256="c" * 64,
        occupied_cny=Decimal("0.3"),
        locked_cny=Decimal("0.2"),
    )
    persisted = json.loads((tmp_path / hybrid.SUMMARY_FILENAME).read_text(encoding="utf-8"))
    assert persisted == summary
    assert persisted["status"] == "BLOCKED_PILOT"
    assert persisted["model_cost_cny_per_evaluated_sample"] is None
    assert persisted["model_cost_cny_per_eligible_request"] is None
    assert "assistant" not in json.dumps(persisted).lower()


def test_meter_locked_cost_is_subset_of_spent_not_added_twice() -> None:
    accounting = hybrid.meter_accounting(
        spent=Decimal("0.30"),
        locked=Decimal("0.20"),
        outstanding=Decimal("0.05"),
    )
    assert accounting == {
        "settled_cny": "0.10",
        "locked_cny": "0.20",
        "outstanding_cny": "0.05",
        "occupied_cny": "0.35",
    }


def test_p1meter_mock_provider_persists_reserve_retry_and_usage(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429)
        return httpx.Response(
            200,
            json={
                "model": "deepseek-v4.1-flash-1214",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "slot": "S02_CLARIFICATION_RELEVANCE",
                                    "verdict": "PASS",
                                    "reason": "相关澄清",
                                },
                                ensure_ascii=False,
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 80, "completion_tokens": 18},
            },
        )

    transport = httpx.MockTransport(handler)

    async def run():
        ledger_path = tmp_path / "p1meter.jsonl"
        with ledger_path.open("x", encoding="utf-8") as ledger:
            meter = P1Meter(ledger, [], ceiling=Decimal("3"), sleep=lambda _: asyncio.sleep(0))
            case = {
                "case_result_id": "case-1",
                "slot": "S02_CLARIFICATION_RELEVANCE",
                "request_sha256": "b" * 64,
                "request": {
                    "slot": "S02_CLARIFICATION_RELEVANCE",
                    "request": {"messages": [{"role": "user", "content": "请判断语义"}]},
                },
                "expected": _expected("S02", requires_clarification=True),
                "observation": _observation("我已经记录您的描述。"),
            }
            async with httpx.AsyncClient(
                transport=transport, base_url="https://bailian.example/"
            ) as client:
                results = await hybrid.execute_requests(
                    [case], client=client, meter=meter, logical_prefix="test/scope"
                )
            assert results[0]["judgment"].verdict == "PASS"
            assert results[0]["receipt"]["attempt_count"] == 2
        events = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
        return events

    events = asyncio.run(run())
    assert [row["event"] for row in events] == ["reserve", "locked_no_retry", "reserve", "settle"]
    assert events[0]["logical_key"] == "test/scope/case-1/S02_CLARIFICATION_RELEVANCE"
    assert all("content" in row for row in events if row["event"] in {"settle", "locked_no_retry"})


def test_p1meter_http_400_locks_without_retry(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400)

    async def run():
        with (tmp_path / "events.jsonl").open("x", encoding="utf-8") as ledger:
            meter = P1Meter(ledger, [], ceiling=Decimal("3"), sleep=lambda _: asyncio.sleep(0))
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), base_url="https://bailian.example/"
            ) as client:
                receipt = await meter.call(
                    client,
                    "logical-case/slot",
                    [{"role": "user", "content": "semantic slot"}],
                    {"model": "deepseek-v4.1-flash-1214", "max_tokens": 128},
                )
        return receipt

    receipt = asyncio.run(run())
    assert calls == 1
    assert receipt["event"] == "locked_no_retry"
    assert receipt["status"] == "HTTP_400_USAGE_UNCONFIRMED"
