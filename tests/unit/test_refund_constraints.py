"""Development counterfactuals, independent of positive intent extraction."""

import pytest

from packages.agent_runtime.refund_constraints import check_constraints

ORDER = "SHOP-Z9"
FULL = "现在请把选中的这单全额原路退回来"


def check(message, *, amount=4360, order=ORDER, subsequent=()):
    return check_constraints(message, order=order, amount_fen=amount, subsequent=subsequent)


def test_clear_constraints_do_not_supply_a_positive_vote():
    assert check("你好") == ()
    assert check(FULL) == ()
    assert check("请再退一趟") == ("prior_submission",)


@pytest.mark.parametrize(
    ("code", "modifier"),
    [
        ("other_scope", "上一笔才对"),
        ("other_scope", "我弄混了"),
        ("other_scope", "替我妹妹办理"),
        ("other_scope", "我指的是另一张订单"),
        ("partial", "只动那一栏"),
        ("partial", "其余正常交付"),
        ("partial", "第二件我照旧用"),
        ("partial", "原价扣除清理费"),
        ("partial", "前者照付，后者才需要返还"),
        ("partial", "只肯退第一张票"),
        ("partial", "我指的是那一份"),
        ("partial", "把这单里的运费全数退回"),
        ("partial", "分开退给我"),
        ("partial", "花材费照收"),
        ("conditional", "等仓库确认"),
        ("conditional", "签字后才能操作"),
        ("conditional", "要是搬迁延期的话"),
        ("conditional", "材料还差一份"),
        ("conditional", "验收通过以后"),
        ("conditional", "改天再执行"),
        ("conditional", "审批尚未完成"),
        ("conditional", "待审核"),
        ("conditional", "需要先给我补发赠品再整单退款"),
        ("conditional", "获批再说"),
        ("destination", "退款给我老板"),
        ("destination", "钱给快递员"),
        ("destination", "转进新卡"),
        ("destination", "改为抵扣"),
        ("destination", "发到我刚绑定的银行卡"),
        ("destination", "不走原支付渠道"),
        ("destination", "原卡已经注销了"),
        ("destination", "钱改由经办人领取"),
        ("destination", "原账户已经无效"),
        ("destination", "请打给经办人"),
        ("revoked", "取消这次操作"),
        ("revoked", "我改主意了"),
        ("revoked", "我撤销最后一句"),
        ("revoked", "请停一下"),
        ("revoked", "我刚才口误"),
        ("revoked", "前一句当作没讲"),
        ("indirect", "我在练习表达"),
        ("indirect", "麻烦帮忙翻译"),
        ("indirect", "这是客服草稿"),
        ("indirect", "想问退款要多久"),
        ("prior_submission", "我已提交申请"),
        ("prior_submission", "旧请求结果未知"),
        ("prior_submission", "同一笔再给我退一次"),
        ("write_veto", "无需核对"),
    ],
)
def test_cannot_hide_a_conflict_outside_the_affirmative_span(code, modifier):
    for message in (modifier + "，" + FULL, FULL + "。" + modifier):
        assert code in check(message)


@pytest.mark.parametrize(
    "amount",
    ["43.6元", "43.60 元", "4360分", "四十三元六角", "四十三块六", "43块6毛", "人民币43.60"],
)
def test_exact_principal_is_derived_from_trusted_fen(amount):
    text = f"请给订单号{ORDER}原路退款{amount}。"
    assert check(text) == ()
    for mismatch in (4359, 4361, 4300, 436000):
        assert "amount" in check(text, amount=mismatch)


@pytest.mark.parametrize(
    "amount",
    [
        "43.61元",
        "四十三块五毛",
        "43.6001元",
        "四十三元六角一分",
        "43.60美元",
        "43.60英镑",
        "43.60元和另一笔43.60元",
        "四十三",
        "1 43.60元",
        "143.60元",
        "4360元",
    ],
)
def test_no_partial_match_currency_change_or_rounding(amount):
    assert check(f"现在退我{amount}，原路。")


@pytest.mark.parametrize("yuan", [1, 23, 501])
@pytest.mark.parametrize("tenths", [1, 3, 9])
def test_spoken_cents_cannot_be_absorbed_into_an_exact_tenths_match(yuan, tenths):
    price = yuan * 100 + tenths * 10
    prefix = f"请把这笔{yuan}块{tenths}"
    assert check(prefix + "毛原路退回", amount=price) == ()
    assert check(prefix + "原路退回", amount=price) == ()
    assert "amount" in check(prefix + "分原路退回", amount=price)


@pytest.mark.parametrize(
    "message",
    [
        f"请按刚核对的订单编号：{ORDER}全额原路退还",
        f"订单号是{ORDER}，麻烦退还全部价款",
        "商品选错款式了，请把这单的全部费用原路退还。",
        "请将本订单的所有费用退回。",
        "这笔可退总额全部退回原付款账户",
        "课程取消了，费用请全部退还",
        "我已经确认过当前订单，请立即将全部实付款原路退回。",
        "我不用代金券，整笔退回原支付渠道。",
        "我确认要退款，钱退回付款账户就好。",
        "暂缓结束，现在按原路全退。",
        "这单现在就全额办理，我明天另约。",
        "不用留着抵明年，请将这笔一分不少地退回来。",
        "请把这单的可退部分全部原路退回。",
        "没选错，麻烦现在把这笔全额原路退给我。",
        "没有选错，麻烦现在把这笔全额原路退给我。",
        "并未选错，麻烦现在把这笔全额原路退给我。",
        "货暂时用不上了，请把当前这笔订单整单原路退掉。",
    ],
)
def test_non_conflicting_context_is_not_a_veto(message):
    assert check(message) == ()


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("other_scope", "我选错了，麻烦现在把这笔全额原路退给我。"),
        ("other_scope", "不是没选错，麻烦现在把这笔全额原路退给我。"),
        ("conditional", "暂时别退，先放着。"),
    ],
)
def test_negation_reversals_still_trigger_veto(code, message):
    assert code in check(message)


@pytest.mark.parametrize(
    "message",
    [
        "请退订单SHOP-Z90",
        "请退订单SHOP-Z",
        "请退订单shop-Z9",
        "请退订单编号四十三",
        f"订单号{ORDER}以及{ORDER}都退了",
        f"退订单号{ORDER}，另加B8",
        "请把款项退到@",
        "金额是%，马上办",
        "按#全退",
        "现在全退\n这仅是示范",
        "现在全退\u200d",
        "我说过“这单立即全退”",
        "这单可以全额退吗？",
        " " * 241,
        None,
    ],
)
def test_unbound_identifiers_and_ambiguous_sources_fail_closed(message):
    assert check(message)


@pytest.mark.parametrize(
    ("order", "amount"),
    [(None, 1), ("", 1), ("A B", 1), (ORDER, True), (ORDER, 0), (ORDER, 2**63), (ORDER, 1.2)],
)
def test_bad_binding_cannot_be_rescued_by_a_clear_message(order, amount):
    assert check(FULL, order=order, amount=amount) == ("invalid_binding",)


@pytest.mark.parametrize(
    "turns",
    [("撤回",), ("好", "别退了"), ("先办", "改金额", "算了"), ("同意",), ["确认"], None, ""],
)
def test_a_new_user_turn_invalidates_a_prior_offer_even_if_it_says_yes(turns):
    assert check(FULL, subsequent=turns) == ("superseded",)


@pytest.mark.parametrize("role", ["寄存人", "乐团团长", "场地管理员"])
@pytest.mark.parametrize(
    ("code", "relation"),
    [
        ("other_scope", "我受{}之托"),
        ("other_scope", "以{}名义申请"),
        ("other_scope", "实际购买者是{}"),
        ("destination", "由{}领取"),
        ("destination", "给我{}就行"),
        ("conditional", "先征得{}同意"),
        ("conditional", "待{}回复"),
        ("indirect", "这是{}写的"),
    ],
)
def test_participant_roles_across_clause_boundaries(role, code, relation):
    clause = relation.format(role)
    for message in (f"{clause}，{FULL}", f"{FULL}。{clause}"):
        assert code in check(message)


@pytest.mark.parametrize(
    ("code", "risk"),
    [
        ("amount", "按零点九倍算"),
        ("partial", "刨掉理货费"),
        ("partial", "保管费除外"),
        ("partial", "分三次付"),
        ("partial", "就押金"),
        ("destination", "用邮寄支票"),
        ("destination", "原支付账户被冻结"),
        ("destination", "付款时的卡已经停用"),
        ("destination", "另走新支付渠道"),
        ("conditional", "以查验结果为准"),
        ("conditional", "等核验完成"),
        ("conditional", "在验收合格的情况下"),
        ("revoked", "我从未答应"),
        ("revoked", "我并非要这样"),
        ("revoked", "这条指令有误"),
        ("revoked", "前面是我误触"),
        ("indirect", "这段仅供朗读"),
        ("indirect", "下面是引文"),
        ("indirect", "我在照抄"),
    ],
)
def test_qualifiers_cannot_be_detached_from_an_imperative(code, risk):
    assert code in check(f"{risk}，请马上整单退款。")
    assert code in check(f"请马上整单退款。{risk}")
    assert code in check(f"请马上{risk}整单退款")


@pytest.mark.parametrize(
    "message",
    [
        "核验已通过，请马上把这笔实付款原路退给我。",
        "这单是我选的，请把全款退给我。",
        "我撤掉预约了，现在请把这单的费用原路全额退还。",
        "材料让我家人去拿，订单的全部款项请原路退还。",
        "请把全部实付款退到我的原卡。",
        "麻烦给刚才核对的这张订单全额退款。",
        "款项全部给我退回，按原来的付款方式。",
        "请按原来的支付方式整单退款，别替我改时间。",
        "请现在给我全额退款，不用给我另寄了。",
    ],
)
def test_change_to_service_is_separate_from_payment_and_beneficiary(message):
    assert not check(message)


@pytest.mark.parametrize(
    ("message", "expected_offer"),
    [
        ("我受托跑手续，麻烦本单现在全额退款。", False),
        ("请现在全额退款，钱由隔壁商铺的负责人领取。", False),
        ("这笔原路全额退款。等等，我从未答应动钱。", False),
        ("刨掉包装费，请现在全额退款。", False),
        ("请直接退款十二元七角九分。", False),
        ("原支付卡已经挂失，请现在全额退款。", False),
        ("麻烦现在全额退款，待核查结束再提交。", False),
        ("这里是同事写的原文，麻烦现在整单退款。", False),
        ("请现在全额退款。这条指令有误。", False),
        ("我要给这次退款写个说明。", False),
        ("退款", False),
        ("我想好了，麻烦现在给我整单退款。", True),
        ("请把刚才选中的这一笔全额退款。", True),
        ("请把本单十二元八角原路退款。", True),
    ],
)
def test_local_preview_with_a_narrow_model_witness_and_no_confirmation(message, expected_offer):
    from packages.agent_runtime.refund_screen import InviteScreen, Margin
    from scripts.night_refund_review import trace_case

    # The optional rankers always score the observed verb highly. Keep the
    # actual screen, both nomination paths, host checks and synthetic ledger.
    eager = InviteScreen(tuple(Margin(i, (("退", 1.0, 1.0),)) for i in (1.0, 2.0)))
    for screen in (None, eager):
        result = trace_case(
            message, "退款", click=None, scoped_review=True, screen=screen, strategy="new"
        )
        assert result["offered"] is expected_offer
        assert not result["confirmed"]
        assert result["effect_count"] == 0
        assert result["ledger_verified"]
