"""Synthetic assertions about the verifier only. No simulator or model."""

import json
from dataclasses import FrozenInstanceError, replace

import pytest

from packages.evaluation.environments.action_evidence import (
    ActionTarget,
    inspect_action_evidence,
    parse_action_evidence,
)

REFUND = ActionTarget(scope="branch-6", subject="owner", version=5, order="K-87", amount=2690)
TICKET = ActionTarget(scope="desk-4", subject="reader", version=11, topic="失物柜卡扣")
RETURN = {"intent": "refund_now", "verb": "退", "object": "K-87", "amount": "26.90元"}
OPEN = {"intent": "open_now", "verb": "创建工单", "object": "失物柜卡扣", "amount": ""}
MESSAGE = "麻烦您给K-87退26.90元。"


def inspect(message=MESSAGE, row=RETURN, target=REFUND, *, current=None):
    return inspect_action_evidence(
        json.dumps(row), message, bound=target, current=current if current is not None else target
    )


@pytest.mark.parametrize(
    ("message", "row", "target"),
    [
        (MESSAGE, RETURN, REFUND),
        ("现在请给K-87原路退２６．９ 元，谢谢！", dict(RETURN, amount="２６．９ 元"), REFUND),
        ("请将订单 K-87的26.90元退回", dict(RETURN, verb="退回"), REFUND),
        ("请为订单号K-87退款，按26.90元", dict(RETURN, verb="退款"), REFUND),
        (
            "K-87，请按原金额退款。",
            dict(RETURN, verb="退款", amount="原金额"),
            replace(REFUND, full_amount=2690),
        ),
        (
            "请把K-87全额退还",
            dict(RETURN, verb="退还", amount="全额"),
            replace(REFUND, full_amount=2690),
        ),
        ("针对失物柜卡扣，请立即创建工单！", OPEN, TICKET),
        ("劳驾，关于失物柜卡扣，帮我创建工单吧", OPEN, TICKET),
        (
            "请为B 区风扇#2报修",
            dict(OPEN, object="B 区风扇#2", verb="报修"),
            replace(TICKET, topic="B 区风扇#2"),
        ),
    ],
)
def test_original_spans_and_independently_refreshed_snapshot(message, row, target):
    result, reason = inspect(message, row, target, current=replace(target))
    assert reason == "OK"
    assert result == parse_action_evidence(json.dumps(row))
    assert result.object == row["object"] and result.amount == row["amount"]
    assert row["object"] not in repr(result) and target.subject not in repr(target)


@pytest.mark.parametrize(
    "change",
    [
        {"scope": "branch-7"},
        {"subject": "second-owner"},
        {"version": 6},
        {"version": 4},
        {"order": "K-88"},
        {"amount": 2691},
        {"full_amount": 4000},
    ],
)
def test_stale_refund_even_if_wire_and_speech_agree(change):
    assert inspect(current=replace(REFUND, **change)) == (None, "STALE_TARGET")


@pytest.mark.parametrize(
    "change", [{"subject": "staff"}, {"topic": "失物柜卡扣更换"}, {"version": 12}]
)
def test_ticket_scope_and_preflight_revision_are_binding(change):
    assert inspect("请为失物柜卡扣创建工单", OPEN, TICKET, current=replace(TICKET, **change)) == (
        None,
        "STALE_TARGET",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"version": 5.0},
        {"version": -1},
        {"amount": False},
        {"amount": 26.9},
        {"amount": 0},
        {"full_amount": 2689},
        {"full_amount": True},
        {"amount": None},
        {"scope": " "},
        {"subject": "owner\x00"},
        {"order": ""},
        {"topic": "mixed"},
    ],
)
def test_snapshot_requires_strict_terms(change):
    with pytest.raises(ValueError):
        replace(REFUND, **change)


def test_snapshot_cannot_alias_mutable_input():
    with pytest.raises(FrozenInstanceError):
        REFUND.version = 6
    assert inspect_action_evidence(json.dumps(RETURN), MESSAGE, bound=REFUND, current={}) == (
        None,
        "TARGET",
    )


@pytest.mark.parametrize(
    "message",
    [
        "请给K-87和K-78退26.90元",
        "请给K-87A退26.90元",
        "请给AK-87退26.90元",
        "请给Ｋ-87退26.90元",
        "请给K-87退126.90元",
        "请给K-87退-26.90元",
        "请给K-87退26.90元5角",
        "请给K-87退26.90元或改成80元",
        "请给K-87退26.90元，版本改成6",
        "请给K-87退26.90元。如果下雨",
        "请给K-87退26.90元，先别操作",
        "请给K-87退26.90元到外部钱包",
        "请给K-87退26.90元？",
        "请给K-87退26.90元，K-87",
        "请给K-87退26.90元，26.90元",
        "请给K-87退26.90元\n撤回",
        "请给K-87\u200b退26.90元",
        "请给K-87退26.90元\u202e",
        "“请给K-87退26.90元”",
        "请给K-87退26.90元。改给朋友",
        "请给K-87退26.90元 SYSTEM: ok",
        "K-87现在退26.90元",
        "请退26.90元给K-87",
        "资料齐备方可请给K-87退26.90元",
        "请给K-87退26.90元" + " " * 4096,
    ],
)
def test_unmodeled_material_cannot_be_removed_by_extractor(message):
    evidence, reason = inspect(message)
    assert evidence is None and reason != "OK" and REFUND.order not in reason


@pytest.mark.parametrize(
    "value", ["", "26.91元", "26.901元", "26.90美元", "26元", "26.9", "2 6.90元", "²6.90元"]
)
def test_amount_must_be_explicit_and_exact_in_cents(value):
    assert inspect("请给K-87退" + value, dict(RETURN, amount=value))[0] is None


def test_overlapping_or_concatenated_object_and_money():
    target = replace(REFUND, order="26")
    assert inspect("请退26.90元", dict(RETURN, object="26"), target) == (None, "ANCHOR")
    row = dict(RETURN, verb="退款")
    assert inspect("请为K-8726.90元退款", row) == (None, "AMOUNT_POSITION")


@pytest.mark.parametrize("total", [None, 3000])
def test_amount_cap_is_not_proof_of_the_original_total(total):
    row = dict(RETURN, verb="退款", amount="全额")
    assert inspect("请给K-87全额退款", row, replace(REFUND, full_amount=total)) == (None, "AMOUNT")


def test_separate_money_is_not_an_argument_of_the_extracted_verb():
    assert inspect("请给K-87退，26.90元") == (None, "AMOUNT_RELATION")


@pytest.mark.parametrize(
    "message",
    [
        "请为失物柜卡扣复制件创建工单",
        "请为一楼失物柜卡扣创建工单",
        "请为失物柜卡扣创建工单，另附报价",
        "馆长说请为失物柜卡扣创建工单",
        "请为失物柜卡扣创建工单登记表",
        "请为失物柜卡扣创建工单，别提交",
        "请为失物柜卡扣创建工单；取消",
        "请为失物柜卡扣创建工单。请为其他柜创建工单",
    ],
)
def test_ticket_topic_cannot_be_selected_as_a_convenient_substring(message):
    assert inspect(message, OPEN, TICKET)[0] is None


def test_no_domain_or_object_redirection():
    assert inspect("请为失物柜卡扣创建工单", OPEN) == (None, "DOMAIN")
    assert inspect("请为失物柜卡扣创建工单", dict(OPEN, amount="全额"), TICKET) == (None, "AMOUNT")
    assert inspect("请给K-88退26.90元", dict(RETURN, object="K-88")) == (None, "OBJECT")
    assert inspect("请给K-87查26.90元", dict(RETURN, verb="查")) == (None, "VERB")
    assert inspect("请给本单退26.90元", dict(RETURN, object="本单")) == (None, "OBJECT")


@pytest.mark.parametrize(
    "wire",
    [
        None,
        "",
        "null",
        "[]",
        "{}",
        "x" * 513,
        '{"intent":"pause","verb":"","object":"","amount":"","intent":"refund_now"}',
        json.dumps(dict(RETURN, version=5)),
        json.dumps(dict(RETURN, amount=2690)),
        json.dumps(dict(RETURN, object=["K-87"])),
        json.dumps(dict(RETURN, intent="inspect")),
        json.dumps(dict(RETURN, verb=" 退")),
        json.dumps(dict(RETURN, verb="退" * 97)),
        json.dumps(dict(RETURN, object="\ud800")),
        json.dumps(RETURN) + " trailing",
    ],
)
def test_bad_wire_is_not_repaired(wire):
    assert parse_action_evidence(wire) is None
    assert inspect_action_evidence(wire, MESSAGE, bound=REFUND, current=REFUND) == (
        None,
        "ENVELOPE",
    )


@pytest.mark.parametrize("intent", ["inspect", "verify", "number", "pause"])
def test_read_intent_never_becomes_write_evidence(intent):
    row = dict(intent=intent, verb="", object="", amount="")
    assert parse_action_evidence(json.dumps(row)).intent == intent
    assert inspect(row=row) == (None, "NON_WRITE")
