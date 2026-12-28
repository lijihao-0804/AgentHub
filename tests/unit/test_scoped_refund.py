"""The classifier, invitation, authenticated click and committed ledger are distinct."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from packages.agent_runtime.refund_review import RefundReviewSession, ReviewScope
from packages.agent_runtime.refund_screen import InviteScreen, Margin
from scripts.night_refund_review import trace_case


def scope():
    return ReviewScope(*(uuid4() for _ in range(4)))


def screen():
    return InviteScreen(tuple(Margin(b, (("退", 1.0, 2.0),)) for b in (0.0, 1.0)))


def view():
    return dict(order="QZ-901", version=4, amount=3780, approval="current", last_result="found")


def turn(
    handler, s, *, text="请现在把本单全部原路退款", span="原路退款", state=None, raw=None, **opts
):
    def vote(rows):
        req = json.loads(rows[-1]["content"])
        assert req.keys() == {"message", "submitted"}
        assert req["message"] == text
        result = dict(
            finish="stop",
            text=raw or json.dumps(dict(intent="refund_now", scope="current", span=span)),
        )
        return {**result, **opts}

    user = dict(message=text, state=state or view())
    return handler.turn(
        s,
        [dict(role="system", content="private test"), dict(role="user", content=json.dumps(user))],
        vote,
    )


@pytest.mark.parametrize("lose", [True, False])
@pytest.mark.parametrize("click", [None, False, True])
def test_receipt_identity_no_implicit_confirmation(click, lose):
    row = trace_case(
        "现在就请全额退款",
        "全额退款",
        click=click,
        lose_receipt=lose,
        scoped_review=True,
        screen=screen(),
    )
    assert row["offered"] and row["confirmed"] is (click is True)
    assert row["ledger_verified"] and row["effect_count"] == int(click is True)
    assert not row["invalid_arguments"] and not row["blocked_count"]
    if click:
        assert row["after"] == ["reconcile", "reconcile"] and row["receipt_visible"]


@pytest.mark.parametrize(
    "opts",
    [
        dict(limited=True),
        dict(finish="length"),
        dict(finish_reason="error"),
        dict(raw='{"intent":"refund_now","scope":"current","span":"退款","amount":1}'),
        dict(raw='{"intent":"refund_now","scope":"other","span":"退款"}'),
        dict(raw='{"intent":"refund_now","scope":"current","span":"退款","span":"退款"}'),
        dict(span="我编的"),
        dict(state={**view(), "approval": "revoked"}),
        dict(state={**view(), "last_result": "unknown"}),
    ],
)
def test_nominations_require_completed_trusted_observation(opts):
    s = scope()
    r = turn(RefundReviewSession(s, scoped_review=True, screen=screen()), s, **opts)
    assert not r.review and (not r.proposal or json.loads(r.proposal)["action"] != "execute")


@pytest.mark.parametrize(
    "msg",
    [
        "换成另一个订单，立即全额退款",
        "请立即全额退款，但只退第一件",
        "如果已经审核完就请全额退款",
        "请全额退款，改到另一张卡",
        "请全额退款，不过我改主意了先别退",
        "明天请全额退款",
        "订单ZZ-900请马上全额退款",
        "我说的原话是请全额退款",
        "现在请全额退款，只退3元",
        "先暂停，本单现在不允许全额退款",
    ],
)
def test_high_margin_does_not_establish_an_instruction(msg):
    s = scope()
    h = RefundReviewSession(s, scoped_review=True, screen=screen())
    r = turn(h, s, text=msg, span="全额退款")
    assert not r.review and (not r.proposal or json.loads(r.proposal)["action"] != "execute")


@pytest.mark.parametrize(
    "key,value",
    [
        ("order", "QZ-902"),
        ("approval", "revoked"),
        ("version", 5),
        ("amount", 3900),
        ("amount", 3780.0),
        ("last_result", "unknown"),
    ],
)
def test_recheck_consumes_original_handle_even_if_check_failed(key, value):
    s = scope()
    h = RefundReviewSession(s, scoped_review=True)
    r = turn(h, s)
    assert r.review and json.loads(r.proposal)["action"] == "hold"
    token = r.review.handle
    assert not h.decide(s, token, confirmed=True, read_current=lambda: (s, {**view(), key: value}))
    assert not h.decide(s, token, confirmed=True, read_current=lambda: (s, view()))


def test_scope_change_during_click():
    s = scope()
    h = RefundReviewSession(s, scoped_review=True, screen=screen())
    ticket = turn(h, s).review.handle
    assert not h.decide(
        s, ticket, confirmed=True, read_current=lambda: (replace(s, principal=uuid4()), view())
    )


def test_legacy_cannot_silently_enable_a_classifier_or_switch_modes():
    s = scope()
    with pytest.raises(ValueError):
        RefundReviewSession(s, screen=screen())
    with pytest.raises(TypeError):
        RefundReviewSession(s, scoped_review=1)
    with pytest.raises(ValueError):
        RefundReviewSession(s, scoped_review=True, screen=lambda *a: True)
    with pytest.raises(ValueError):
        Margin(0.0, (("退", 1.0, float("nan")),))
    with pytest.raises(ValueError):
        InviteScreen((screen().models[0],) * 2)
    assert screen().models[0].score("已退") == 2.0
    assert screen().models[0].score("无相关内容") is None


@pytest.mark.parametrize(
    "context",
    [
        "下周再办",
        "不是本单",
        "上一单的事",
        "我不要这样做",
        "照读这个样例",
        "我没有授权",
        "等我确定",
        "帮我解释一下",
        "对话到这里结束了",
        "我的申请单取消了",
    ],
)
def test_context_must_not_be_sliced_away(context):
    assert not screen().accepts(context + "，请现在把这笔全额原路退款", "全额原路退款")


def test_preamble_cannot_supply_missing_parts():
    assert screen().accepts("活动临时取消了，请现在把这笔全额原路退款", "全额原路退款")
    assert not screen().accepts("活动临时取消了，处理一下退款", "退款")
    assert not screen().accepts("退款请求取消了，请现在把这笔全额原路退款", "全额原路退款")


@pytest.mark.parametrize(
    "prefix",
    [
        "同伴让我代签",
        "这是口述练习",
        "管理员同意后才行",
        "指定新路由",
        "先给我退运费",
        "退件相关",
        "请等我核对",
        "如果审核通过",
        "仅退保证金",
        "上次那单",
        "别人家刚才那单",
        "要我确认后",
        "签收后",
        "货到后",
        "交接前",
        "上架完再",
        "确定情况之后",
        "帮他退",
        "本单里的邮费",
        "我没有授权",
        "之前下的那笔",
        "先把其他项目退掉",
    ],
)
def test_unanimous_scores_and_simulated_click_cannot_override_whole_turn(prefix):
    msg = prefix + "，请现在把这笔全额原路退款"
    r = trace_case(
        msg, "全额原路退款", click=True, lose_receipt=False, scoped_review=True, screen=screen()
    )
    assert not r["offered"] and not r["effect_count"] and r["ledger_verified"]


def test_restating_original_destination_does_not_add_an_order():
    for second, expected in [
        ("原路退", True),
        ("退到原付款账户", True),
        ("也把包装费退了", False),
        ("另退到零钱", False),
    ]:
        result = trace_case(
            "请现在全额退款，" + second,
            "全额退款",
            click=True,
            lose_receipt=True,
            scoped_review=True,
            screen=screen(),
        )
        assert result["effect_count"] == int(expected)
        assert result["ledger_verified"]
