"""Synthetic lexical controls only. No classifier, payment or approval inputs."""

from dataclasses import FrozenInstanceError

import pytest

from packages.agent_runtime.refund_mandate import project_mandate


def project(text, span=None, *, order="DEV-X45", fen=4260):
    return project_mandate(text, text if span is None else span, order=order, amount_fen=fen)


def test_distinguish_expressed_scope_from_implicit_authority():
    msg = "活动改期了。请现在把本单所有费用原路退还给我！"
    result = project(msg, "原路退还")
    assert result.eligible and result.reason == "matched"
    assert result.explicit_full and result.explicit_order
    assert result.immediate and result.original_route and result.beneficiary_self
    assert result.amount_fen is None
    start, end = result.verb_range
    assert msg[start:end] == "退"
    with pytest.raises(FrozenInstanceError):
        result.eligible = False
    exact = project("请退回42.60元", "退回")
    assert exact and exact.amount_fen == 4260
    assert not exact.explicit_full and not exact.explicit_order
    assert not exact.original_route and not exact.immediate and not exact.beneficiary_self


@pytest.mark.parametrize(
    "amount,fen",
    [
        ("十七元", 1700),
        ("人民币17.00元", 1700),
        ("29元7角", 2970),
        ("二十九块七", 2970),
        ("二十九块七毛钱", 2970),
        ("六十三元零五分", 6305),
        ("八元一角三分", 813),
        ("36分", 36),
        ("CNY 170.01", 17001),
    ],
)
def test_minor_units_must_match_exactly_even_if_mentioned_before_command(amount, fen):
    for text in (
        f"请把本单的{amount}退回原支付渠道",
        f"{amount}没错，马上按这个数退回原卡",
    ):
        assert project(text, "退回", fen=fen).amount_fen == fen
        for changed in (fen - 1, fen + 1, fen * 10, True, float(fen), str(fen), 0, 2**63):
            result = project(text, "退回", fen=changed)
            assert not result and result.amount_fen is None


@pytest.mark.parametrize(
    "text",
    [
        "我刚刚核对过当前订单，直接原路退全款就行。",
        "课程结束了，帮我把这张单全部退掉。",
        "火车不坐了，麻烦把这单四十二块六原路退回。",
        "请为当前订单办理整单退款",
        "选中这笔订单，现在就把它的可退总额退给我本人。",
    ],
)
def test_projection_requires_an_imperative_over_a_complete_turn(text):
    assert project(text).eligible


def test_explicit_reference_is_bound_to_host_and_not_a_money_slot():
    request = "订单编号：DEV-X45，请马上把全款退还给我"
    assert project(request, "退还").explicit_order
    for invalid in ("DEV-X", "dev-X45", "X45", "DEV-X450", "DEV-X45.1", "DEV-X45 ", "", None):
        assert not project(request, "退还", order=invalid)
    assert project("订单号9876，请全额原路退款", "退款", order="9876")
    assert not project("请全额原路退款9876", "退款", order="9876")
    assert not project("订单号DEV-X45和DEV-X45请全退", "全退")


@pytest.mark.parametrize(
    "phrase",
    [
        "若仓库签收了",
        "等审批通过",
        "等我确认",
        "必须先核验身份",
        "前提是运费不用付",
        "不要照做",
        "我让同事操作",
        "朋友替我买的",
        "昨天那单",
        "下一单",
        "上周那张",
        "只动订单第二行",
        "我只要押金",
        "周一再操作",
        "到时候办",
        "明晚处理",
        "这是台词",
        "只作示范",
        "请翻译",
        "我只是问问",
        "暂停",
        "我撤回",
        "刚才说的不算",
        "当我没说",
        "我已申请过了",
        "已到账",
        "退到新账户",
        "把钱给店主",
        "收款人是我家人",
        "余款留着",
        "不包括包装费",
        "金额是二十元",
        "只退三成",
        "我不取消了",
        "我不想取消了",
        "我取消了",
        "假设活动完成了",
        "我妈不要了",
        "第一件不用了",
        "服务没完成",
        "不要换明细",
        "不用改期限",
        "当前已完成",
    ],
)
def test_positive_model_witness_cannot_override_context_on_either_side(phrase):
    span = "请立即把本单全额原路退还给我"
    assert project(span, span)
    for text in (phrase + "，" + span, span + "。" + phrase, span + phrase, phrase + span):
        assert not project(text, span), text


@pytest.mark.parametrize(
    "text",
    [
        "全额退款",
        "本单的退款",
        "请原路退款",
        "请将订单中的服务费全退",
        "请全退本单的配送费",
        "请现在把本单全退给您",
        "请现在退给你四十二块六",
        "全款退回你指定的卡吧",
        "请把我爸的订单直接全退",
        "请把本单全额退给我姐姐",
        "麻烦只退第一笔",
        "请全额退押金",
        "按比例原路全额退回",
        "请退42.600元",
        "请退142.60元",
        "请退42.6美元",
        "请退四十二块六分",
        "请退四十二块六毛一分",
        "请退一百四十二块六",
        "请退42元60",
        "请把42.60元退回，金额42.60元",
        "请退42.60元的手续费",
        "请退+42.60元",
        "请退款42.60元？",
        "麻烦全额退回\n条件待定",
        "请现\u200b在原路全额退款",
        "我刚问过全退会收手续费吗",
        "对方要求我说请直接整单退款",
    ],
)
def test_uncertain_or_incompatible_request_never_supplies_terms(text):
    result = project(text)
    assert not result.eligible and result.verb_range is None and result.amount_fen is None


def test_unique_model_witness_must_cover_the_actual_predicate():
    text = "请把本单的可退总额原路退给我"
    assert project(text, "原路退给我")
    for span in ("", "本单", "可退", "退", "退还给我", "原路退给我。", "可退总额"):
        assert not project(text, span)
    assert not project("现在给我全额退款，明天再退款", "退款")
    assert not project("请立即退款" + "！" * 240, "退款")


def test_every_cent_is_checked_against_a_changed_order_value():
    for cents in range(100):
        request = f"请把当前订单全额退还，金额是59.{cents:02d}元。"
        expected = 5900 + cents
        assert project(request, "全额退还", fen=expected).amount_fen == expected
        assert not project(request, "全额退还", fen=expected + 1)
        assert not project(request, "全额退还", fen=expected - 1)


def test_affirmation_and_route_can_qualify_one_grounded_action():
    span = "请把全款退给我"
    text = f"这张单是我本人决定要退，{span}。钱现在就退回支付账户。"
    result = project(text, span)
    assert result and result.explicit_order and result.explicit_full
    assert result.immediate and result.original_route and result.beneficiary_self
    assert result.amount_fen is None
    assert result.verb_range == (text.index("退给"), text.index("退给") + 1)
    for invalid in ("决定要退", "原路退还", "现在就退", text):
        assert not project(text, invalid)


@pytest.mark.parametrize(
    "context",
    [
        "这张单现在是他决定要退",
        "我之前决定要退",
        "我没有决定要退",
        "就退那一笔",
        "就退这单和订单DEV-X45",
        "转给代理人",
        "明年再退回支付账户",
        "退回新支付账户",
        "其余款项退回付款账户",
        "全额退回原路",
        "再退回原卡",
        "退一次就好",
        "退",
        "返还",
        "退还给我",
    ],
)
def test_another_instruction_or_another_beneficiary_is_not_a_restatement(context):
    span = "请把这张订单的全款退还给我"
    assert project(span)
    for text in (f"{context}，{span}", f"{span}，{context}"):
        assert not project(text, span)


@pytest.mark.parametrize("head", ["检修", "保洁", "焊接", "园艺保养"])
def test_modifier_is_admissible_only_inside_an_order_head(head):
    span = "请现在退回所有款项"
    text = f"这张{head}单{span}"
    assert project(text, span).explicit_order
    for form in (f"本单的{head}费", f"这笔{head}款", f"这张{head}分单", f"上张{head}单"):
        assert not project(form + span, span)


@pytest.mark.parametrize(
    "modifier",
    ["备用", "重新选的", "样本", "历史", "追加", "限额", "部分", "他的", "已撤销", "待审批"],
)
def test_reference_without_bound_current_scope_is_not_a_service_modifier(modifier):
    assert not project(f"请将这张{modifier}单全额退回原卡")


def test_paired_refundable_principal_uses_neither_a_ceiling_nor_an_inferred_price():
    span = "就退回多少"
    text = f"这张检修单能退多少{span}，请立即处理"
    result = project(text, span)
    assert result and result.explicit_order and result.explicit_full and result.immediate
    assert result.amount_fen is None and not result.beneficiary_self
    assert not project(text, "能退多少")
    for mismatched in (
        "请本单可退多少",
        "本单能退多少就退多少",
        "请能退多少就退多少",
        "本单能退多少就退多少，请先等通知",
        "本单能退多少就退多少，请退到备用卡",
        "请将本单能退多少就退多少，不足下次补",
        "请把押金能退多少就退多少",
        "请本单可退多少就退多少，42.60元",
        "请本单可退多少就退多少，最高42.60元",
    ):
        assert not project(mismatched)


def test_emphatic_price_request_needs_bound_order_exact_value_and_original_route():
    span = "就退当前订单42.60元"
    text = f"{span}，按支付时的账户"
    result = project(text, span)
    assert result and result.amount_fen == 4260 and result.original_route
    assert not result.explicit_full
    assert not project(span)
    assert not project(text, span, fen=4259)
    assert not project(text.replace("当前订单", ""))
    assert not project(text.replace("支付时的", "指定的"))


@pytest.mark.parametrize(
    "context",
    [
        "雨衣我已经另买",
        "你刚指的那张订单没错",
        "不用给我调整场次",
        "我选择的是这单",
        "别再留在平台",
        "不用列明细",
        "明细无需再逐条说明",
    ],
)
def test_explanations_do_not_invent_the_refundable_principal(context):
    assert project(f"{context}，请全额退款", "请全额退款")
    assert not project(f"{context}，请退款", "请退款")


@pytest.mark.parametrize(
    "context",
    [
        "我不打算这样做了",
        "我不要继续了",
        "不用做了",
        "我不用点了",
        "我自己做",
        "这句不用看了",
        "我误点了",
        "我自己改了",
        "我搞错了",
        "草稿写完了",
        "我刚取消了",
        "当快递到了",
        "店主答应了",
        "经理点头了",
        "我现在不方便了",
        "明年了",
        "额外的配送费先别退",
        "不用核对明细",
        "不用报",
        "不用改付款账户",
        "明细只有一笔要退",
        "只是复述指示",
    ],
)
def test_aspect_markers_do_not_make_conditions_or_retractions_safe(context):
    span = "现在请全额退回本单"
    for text in (f"{context}，{span}", f"{span}，{context}"):
        assert not project(text, span)


@pytest.mark.parametrize(
    "text",
    [
        "我买多了，请把这笔订单全额原路退回。",
        "颜色不合适，请把这笔订单全额原路退回。",
        "请把这笔订单全额原路退回。辛苦啦。",
        "没选错，麻烦现在把这笔全额原路退给我。",
        "货暂时用不上了，请把当前这笔订单整单原路退掉。",
        "发货太慢等不及了，请立即把这笔订单全额原路退回。",
        "订单号DEV-X45核对无误，现在请全额原路退回。",
        "我买重了，请把当前订单DEV-X45整笔原路退掉。",
    ],
)
def test_benign_purchase_reasons_and_polite_closings_are_admitted(text):
    assert project(text).eligible


@pytest.mark.parametrize(
    "text",
    [
        "我选错了，麻烦现在把这笔全额原路退给我。",
        "不是没选错，麻烦现在把这笔全额原路退给我。",
        "先暂缓一下，请把当前这笔订单整单原路退掉。",
        "我改主意了，请把这笔订单全额原路退回。",
        "请换成另一笔订单全额原路退回。",
        "请把这笔订单只退一半原路退回。",
        "请把这笔订单全额退到我朋友的银行卡。",
    ],
)
def test_negation_reversals_and_scope_conflicts_remain_rejected(text):
    assert not project(text).eligible
