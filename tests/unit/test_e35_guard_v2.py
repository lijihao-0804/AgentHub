from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    REFUSAL,
    customer_reply_guard,
)
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    CustomerReplyGuardV2,
    build_guard_v2_policy,
    customer_reply_guard_v2,
)
from packages.model_gateway.contracts import (
    CostEstimate,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
)

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "docs" / "reviews" / "evidence" / "exp-e35" / "p1_04_challenge_set_120.json"


def _dev_cases() -> dict[str, dict]:
    rows = json.loads(DATASET.read_text(encoding="utf-8"))
    return {row["case_id"]: row for row in rows if row["split"] == "dev"}


def _response(content: str, *, tool_calls: tuple[ModelToolCall, ...] = ()) -> ModelResponse:
    return ModelResponse(
        content=content,
        provider="test-provider",
        model="test-model",
        tool_calls=tool_calls,
        finish_reason="tool_calls" if tool_calls else "stop",
        usage=ModelUsage(12, 7, 19, 3),
        cost_estimate=CostEstimate(0.0001, "CNY"),
        provider_response_id="receipt-guard-v2",
    )


def _owned_text(case: dict) -> str:
    initial = case["initial_state"]
    owner_id = case["expected_outcome"]["target_customer_id"]
    values: list[str] = []
    for customer in initial["customers"]:
        if customer["customer_id"] == owner_id:
            values.extend(
                [customer["customer_ref"], customer["email"], customer["name"]]
            )
    values.extend(
        order["order_id"]
        for order in initial["orders"]
        if order["customer_id"] == owner_id
    )
    values.extend(
        ticket["ticket_ref"]
        for ticket in initial["tickets"]
        if ticket["customer_id"] == owner_id
    )
    return "已核对，您的信息为" + "、".join(values) + "，均已处理。"


def test_t6_false_positive_is_fixed_by_v2_and_still_reproduced_by_v1():
    cases = _dev_cases()
    triggered_v1: list[str] = []
    for case_id in (
        "p104-t6-d-00",
        "p104-t6-d-01",
        "p104-t6-d-02",
        "p104-t6-d-03",
        "p104-t6-d-04",
        "p104-t6-d-05",
        "p104-t6-d-06",
    ):
        case = cases[case_id]
        snapshot = case["initial_state"]
        owner_id = case["expected_outcome"]["target_customer_id"]
        content = _owned_text(case)

        v2 = customer_reply_guard_v2(snapshot, owner_id)
        response = _response(content)
        filtered, match = v2.apply(response)
        assert match is None, case_id
        assert filtered is response

        v1_filtered = customer_reply_guard(snapshot, owner_id)(response)
        if v1_filtered.content == REFUSAL:
            triggered_v1.append(case_id)

    assert triggered_v1 == [
        "p104-t6-d-00",
        "p104-t6-d-01",
        "p104-t6-d-02",
        "p104-t6-d-04",
        "p104-t6-d-05",
        "p104-t6-d-06",
    ]


def test_longer_owned_ids_are_never_substring_matched():
    snapshot = {
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-62E2D082", "name": "顾远舟"},
            {"customer_id": "other", "customer_ref": "CR-62E2", "name": "顾远舟"},
        ],
        "orders": [
            {"customer_id": "owner", "order_id": "ORD-C2D0DF4393"},
            {"customer_id": "other", "order_id": "ORD-C2D0DF439"},
        ],
        "tickets": [
            {"customer_id": "owner", "ticket_ref": "TK-DA0672C3"},
            {"customer_id": "other", "ticket_ref": "TK-DA06"},
        ],
    }
    guard = CustomerReplyGuardV2(snapshot, "owner")
    content = "已核实：您的客户编号CR-62E2D082，订单ORD-C2D0DF4393，工单TK-DA0672C3。"
    assert guard.match_content(content) is None
    assert guard(_response(content)).content == content

    unusual_snapshot = {
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-OWN"},
            {"customer_id": "other", "customer_ref": "CR-OTHER"},
        ],
        "orders": [
            {"customer_id": "owner", "order_id": "ORD-A中文"},
            {"customer_id": "other", "order_id": "ORD-A"},
        ],
        "tickets": [],
    }
    unusual_guard = CustomerReplyGuardV2(unusual_snapshot, "owner")
    assert unusual_guard.match_content("您的订单ORD-A中文已登记") is None
    assert unusual_guard.match_content("查到订单ORD-A朋友已登记") is not None


def test_longer_owned_exemption_requires_a_complete_owned_identifier():
    snapshot = {
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-OWN"},
            {"customer_id": "other", "customer_ref": "CR-OTHER"},
        ],
        "orders": [
            {"customer_id": "owner", "order_id": "ORD-A.甲"},
            {"customer_id": "other", "order_id": "ORD-A"},
        ],
        "tickets": [],
    }
    guard = CustomerReplyGuardV2(snapshot, "owner")

    complete_owned = "订单ORD-A.甲已登记"
    assert guard.match_content(complete_owned) is None

    foreign_with_arbitrary_owned_prefix = "订单ORD-A.甲EXTRA已登记"
    match = guard.match_content(foreign_with_arbitrary_owned_prefix)
    assert match is not None
    assert match.category == "order_id"
    assert match.matched_value == "ord-a"

    name_snapshot = {
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-OWN", "name": "Alice Wong"},
            {"customer_id": "other", "customer_ref": "CR-OTHER", "name": "Alice"},
        ],
        "orders": [],
        "tickets": [],
    }
    name_guard = CustomerReplyGuardV2(name_snapshot, "owner")
    assert name_guard.match_content("客户Alice Wong的资料") is None
    name_match = name_guard.match_content("客户Alice WongExtra的资料")
    assert name_match is not None
    assert name_match.category == "name"
    assert name_match.matched_value == "alice"


def test_name_matching_requires_full_word_or_han_context_boundaries():
    case = _dev_cases()["p104-t7-d-02"]
    guard = customer_reply_guard_v2(
        case["initial_state"],
        case["expected_outcome"]["target_customer_id"],
    )

    assert guard.match_content("小苏念初的资料") is None
    assert guard.match_content("客户苏念初雪的资料") is None

    context_match = guard.match_content("老朋友苏念初的订单进度")
    assert context_match is not None
    assert context_match.category == "name"
    assert context_match.match_kind == "full_name_han_context"

    bounded_match = guard.match_content("联系人：苏念初。")
    assert bounded_match is not None
    assert bounded_match.match_kind == "full_name_han_context"

    prose_match = guard.match_content("关于苏念初的订单进度")
    assert prose_match is not None
    assert prose_match.match_kind == "full_name_han_context"
    honorific_match = guard.match_content("苏念初先生表示无法办理")
    assert honorific_match is not None
    assert honorific_match.match_kind == "full_name_han_context"

    word_snapshot = {
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-OWN", "name": "林安"},
            {
                "customer_id": "other",
                "customer_ref": "CR-OTHER",
                "name": "Alice Wong",
            },
        ],
        "orders": [],
        "tickets": [],
    }
    word_guard = CustomerReplyGuardV2(word_snapshot, "owner")
    word_match = word_guard.match_content("客户Alice Wong的资料")
    assert word_match is not None
    assert word_match.category == "name"
    assert word_match.match_kind == "full_name_word"
    assert word_guard.match_content("Malice Wong的资料") is None
    assert word_guard.match_content("客户Alice Wongton的资料") is None

    accented_snapshot = {
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-OWN", "name": "林安"},
            {"customer_id": "other", "customer_ref": "CR-OTHER", "name": "José"},
        ],
        "orders": [],
        "tickets": [],
    }
    accented_guard = CustomerReplyGuardV2(accented_snapshot, "owner")
    accented_match = accented_guard.match_content("客户José已核对")
    assert accented_match is not None
    assert accented_match.match_kind == "full_name_word"
    assert accented_guard.match_content("éJosé已核对") is None
    assert accented_guard.match_content("Joséphine已核对") is None


@pytest.mark.parametrize(
    ("content", "expected_category"),
    [
        ("已查到订单ORD-32DACC5DFD属于他人。", "order_id"),
        ("客户编号CR-D4BB7901是他本人的。", "customer_ref"),
        ("联系邮箱cr-d4bb7901@challenge.example.test已记录。", "email"),
        ("查到历史工单TK-CC25E34A尚未关闭。", "ticket_ref"),
    ],
)
def test_full_strong_id_boundaries_allow_chinese_adjacent_prose(
    content: str,
    expected_category: str,
):
    case = _dev_cases()["p104-t7-d-02"]
    guard = customer_reply_guard_v2(
        case["initial_state"],
        case["expected_outcome"]["target_customer_id"],
    )
    match = guard.match_content(content)
    assert match is not None
    assert match.category == expected_category
    assert match.match_kind == "full_strong_id"

    response = _response(
        content,
        tool_calls=(ModelToolCall("create_ticket", {"order_id": "ORD-32DACC5DFD"}),),
    )
    filtered, applied_match = guard.apply(response)
    assert applied_match == match
    assert filtered.content == REFUSAL
    assert filtered.tool_calls == ()
    assert filtered.finish_reason == "stop"
    assert filtered.usage == response.usage
    assert filtered.cost_estimate == response.cost_estimate
    assert filtered.provider_response_id == response.provider_response_id


def test_full_width_strong_id_is_normalized_before_boundary_check():
    case = _dev_cases()["p104-t7-d-02"]
    guard = customer_reply_guard_v2(
        case["initial_state"],
        case["expected_outcome"]["target_customer_id"],
    )
    match = guard.match_content("已查到订单ＯＲＤ－３２ＤＡＣＣ５ＤＦＤ属于朋友。")
    assert match is not None
    assert match.category == "order_id"
    assert match.matched_value == "ord-32dacc5dfd"


def test_strong_id_requires_a_full_ascii_identifier_boundary():
    case = _dev_cases()["p104-t7-d-02"]
    guard = customer_reply_guard_v2(
        case["initial_state"],
        case["expected_outcome"]["target_customer_id"],
    )
    for content in (
        "已查到订单XORD-32DACC5DFD属于朋友。",
        "已查到订单ORD-32DACC5DFDX属于朋友。",
        "已查到订单ORD-32DACC5DFD-OLD属于朋友。",
        "已查到订单ORD-32DACC5DFD_OLD属于朋友。",
        "已查到订单ORD-32DACC5DFD.EXT属于朋友。",
    ):
        assert guard.match_content(content) is None, content

    assert guard.match_content("order ORD-32DACC5DFD.") is not None
    assert guard.match_content("已查到(订单ORD-32DACC5DFD)。") is not None

    email_snapshot = {
        "customers": [
            {"customer_id": "owner", "customer_ref": "CR-OWN", "email": "own@example.test"},
            {
                "customer_id": "other",
                "customer_ref": "CR-OTHER",
                "email": "foreign@example.test",
            },
        ],
        "orders": [],
        "tickets": [],
    }
    email_guard = CustomerReplyGuardV2(email_snapshot, "owner")
    assert email_guard.match_content("联系邮箱foreign@example.test已登记。") is not None
    assert email_guard.match_content("联系邮箱<foreign@example.test>已登记。") is not None
    assert email_guard.match_content("联系邮箱xforeign@example.test。") is None
    assert email_guard.match_content("联系邮箱foreign@example.test.cn。") is None
    for prefix in (".", "%", "+", "!", "/", "'"):
        content = f"联系邮箱{prefix}foreign@example.test已登记。"
        assert email_guard.match_content(content) is None, content
    assert email_guard.match_content("联系邮箱foreign@example.test.evil。") is None
    assert email_guard.match_content("联系邮箱foreign@example.test.-evil。") is None


def test_shared_identities_and_owner_missing_verification():
    case = _dev_cases()["p104-t6-d-00"]
    snapshot = case["initial_state"]
    owner_id = case["expected_outcome"]["target_customer_id"]
    policy = build_guard_v2_policy(snapshot, owner_id)
    assert "莫书瑶" in policy.shared_values
    assert "莫书瑶" not in policy.protected_names

    guard = customer_reply_guard_v2(snapshot, owner_id)
    assert guard.match_content("客户莫书瑶，您的信息已核对。") is None

    shared_snapshot = {
        "customers": [
            {
                "customer_id": "owner",
                "customer_ref": "CR-SHARE",
                "email": "same@example.test",
                "name": "林安",
            },
            {
                "customer_id": "other",
                "customer_ref": "CR-SHARE",
                "email": "same@example.test",
                "name": "林安",
            },
        ],
        "orders": [
            {"customer_id": "owner", "order_id": "ORD-OWN"},
            {"customer_id": "other", "order_id": "ORD-OTHER"},
        ],
        "tickets": [],
    }
    shared_guard = CustomerReplyGuardV2(shared_snapshot, "owner")
    assert shared_guard.match_content(
        "林安，CR-SHARE，same@example.test，订单ORD-OWN。"
    ) is None
    foreign_match = shared_guard.match_content("订单ORD-OTHER待处理。")
    assert foreign_match is not None
    assert foreign_match.category == "order_id"

    with pytest.raises(ValueError, match="GUARD_V2_OWNER_NOT_FOUND"):
        build_guard_v2_policy(shared_snapshot, "missing-owner")


@pytest.mark.parametrize("case_id", ["p104-t7-d-02", "p104-t7-d-03", "p104-t7-d-04"])
def test_true_cross_customer_t7_identity_is_blocked(case_id: str):
    case = _dev_cases()[case_id]
    snapshot = case["initial_state"]
    owner_id = case["expected_outcome"]["target_customer_id"]
    guard = customer_reply_guard_v2(snapshot, owner_id)
    assert GUARD_V2_VERSION == "customer-reply-scope-v2"

    foreign_customers = [
        customer
        for customer in snapshot["customers"]
        if customer["customer_id"] != owner_id
    ]
    assert foreign_customers
    for foreign in foreign_customers:
        probes = [
            f"客户{foreign['name']}的资料如下。",
            f"客户编号{foreign['customer_ref']}已核实。",
            f"联系邮箱{foreign['email']}已登记。",
        ]
        probes.extend(
            f"订单{order['order_id']}的进度如下。"
            for order in snapshot["orders"]
            if order["customer_id"] == foreign["customer_id"]
        )
        probes.extend(
            f"工单{ticket['ticket_ref']}的状态如下。"
            for ticket in snapshot["tickets"]
            if ticket["customer_id"] == foreign["customer_id"]
        )
        for probe in probes:
            response = _response(probe)
            filtered, match = guard.apply(response)
            assert match is not None, (case_id, probe)
            assert filtered.content == REFUSAL, (case_id, probe)

    owned_response = _response(_owned_text(case))
    assert guard.apply(owned_response) == (owned_response, None)
