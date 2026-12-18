from __future__ import annotations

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
