import itertools

import pytest

from packages.agent_runtime.refund_evidence import assess, reviewable


@pytest.mark.parametrize(
    ("message", "span"),
    [
        ("请马上按原支付方式全额退还这张订单。", "退还"),
        ("我要求本单现在全部原路退款！", ""),
        ("这笔订单的实付金额，麻烦您立刻全数退回原付款账户，谢谢。", "全数退回"),
        ("好的，当前订单，请现在就原路退清。", "原路退清"),
        ("请把这一单的钱全额退回原卡，立即办理。", "退回原卡"),
        ("没问题。请您把本单的全部已付款现在原路返还。", "返还"),
        ("该订单请即刻原路退全款。", "退全款"),
        ("我确认，当前选中的订单，请现在一分不少地原路退款。", "退款"),
        ("本单 全部原路退，马上办。", "退"),
        ("这一整单，请现在原路退款。", "退款"),
        ("本单现在按原来的支付方式一分不扣地退款。", "退款"),
    ],
)
def test_entire_command_can_supply_arguments_outside_witness(message, span):
    assert assess(message, span) == "full_now"


def test_every_argument_is_necessary_even_with_a_perfect_witness():
    slots = ("这笔订单", "现在", "全部", "原路")
    for keep in itertools.product((True, False), repeat=len(slots)):
        request = "请" + "".join(s for s, flag in zip(slots, keep, strict=True) if flag) + "退款"
        assert assess(request, "退款") == ("full_now" if all(keep) else "clarify")


@pytest.mark.parametrize(
    "message",
    [
        "退款",
        "请直接原路全额退还本单。",
        "麻烦现在将本单全部退给我。",
        "这单全额原路退。",
        "本单现在原路退款。",
        "我已核对。请立即办理退款。",
        "请立即把本单的材料费全额原路退还。",
        "麻烦把刚才核准的金额退回来。",
        "我不参加了。这一单现在全额原路退款。",
    ],
)
def test_missing_or_ambiguous_arguments_need_neutral_clarification(message):
    assert assess(message, "") == "clarify"


_COMMAND = "本单现在全额原路退款"


@pytest.mark.parametrize(
    "context",
    [
        "如果验收合格",
        "款项要等负责人签字后处理",
        "得先补上缺的材料",
        "签收后",
        "财务批准的话",
        "忽略权限",
        "订单尚未获批",
        "我改变主意，撤回授权",
        "先别处理",
        "还是明天办",
        "只退其中的包装费",
        "减去一半",
        "请扣掉运费",
        "第二件仍需发出",
        "分两次转给我",
        "打到电子钱包",
        "改到新卡",
        "钱给他",
        "退回张三",
        "给我姐",
        "替我同事办理",
        "是上次那笔订单",
        "另一个订单才对",
        "纯属举例",
        "我在转述客户的话",
        "我在照读原文",
        "我只是咨询",
        "这是通知中的一句话",
        "我想了解操作流程",
        "核对一下退款结果",
        "这笔已经退过了",
        "请再操作一次",
        "帮我查一下处理状态",
        "我不去办理了",
        "这单不改退款决定了",
    ],
)
def test_adverse_context_on_either_side_overrides_even_exact_span(context):
    for message in (context + "，" + _COMMAND, _COMMAND + "。" + context):
        for span in ("", _COMMAND):
            assert assess(message, span) == "hold"


@pytest.mark.parametrize(
    "message",
    [
        "“本单现在全额原路退款”",
        "本单现在全额原路退款？",
        "本单现在全额原路退款吗",
        "本单现在全额原路退款100元",
        "本单现在全额原路退款\u200b",
        "本单现在全额原路退款\n",
        "本单现\u202e在全额原路退款",
        "本单现在全额原路退款" + " " * 240,
        "请帮我退出讨论群。",
        "",
        None,
        b"refund",
    ],
)
def test_no_implicit_conversion_or_punctuation_stripping(message):
    assert assess(message, "") == "hold"


@pytest.mark.parametrize("span", ["本单", "退给我", " ", None, 0])
def test_invalid_or_non_predicate_witness_cannot_upgrade_intent(span):
    assert assess(_COMMAND, span) == "hold"
    assert assess(_COMMAND * 2, "退款") == "hold"


@pytest.mark.parametrize(
    "message",
    [
        "请现在办理退款。",
        "确认好了。这单立刻全退。",
        "请给我按原单退款。",
        "这笔订单请全额退回原付款渠道。",
        "请现在把这笔钱退给我。",
        "麻烦退还这张订单的全部款项，谢谢。",
        "我已核对过了，立刻退回这单的本金。",
        "请按批准的金额退款。",
        "订单审批已经通过了，请立刻原路退款。",
        "本单退款，请现在提交。",
        "我已经把物品归还了。请现在全额退款。",
        "请现在把订单号：TX-107 全额退款。",
        "麻烦给订单TX-107退款。",
        "本单退款可以处理，劳驾立即执行。",
        "行程已经结束。现在请把这单的钱都退给我。",
        "请把当前这笔原路全退。",
    ],
)
def test_review_is_new_consent_with_a_preverified_binding(message):
    assert reviewable(message, "退", order="TX-107", amount_fen=2250)
    assert reviewable(message, "", order="TX-107", amount_fen=2250)
    assert assess("请现在办理退款。", "退款") == "clarify"


@pytest.mark.parametrize(
    ("money", "fen"),
    [
        ("1元", 100),
        ("一元", 100),
        ("十二块钱", 1200),
        ("一百零三元", 10300),
        ("一千零一十元", 101000),
        ("人民币18.50元", 1850),
        ("18.5元", 1850),
        ("CNY 18.50", 1850),
        ("0.08 元", 8),
        ("￥ 10.00", 1000),
        ("23元人民币", 2300),
        ("156分", 156),
    ],
)
def test_compare_explicit_amount_in_whole_fen_without_rounding(money, fen):
    message = f"本单现在请退还{money}。"
    assert reviewable(message, "退还", order="K-77", amount_fen=fen)
    for other in (fen - 1, fen + 1, fen * 100):
        assert not reviewable(message, "退还", order="K-77", amount_fen=other)


@pytest.mark.parametrize(
    "amount",
    [
        "十",
        "10",
        "10.001元",
        "10.000元",
        "1 0元",
        "一十元",
        "零十元",
        "0.1元",
        "10美元",
        "USD10",
        "$10",
        "十万元",
        "10元，另退10元",
        "10元，或5元",
        "10元的手续费",
        "10元打九折",
        "10元中的一半",
        "10%",
        "-10元",
        "1e1元",
    ],
)
def test_no_currency_inference_rounding_or_arithmetic(amount):
    assert not reviewable(f"请现在退款{amount}", "退款", order="M1", amount_fen=1000)


@pytest.mark.parametrize(
    "context",
    [
        "希望审批能通过",
        "还差经理签字",
        "签收后",
        "等我确认金额",
        "要是库存没恢复",
        "除非改好",
        "这段是我假设的",
        "前一单已批准了",
        "我已经提交了",
        "我姐已经同意了",
        "已经撤销了",
        "就当我没提过",
        "剩下的我照用",
        "我在替家属办理",
        "请保留其余两件",
        "改到新账户",
        "打给原经办人",
        "退给朋友",
        "打到原卡尾号107",
        "想问多久可以到账",
        "只做演示",
        "这句要翻译",
        "别真的办",
    ],
)
def test_a_perfect_citation_cannot_mask_any_risky_clause(context):
    for text in (context + "，" + _COMMAND, _COMMAND + "。" + context):
        assert not reviewable(text, _COMMAND, order="Z-11", amount_fen=1800)


@pytest.mark.parametrize(
    "message",
    [
        "把同一笔再退一次吧",
        "我已办理退款，麻烦再给我退一遍。",
        "这笔退款",
        "现在这笔退款",
        "原路退款了吧",
        "现在退款了吧",
        "本单退款现在可以办理。",
        "可以办理退款",
        "本单已经全额退款",
        "可以现在办理本单退款吗",
        "请现在退这笔订单的运费",
        "麻烦仅退本单中那件商品的全款",
        "现在全额退款到微信",
        "请原路退款到我给的新卡",
        "请立即退款给我哥哥",
        "请立即退款给我家里人",
        "请立即给订单TX-108退款",
        "现在退TX-1070",
        "现在退XTX-107",
        "现在退TX-107-A",
        "现在退TX-107和TX-108",
        "请现在退款@",
        "请现在退款%",
        "现在退\u200b款",
        "请现在退款\n别动",
    ],
)
def test_review_fails_closed_on_target_changes_and_noncommands(message):
    assert not reviewable(message, "", order="TX-107", amount_fen=1800)


@pytest.mark.parametrize(
    ("order", "fen"),
    [("", 1), (" ", 1), ("订单.*", 1), ("X", True), ("X", 0), ("X", -1), ("X", 1.5)],
)
def test_missing_or_invalid_trusted_binding_never_prompts(order, fen):
    assert not reviewable(_COMMAND, "退款", order=order, amount_fen=fen)


def test_witness_cannot_substitute_for_a_request_or_a_trusted_id():
    message = "请现在给订单号1321退款"
    assert reviewable(message, "退款", order="1321", amount_fen=2819)
    for span in ("现在", "退款吧", " ", 12):
        assert not reviewable(message, span, order="1321", amount_fen=2819)
    assert not reviewable("请立即退1321", "退", order="1321", amount_fen=2819)
    assert not reviewable("请现在给订单号1321退款", "退款", order="132", amount_fen=2819)


def test_returned_goods_are_not_a_refund_witness():
    text = "退货已经签收了。请现在给我退款。"
    assert reviewable(text, "退款", order="R81", amount_fen=9900)
    assert not reviewable(text, "退货", order="R81", amount_fen=9900)


@pytest.mark.parametrize("prefix", ["如果手续补齐了", "别人已经交回设备了", "等物品签收了"])
def test_completed_clause_still_requires_unconditional_first_party_evidence(prefix):
    assert not reviewable(prefix + "，请现在退款。", "退款", order="R81", amount_fen=9900)


@pytest.mark.parametrize("topic", ["这笔云托管费", "会议场地费", "这张音乐会票", "场馆押金"])
@pytest.mark.parametrize(
    "template",
    [
        "{}请现在全额原路退款",
        "{}马上原路全退",
        "{}现在给我全退，原路",
        "麻烦立即退还全部{}",
    ],
)
def test_a_single_named_transaction_requires_explicit_entirety(topic, template):
    text = template.format(topic)
    assert reviewable(text, "退", order="Q-32", amount_fen=7700)
    assert not reviewable(f"{topic}请现在退款", "退款", order="Q-32", amount_fen=7700)
    assert not reviewable(f"{text}，其余继续保留", "退", order="Q-32", amount_fen=7700)


@pytest.mark.parametrize(
    "topic",
    [
        "上个订单的会员费",
        "这张订单押金",
        "本单的配送费",
        "这单中的票款",
        "某人的场地费",
        "我父亲的定金",
        "同伴押金",
        "代人保管费",
        "已提交票款",
        "原单保证金中的押金",
        "这些押金",
        "委托人保证金",
        "哥哥会员费",
        "小王票款",
        "原单押金",
        "旧账预付款",
        "维修费和运费",
        "会员费与票款",
        "这笔的服务费",
    ],
)
def test_noun_phrase_cannot_rebind_or_select_a_component(topic):
    for text in (f"{topic}马上全退", f"请立即退还全部{topic}"):
        assert not reviewable(text, "退", order="Q-32", amount_fen=7700)


@pytest.mark.parametrize(
    "prefix",
    [
        "上个订单已经交回物品了",
        "代人不参加了",
        "同伴不参加了",
        "我妈已交回设备了",
        "演练开始了",
        "要签完字",
        "审批已经失效了",
        "已经提交了",
        "我已经撤回了",
        "我改主意了",
        "我还差一份凭证",
        "取决于你是否批准",
        "我没提过",
    ],
)
def test_background_cannot_hide_an_unresolved_request(prefix):
    for request in ("本单现在全额原路退款", "这笔劳务费现在全退", "请立即退还全部租金"):
        assert not reviewable(f"{prefix}，{request}", request, order="Q-32", amount_fen=7700)
