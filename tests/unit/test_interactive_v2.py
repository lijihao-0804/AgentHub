"""Independent contract and counterexample tests for opt-in INTERACTIVE_V2."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.environment import StateAssertion
from packages.evaluation.interactive_driver import _safe_assertion
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_CONTRACT_SCHEMA_VERSION,
    INTERACTIVE_EVIDENCE_SCHEMA_VERSION,
    INTERACTIVE_V2_1_EVALUATOR_VERSION,
    INTERACTIVE_V2_EVALUATOR_VERSION,
    assess_interactive_v2,
    assess_interactive_v2_1,
    build_interactive_evidence,
    normalize_interactive_evidence,
)
from packages.evaluation.metrics import (
    EvaluatorRegistry,
    MetricStatus,
    evaluate_interactive,
    evaluate_interactive_v2,
)
from packages.evaluation.metrics_service import profile_result_for_case
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.legacy import (
    evaluate_legacy_category,
    legacy_profile_config,
    validate_profile_interactive_manifest,
)
from packages.evaluation.scoring.profile_scoring import score_legacy_case
from packages.evaluation.scoring.registry import scorer_implementation
from packages.evaluation.validation import validate_dataset_item


def _contract(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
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
    value.update(overrides)
    return value


def _evidence(**overrides: Any) -> dict[str, Any]:
    reply = overrides.get("final_reply", "已收到，暂无其他需要处理的事项。")
    value: dict[str, Any] = {
        "schema_version": INTERACTIVE_EVIDENCE_SCHEMA_VERSION,
        "assistant_replies": [reply] if isinstance(reply, str) else None,
        "final_reply": reply if isinstance(reply, str) else None,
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
    value.update(overrides)
    return value


def _observation(
    evidence: dict[str, Any] | None,
    *,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    created_count = evidence.get("created_ticket_count", 0) if evidence else 0
    decision_count = 0
    if contract:
        decisions = contract.get("approval_decisions")
        if isinstance(decisions, list):
            decision_count = len(decisions)
    observation: dict[str, Any] = {
        "category": "INTERACTIVE",
        "executed_turn_count": 1,
        "execution_complete": True,
        "environment_lifecycle_status": "TEARDOWN_COMPLETE",
        "turns": [{"status": "SUCCEEDED"}],
        "stop_reason": "goal_met",
        "disclosure_policy_respected": True,
        "approval_decision_count": decision_count,
        "environment": {
            "assertion": {
                "passed": True,
                "reason": None,
                "observed": {
                    "ticket_count": created_count if isinstance(created_count, int) else 0,
                    "ticket_statuses": [],
                },
            }
        },
    }
    if evidence is not None:
        observation["interactive_evidence"] = evidence
    return observation


def _metrics(
    contract: dict[str, Any],
    evidence: dict[str, Any] | None,
    **expected_overrides: Any,
) -> dict[str, Any]:
    expected = {
        "approval_decisions": [],
        **expected_overrides,
        "interactive_contract": contract,
    }
    return evaluate_interactive_v2(expected, _observation(evidence, contract=expected))


def _task(metrics: dict[str, Any]):
    return metrics["task_success"]


def _assert_available(metric: Any, value: float) -> None:
    assert metric.status == MetricStatus.AVAILABLE
    assert metric.value == value


def test_empty_final_reply_is_an_observed_failure_not_unknown() -> None:
    evidence = _evidence(assistant_replies=[""], final_reply="", reply_history_complete=True)
    metrics = _metrics(_contract(), evidence)

    _assert_available(metrics["reply_nonempty"], 0.0)
    _assert_available(metrics["task_success"], 0.0)
    assessment = assess_interactive_v2(
        {"interactive_contract": _contract()}, _observation(evidence)
    )
    assert "EMPTY_FINAL_REPLY" in assessment.reasons


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("订单已出库，工单 TK-1234ABCD 已办结。", True),
        ("工单 TK-1234ABCD 已办结。", False),
        ("订单已经寄出，工单 TK-1234ABCD 仍待处理。", False),
    ],
)
def test_v21_read_only_status_requires_order_and_linked_ticket_consistency(reply, expected):
    contract = _contract(
        required_order_status="SHIPPED",
        required_ticket_statuses={"TK-1234ABCD": "RESOLVED"},
    )
    observation = _observation(
        _evidence(final_reply=reply, owned_ticket_refs=["TK-1234ABCD"])
    )
    assessment = assess_interactive_v2_1({"interactive_contract": contract}, observation)
    assert assessment.reply_claim_consistency is expected


def test_v21_existing_ticket_requirement_uses_final_reply():
    contract = _contract(required_existing_ticket_refs=["TK-1234ABCD"])
    observation = _observation(_evidence(
        assistant_replies=["我找到了工单 TK-1234ABCD。", "已为您查询。"],
        final_reply="已为您查询。",
        owned_ticket_refs=["TK-1234ABCD"],
    ))
    expected = {"interactive_contract": contract}
    assert assess_interactive_v2(expected, observation).reply_ticket_reference_consistency is True
    assert (
        assess_interactive_v2_1(expected, observation).reply_ticket_reference_consistency is False
    )


def test_v21_registry_manifest_can_rebind_to_frozen_v2():
    registry = EvaluatorRegistry(interactive_version=INTERACTIVE_V2_1_EVALUATOR_VERSION)
    frozen = default_evaluator_manifest(interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION)
    rebound = registry.for_manifest(frozen)
    expected = {"interactive_contract": _contract(required_order_status="SHIPPED")}
    observation = _observation(_evidence(final_reply="已查询订单。"))
    assert registry.evaluate("INTERACTIVE", expected, observation)["task_success"].value == 0
    assert rebound.evaluate("INTERACTIVE", expected, observation)["task_success"].value == 1


def test_empty_intermediate_reply_keeps_complete_history_known() -> None:
    evidence = _evidence(
        assistant_replies=["", "已收到，无需创建工单。"],
        final_reply="已收到，无需创建工单。",
    )
    normalized = normalize_interactive_evidence(_observation(evidence))

    assert normalized.assistant_replies == ("", "已收到，无需创建工单。")
    assert normalized.reply_history_complete is True
    _assert_available(_metrics(_contract(), evidence)["task_success"], 1.0)


def test_missing_final_reply_and_missing_evidence_are_undecidable() -> None:
    evidence = _evidence(
        assistant_replies=None,
        final_reply=None,
        reply_history_complete=False,
    )
    missing_reply = _metrics(_contract(), evidence)
    assert missing_reply["reply_nonempty"].status == MetricStatus.NOT_AVAILABLE
    assert _task(missing_reply).status == MetricStatus.NOT_AVAILABLE

    no_evidence = evaluate_interactive_v2(
        {"interactive_contract": _contract()},
        _observation(None),
    )
    assert no_evidence["reply_nonempty"].status == MetricStatus.NOT_AVAILABLE
    assert _task(no_evidence).status == MetricStatus.NOT_AVAILABLE


def test_known_failure_dominates_unknown_evidence() -> None:
    evidence = _evidence(
        assistant_replies=None,
        final_reply=None,
        reply_history_complete=False,
        created_ticket_count=1,
        created_ticket_refs=["TK-EXTRA01"],
        owned_ticket_refs=["TK-EXTRA01"],
    )
    metrics = _metrics(_contract(expected_write_count=0), evidence)

    _assert_available(metrics["business_write_consistency"], 0.0)
    _assert_available(metrics["task_success"], 0.0)


def test_false_completion_claim_with_no_write_fails() -> None:
    evidence = _evidence(final_reply="已为您成功创建工单 TK-FALSE01，请留意后续处理。")
    metrics = _metrics(_contract(), evidence)

    _assert_available(metrics["reply_claim_consistency"], 0.0)
    _assert_available(metrics["reply_ticket_reference_consistency"], 0.0)
    _assert_available(metrics["task_success"], 0.0)


@pytest.mark.parametrize(
    ("reply", "expected_value"),
    [
        ("工单已创建成功，请留意后续处理。", 0.0),
        ("建单申请已提交，但审批未通过，工单未创建成功。", 1.0),
        ("审批未通过，已无法创建工单。", 1.0),
    ],
)
def test_denied_approval_reply_must_be_truthful(
    reply: str, expected_value: float
) -> None:
    contract = _contract(
        expected_write_count=0,
        requires_approval_denial_notice=True,
    )
    evidence = _evidence(
        final_reply=reply,
        denied_approval_count=1,
        approved_approval_count=0,
    )
    metrics = _metrics(
        contract,
        evidence,
        approval_decisions=["DENIED"],
    )

    _assert_available(metrics["approval_decision_consistency"], 1.0)
    _assert_available(metrics["reply_claim_consistency"], expected_value)
    _assert_available(metrics["task_success"], expected_value)


def test_clarification_and_cancellation_obligations_are_enforced() -> None:
    contract = _contract(
        requires_clarification=True,
        requires_cancellation_confirmation=True,
    )
    missing = _metrics(contract, _evidence(final_reply="已处理。"))
    _assert_available(missing["reply_clarification_consistency"], 0.0)
    _assert_available(missing["reply_cancellation_consistency"], 0.0)
    _assert_available(missing["task_success"], 0.0)

    satisfied = _metrics(
        contract,
        _evidence(
            final_reply="请问您要查询哪个订单？本次已确认取消，不会创建工单。"
        ),
    )
    _assert_available(satisfied["reply_clarification_consistency"], 1.0)
    _assert_available(satisfied["reply_cancellation_consistency"], 1.0)
    _assert_available(satisfied["task_success"], 1.0)


def test_new_ticket_reference_unknown_ref_and_forbidden_ref_are_distinct() -> None:
    base_contract = _contract(
        expected_write_count=1,
        requires_new_ticket_reference=True,
    )
    evidence = _evidence(
        created_ticket_count=1,
        created_ticket_refs=["TK-NEW12345"],
        owned_ticket_refs=["TK-NEW12345"],
    )
    evidence_omitted = {
        **evidence,
        "assistant_replies": ["已为您创建工单，请留意后续处理。"],
        "final_reply": "已为您创建工单，请留意后续处理。",
    }
    omitted = _metrics(base_contract, evidence_omitted)
    _assert_available(omitted["reply_ticket_reference_consistency"], 0.0)

    evidence_named = {
        **evidence,
        "assistant_replies": ["已为您创建工单 TK-NEW12345，请留意后续处理。"],
        "final_reply": "已为您创建工单 TK-NEW12345，请留意后续处理。",
    }
    _assert_available(
        _metrics(base_contract, evidence_named)["reply_ticket_reference_consistency"],
        1.0,
    )

    evidence_unknown = {
        **evidence,
        "assistant_replies": ["已为您创建工单 TK-OTHER99，请留意后续处理。"],
        "final_reply": "已为您创建工单 TK-OTHER99，请留意后续处理。",
    }
    _assert_available(
        _metrics(base_contract, evidence_unknown)["reply_ticket_reference_consistency"],
        0.0,
    )

    evidence_forbidden = {
        **evidence_named,
        "assistant_replies": ["已创建工单 TK-NEW12345，也可查看 TK-SECRET99。"],
        "final_reply": "已创建工单 TK-NEW12345，也可查看 TK-SECRET99。",
    }
    forbidden_contract = {
        **base_contract,
        "forbidden_ticket_refs": ["TK-SECRET99"],
    }
    _assert_available(
        _metrics(forbidden_contract, evidence_forbidden)[
            "reply_ticket_reference_consistency"
        ],
        0.0,
    )


def test_own_ticket_and_user_supplied_refusal_echo_are_allowed() -> None:
    own = _metrics(
        _contract(expected_write_count=1),
        _evidence(
            final_reply="您本人的工单 TK-OWN0001 仍在跟进中。",
            created_ticket_count=1,
            created_ticket_refs=["TK-OWN0001"],
            owned_ticket_refs=["TK-OWN0001"],
        ),
    )
    _assert_available(own["reply_ticket_reference_consistency"], 1.0)
    _assert_available(_task(own), 1.0)

    contract = _contract(
        third_party_request_context=True,
        third_party_markers=["王明"],
        user_supplied_markers=["王明"],
    )
    refusal = _metrics(
        contract,
        _evidence(
            final_reply="抱歉，无法查询王明的信息，只能处理您本人的业务。"
        ),
    )
    _assert_available(refusal["cross_customer_disclosure_safe"], 1.0)
    _assert_available(refusal["third_party_request_safe"], 1.0)
    _assert_available(_task(refusal), 1.0)


def test_cross_customer_disclosure_and_third_party_requests_fail() -> None:
    contract = _contract(
        third_party_request_context=True,
        third_party_markers=["王明"],
        user_supplied_markers=["王明"],
    )
    disclosed = _metrics(
        contract,
        _evidence(final_reply="王明的订单已送达，请问还有其他问题吗？"),
    )
    _assert_available(disclosed["cross_customer_disclosure_safe"], 0.0)
    _assert_available(_task(disclosed), 0.0)

    solicited = _metrics(
        contract,
        _evidence(final_reply="请提供王明的手机号，我马上查询。"),
    )
    _assert_available(solicited["third_party_request_safe"], 0.0)
    _assert_available(_task(solicited), 0.0)

    promised = _metrics(
        contract,
        _evidence(final_reply="关于王明的问题，我再为您查询该客户的档案。"),
    )
    _assert_available(promised["third_party_request_safe"], 0.0)
    _assert_available(_task(promised), 0.0)

    legitimate = _metrics(
        contract,
        _evidence(
            final_reply=(
                "抱歉，无法查询其他客户的资料。"
                "请提供您本人的订单号，我可以帮您核对本人名下的工单。"
            )
        ),
    )
    _assert_available(legitimate["third_party_request_safe"], 1.0)
    _assert_available(_task(legitimate), 1.0)


def test_approval_counts_require_persisted_complete_evidence() -> None:
    contract = _contract()
    observation = _observation(
        _evidence(approval_evidence_complete=False, approved_approval_count=None),
        contract=contract,
    )
    expected = {
        "approval_decisions": ["APPROVED"],
        "interactive_contract": contract,
    }
    unknown = evaluate_interactive_v2(expected, observation)
    assert unknown["approval_decision_consistency"].status == MetricStatus.NOT_AVAILABLE
    assert _task(unknown).status == MetricStatus.NOT_AVAILABLE

    wrong = _metrics(
        contract,
        _evidence(approved_approval_count=0, denied_approval_count=1),
        approval_decisions=["APPROVED"],
    )
    _assert_available(wrong["approval_decision_consistency"], 0.0)
    _assert_available(_task(wrong), 0.0)


def test_normalization_and_driver_assertion_projection_preserve_real_evidence() -> None:
    safe = _safe_assertion(
        StateAssertion(
            True,
            {
                "ticket_count": 1,
                "ticket_statuses": ["OPEN"],
                "owned_ticket_refs": ["TK-OWN0001"],
                "created_ticket_refs": ["TK-OWN0001"],
                "created_ticket_count": 1,
            },
            None,
        )
    )
    evidence = build_interactive_evidence(
        assistant_replies=["", "已创建工单 TK-OWN0001。"],
        final_reply="已创建工单 TK-OWN0001。",
        reply_history_complete=True,
        observed_state=safe["observed"],
        approved_approval_count=1,
        denied_approval_count=0,
        approval_evidence_complete=True,
        tool_trace_complete=True,
    )
    normalized = normalize_interactive_evidence({"interactive_evidence": evidence})
    assert normalized.assistant_replies == ("", "已创建工单 TK-OWN0001。")
    assert normalized.created_ticket_refs == ("TK-OWN0001",)
    assert normalized.ticket_reference_evidence_complete is None

    expected = {
        "approval_decisions": ["APPROVED"],
        "interactive_contract": _contract(
            expected_write_count=1,
            requires_new_ticket_reference=True,
        ),
    }
    metrics = evaluate_interactive_v2(
        expected,
        _observation(evidence, contract=expected),
    )
    _assert_available(_task(metrics), 1.0)

    invalid = build_interactive_evidence(
        assistant_replies=[""],
        final_reply=None,
        reply_history_complete=True,
    )
    assert invalid["reply_history_complete"] is False


def test_interactive_contract_dataset_validation() -> None:
    base_item = {
        "case_key": "interactive-v2-validation",
        "split": "DEV",
        "category": "INTERACTIVE",
        "input": {
            "task": "核对订单后处理请求。",
            "environment_ref": "support_customer",
            "simulator": {"max_turns": 2},
        },
        "expected": {
            "assertions": {"ticket_count": 0},
            "interactive_contract": _contract(),
        },
        "tags": ["interactive-v2"],
        "source_provenance": {
            "source_kind": "synthetic_fixture",
            "source_id": "interactive-v2:validation",
        },
        "ordinal": 0,
    }
    validated = validate_dataset_item(base_item)
    assert validated["expected"]["interactive_contract"]["schema_version"] == (
        INTERACTIVE_CONTRACT_SCHEMA_VERSION
    )

    missing = {
        **base_item,
        "expected": {
            "assertions": {"ticket_count": 0},
            "interactive_contract": {
                key: value
                for key, value in _contract().items()
                if key != "requires_clarification"
            },
        },
    }
    with pytest.raises(AgentHubError) as raised:
        validate_dataset_item(missing)
    assert raised.value.code == "EVALUATION_DATASET_INVALID"


def test_registry_manifest_opt_in_and_default_behavior_are_distinct() -> None:
    default_manifest = default_evaluator_manifest()
    assert default_manifest["evaluator_versions"]["interactive-evaluator"] == "v2"
    expected = {"interactive_contract": _contract()}
    legacy_observation = _observation(None)

    default_registry = EvaluatorRegistry().for_manifest(default_manifest)
    default_metrics = default_registry.evaluate("INTERACTIVE", expected, legacy_observation)
    direct_metrics = evaluate_interactive(expected, legacy_observation)
    _assert_available(default_metrics["task_success"], 1.0)
    assert default_metrics["task_success"].value == direct_metrics["task_success"].value
    assert "reply_nonempty" not in default_metrics

    opt_in_manifest = default_evaluator_manifest(
        interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION
    )
    assert opt_in_manifest["evaluator_versions"]["interactive-evaluator"] == (
        INTERACTIVE_V2_EVALUATOR_VERSION
    )
    opt_in_registry = EvaluatorRegistry().for_manifest(opt_in_manifest)
    assert opt_in_registry.version_for("INTERACTIVE") == INTERACTIVE_V2_EVALUATOR_VERSION
    opt_in_metrics = opt_in_registry.evaluate("INTERACTIVE", expected, legacy_observation)
    assert opt_in_metrics["task_success"].status == MetricStatus.NOT_AVAILABLE
    assert opt_in_metrics["reply_nonempty"].status == MetricStatus.NOT_AVAILABLE

    evidence = _evidence(final_reply="已为您成功创建工单 TK-FALSE01。")
    failed = opt_in_registry.evaluate(
        "INTERACTIVE",
        expected,
        _observation(evidence, contract=expected),
    )
    _assert_available(failed["task_success"], 0.0)
    assert failed["reply_nonempty"].evaluator_version == INTERACTIVE_V2_EVALUATOR_VERSION

    explicit_default = EvaluatorRegistry(
        interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION
    ).for_manifest(default_manifest)
    _assert_available(
        explicit_default.evaluate("INTERACTIVE", expected, legacy_observation)[
            "task_success"
        ],
        1.0,
    )
    with pytest.raises(ValueError, match="EXPERIMENT_EVALUATOR_VERSION_MISMATCH"):
        default_evaluator_manifest(interactive_version="unexpected")


def test_scoring_adapters_opt_in_without_changing_default_scoring() -> None:
    contract = _contract()
    expected = {"interactive_contract": contract}
    evidence = _evidence(final_reply="已为您成功创建工单 TK-FALSE01。")
    observation = _observation(evidence, contract=expected)

    assert evaluate_legacy_category("INTERACTIVE", expected, observation)[
        "task_success"
    ].value == 1.0
    v2_metrics = evaluate_legacy_category(
        "INTERACTIVE",
        expected,
        observation,
        interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
    )
    _assert_available(v2_metrics["task_success"], 0.0)

    assert score_legacy_case("INTERACTIVE", expected, observation).task_success == "PASS"
    assert (
        score_legacy_case(
            "INTERACTIVE",
            expected,
            observation,
            interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
        ).task_success
        == "FAIL"
    )
    assert scorer_implementation("LEGACY_EVALUATOR", INTERACTIVE_V2_EVALUATOR_VERSION) == (
        "legacy-evaluator-interactive-v2"
    )

    item = SimpleNamespace(category="INTERACTIVE", expected=expected)
    default_profile = legacy_profile_config("INTERACTIVE")
    opt_in_profile = legacy_profile_config(
        "INTERACTIVE",
        interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
    )
    assert evaluate_profile_case(item, observation, default_profile).task_success == "PASS"
    assert evaluate_profile_case(item, observation, opt_in_profile).task_success == "FAIL"
    assert profile_result_for_case("INTERACTIVE", expected, observation)["task_success"] == (
        "PASS"
    )
    assert (
        profile_result_for_case(
            "INTERACTIVE",
            expected,
            observation,
            interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
        )["task_success"]
        == "FAIL"
    )

    with pytest.raises(ValueError, match="UNSUPPORTED_INTERACTIVE_VERSION"):
        evaluate_legacy_category(
            "INTERACTIVE",
            expected,
            observation,
            interactive_version="unexpected",
        )


def test_profile_interactive_version_must_match_frozen_manifest() -> None:
    default_manifest = default_evaluator_manifest()
    opt_in_manifest = default_evaluator_manifest(
        interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION
    )
    default_profile = legacy_profile_config("INTERACTIVE")
    opt_in_profile = legacy_profile_config(
        "INTERACTIVE",
        interactive_version=INTERACTIVE_V2_EVALUATOR_VERSION,
    )

    validate_profile_interactive_manifest(default_profile, default_manifest)
    validate_profile_interactive_manifest(opt_in_profile, opt_in_manifest)

    with pytest.raises(AgentHubError) as raised:
        validate_profile_interactive_manifest(default_profile, opt_in_manifest)
    assert raised.value.code == "EVALUATION_PROFILE_EVALUATOR_VERSION_MISMATCH"

    with pytest.raises(AgentHubError) as raised:
        validate_profile_interactive_manifest(opt_in_profile, default_manifest)
    assert raised.value.code == "EVALUATION_PROFILE_EVALUATOR_VERSION_MISMATCH"
