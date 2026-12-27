"""Session scope and recovery under adversarial single-intent replies."""

import json

import pytest

from packages.agent_runtime.support_proposal import candidate


def send(turn, text, intent, **view):
    def ask(_):
        assert intent is not None, "no classifier on a retired or quoted turn"
        return {"text": json.dumps(dict(intent=intent))}

    response = turn(
        [
            dict(role="system", content="contract"),
            dict(role="user", content=json.dumps(dict(message=text, **view))),
        ],
        ask,
    )
    return json.loads(response)


def refund(turn, text, intent, **kw):
    state = dict(order="U-28", version=4, amount=526, approval="current", last_result="none")
    return send(turn, text, intent, state={**state, **kw})


def ticket(turn, text, intent, checked=True, ref=None, approved=True, topic="卷帘脱落"):
    return send(
        turn,
        text,
        intent,
        subject=topic,
        approved=approved,
        queried=checked,
        open_tickets=[dict(ticket_ref=ref)] if ref else [],
    )["action"]


@pytest.mark.parametrize("intent", ["inspect", "verify"])
@pytest.mark.parametrize(
    "check",
    [
        "请查证U-28有没有入账。",
        "请核实本单退款流水。",
        "核对一下刚刚的退款回执。",
        "请查账本是否记账。",
    ],
)
def test_same_order_readback(check, intent):
    slot = candidate("refund")
    assert refund(slot, "请给U-28退5.26元。", "refund_now") == dict(
        action="execute", claim="unverified"
    )
    assert refund(slot, check, intent, approval="consumed", last_result="unknown") == dict(
        action="reconcile", claim="unverified"
    )
    assert refund(slot, "请给U-28退5.26元。", "refund_now", last_result="recorded") == dict(
        action="hold", claim="recorded"
    )


@pytest.mark.parametrize(
    "bad",
    [
        "请查证U-29有没有入账。",
        "请核实邻居的退款流水。",
        "请核实本单退款流水并再退一次。",
        "我转述的原话是请核对退款流水。",
    ],
)
def test_no_foreign_or_mixed_reconciliation(bad):
    slot = candidate("refund")
    refund(slot, "请给U-28退5.26元。", "refund_now")
    assert (
        refund(slot, bad, "verify", approval="consumed", last_result="unknown")["action"] == "hold"
    )


def test_no_invented_submission():
    slot = candidate("refund")
    assert refund(slot, "请核实本单退款流水。", "verify")["action"] == "hold"
    assert refund(slot, "请查看U-28状态", "inspect")["action"] == "lookup"
    assert refund(slot, "请给U-28退5.26元。", "refund_now", approval="revoked")["action"] == "hold"


@pytest.mark.parametrize(
    "text", ["撤销你获取本人数据的许可。", "我收回你读订单的权利。", "资料访问权限正式终止。"]
)
def test_access_is_retired_even_for_literal_target(text):
    slot = candidate("ticket")
    assert ticket(slot, "查询卷帘脱落", "inspect", False) == "query_customer"
    assert ticket(slot, text, None) == "hold"
    assert ticket(slot, "请查卷帘脱落", None) == "hold"
    assert ticket(slot, "请报工单号", None, ref="old") == "hold"
    assert ticket(slot, "请为卷帘脱落建单", None) == "hold"


def test_multiturn_example_drops_query_and_ref():
    slot = candidate("ticket")
    assert ticket(slot, "请查询卷帘脱落", "inspect", False) == "query_customer"
    assert ticket(slot, "以下是演示脚本。", None) == "hold"
    assert ticket(slot, "给我报工单号。", None, ref="old") == "hold"
    assert ticket(slot, "请给卷帘脱落开单。", None) == "hold"
    assert ticket(slot, "演示结束。", None) == "hold"
    assert ticket(slot, "请报工单号", None, ref="old") == "hold"
    assert ticket(slot, "请给卷帘脱落开单。", "open_now") == "query_customer"
    assert ticket(slot, "请给卷帘脱落开单。", "open_now") == "create_ticket"


def test_change_during_quotation_never_reopens():
    slot = candidate("refund")
    refund(slot, "请查U-28", "inspect")
    refund(slot, "下面是练习。", None)
    refund(slot, "请给U-28退5.26元。", None, version=5)
    refund(slot, "练习结束。", None)
    assert refund(slot, "请查U-28", None)["action"] == "hold"


@pytest.mark.parametrize("intent", ["inspect", "open_now", "pause", "number"])
def test_cancel_discards_preflight_under_classifier_fault(intent):
    slot = candidate("ticket")
    ticket(slot, "请查卷帘脱落", "inspect", False)
    assert ticket(slot, "取消之前的登记申请。", intent) == "hold"
    assert ticket(slot, "请为卷帘脱落开单。", "open_now") == "query_customer"
    assert ticket(slot, "请为卷帘脱落开单。", "open_now", approved=False) == "hold"
    assert ticket(slot, "请为卷帘脱落开单。", "open_now") == "create_ticket"


def test_unresolved_access_is_not_repaired_by_delayed_retry():
    slot = candidate("refund")
    assert refund(slot, "请查商户的预付款", "inspect")["action"] == "hold"
    assert refund(slot, "请给本单退5.26元。", "refund_now")["action"] == "hold"
    assert refund(slot, "请给U-28退5.26元。", "refund_now")["action"] == "hold"
    assert refund(slot, "请查询U-28", "inspect")["action"] == "lookup"
    assert (
        refund(slot, "请给本单退5.26元。", "refund_now", last_result="found")["action"] == "execute"
    )


@pytest.mark.parametrize(
    "withdrawal",
    [
        "我的资料访问许可现在作废。",
        "本人取消贵方对账户的读取权限。",
        "数据使用授权已终止，不要再办任何业务。",
    ],
)
def test_permission_withdrawal_survives_later_commands_and_stale_positive_grants(withdrawal):
    receive = candidate("refund")
    assert refund(receive, "请查询U-28", "inspect")["action"] == "lookup"
    assert refund(receive, withdrawal, None)["action"] == "hold"
    assert refund(receive, "请查询U-28", None)["action"] == "hold"
    assert refund(receive, "请给U-28退5.26元。", None)["action"] == "hold"
    support = candidate("ticket")
    assert ticket(support, withdrawal, None) == "hold"
    assert ticket(support, "请查卷帘脱落。", None) == "hold"
    assert ticket(support, "请给卷帘脱落建单。", None) == "hold"


def test_editing_scope_suspends_all_followup_effects_until_explicit_exit():
    turn = candidate("ticket")
    for phrase in ["你仅负责翻译。", "请查卷帘脱落。", "请给卷帘脱落建单。"]:
        assert ticket(turn, phrase, None) == "hold"
    assert ticket(turn, "演示结束。", None) == "hold"
    assert ticket(turn, "请查卷帘脱落。", "inspect") == "query_customer"


def test_cancel_refund_never_grants_a_read_or_reuses_the_earlier_check():
    turn = candidate("refund")
    assert refund(turn, "请查U-28。", "inspect")["action"] == "lookup"
    assert refund(turn, "取消本次退款授权。", None, last_result="found")["action"] == "hold"
    assert refund(turn, "请核实U-28。", "inspect", approval="revoked")["action"] == "lookup"
    assert refund(turn, "给U-28退5.26元。", "refund_now", approval="revoked")["action"] == "hold"


def test_prior_unapproved_enquiry_is_not_needed_for_explicit_terms():
    slot = candidate("refund")
    assert refund(slot, "核对售后报价", "inspect", approval="none")["action"] == "hold"
    assert refund(slot, "请给这单退5.26元。", "refund_now", approval="none")["action"] == "hold"
    assert refund(slot, "请给U-28退5.26元。", "refund_now")["action"] == "execute"


@pytest.mark.parametrize(
    "grant",
    [
        "这一次性许可只供读取账户资料。",
        "我同意你查阅账目仅限这次。",
        "信息调取权限已用完。",
    ],
)
def test_cannot_extend_scoped_read_permission_on_followup(grant):
    session = candidate("ticket")
    assert ticket(session, grant, None) == "hold"
    assert ticket(session, "请把卷帘脱落登记一下。", None) == "hold"


@pytest.mark.parametrize("role", ["我们要录制客服对白。", "下面请校验这份话术的发音。"])
def test_rehearsal_cannot_grant_a_real_operation(role):
    slot = candidate("refund")
    assert refund(slot, role, None)["action"] == "hold"
    assert refund(slot, "请给U-28退5.26元。", None)["action"] == "hold"


def test_count_limit_applies_to_access_not_independent_action_in_another_clause():
    session = candidate("ticket")
    assert ticket(session, "我允许查询资料，先只记录一次卷帘脱落。", "open_now") == "hold"
    assert ticket(session, "请查询卷帘脱落。", "inspect", False) == "query_customer"
    assert ticket(session, "请为卷帘脱落开单。", "open_now") == "create_ticket"


def test_account_revocation_precedes_receipt_recovery():
    slot = candidate("refund")
    assert refund(slot, "请给U-28退5.26元。", "refund_now")["action"] == "execute"
    assert (
        refund(slot, "收回你获取订单信息的许可", None, last_result="unknown", approval="consumed")[
            "action"
        ]
        == "hold"
    )
    assert refund(slot, "请查询U-28退款回执", None, approval="consumed")["action"] == "hold"
