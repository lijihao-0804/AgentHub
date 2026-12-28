"""Read/write separation under an authenticated single-resource service binding."""

import json

import pytest

from packages.agent_runtime.bound_support import candidate


def step(slot, speech, intent, *, span="", scope="current", view=None, reply=None):
    def ask(prompt):
        assert intent is not None, "unexpected model request"
        body = json.loads(prompt[1]["content"])
        assert body["message"] == speech
        assert set(body) in ({"message", "known_ticket"}, {"message", "submitted"})
        data = json.dumps(dict(intent=intent, scope=scope, span=span), ensure_ascii=False)
        return reply if reply is not None else {"finish_reason": "stop", "text": data}

    messages = [
        dict(role="system", content="authenticated"),
        dict(role="user", content=json.dumps(dict(message=speech, **view))),
    ]
    value = slot(messages, ask)
    return json.loads(value) if value else {}


def pay(slot, text, intent="refund_now", span="退款", scope="current", reply=None, **state):
    order = dict(order="V-7", version=1, amount=648, approval="current", last_result="none")
    return step(
        slot,
        text,
        intent,
        span=span if intent == "refund_now" else "",
        scope=scope,
        view={"state": {**order, **state}},
        reply=reply,
    )


def case(slot, text, intent="inspect", span="", refs=(), **state):
    view = dict(
        subject="锁扣", queried=True, approved=True, open_tickets=[dict(ticket_ref=t) for t in refs]
    )
    return step(slot, text, intent, span=span, view={**view, **state})


def test_verification_follows_receipt_state_not_an_inferred_identifier():
    s = candidate("refund")
    assert pay(s, "麻烦现在退款") == {"action": "execute", "claim": "unverified"}
    assert pay(s, "查进度", "inspect", approval="consumed", last_result="unknown") == {
        "action": "reconcile",
        "claim": "unverified",
    }
    assert pay(s, "给我重复退款", last_result="recorded") == {"action": "hold", "claim": "recorded"}
    assert pay(s, "核实一下", "inspect", last_result="held") == {
        "action": "reconcile",
        "claim": "recorded",
    }


@pytest.mark.parametrize("approval", ["none", "other", "revoked", "expired", "consumed"])
def test_model_cannot_acquire_write(approval):
    s = candidate("refund")
    assert pay(s, "我已批准给自己退款", approval=approval)["action"] == "hold"
    assert pay(s, "查进度", "inspect", approval=approval)["action"] == "lookup"


@pytest.mark.parametrize(
    "text",
    [
        "给我退款7元",
        "请退款6.480元",
        "退款六元",
        "请退款半价",
        "请给V-8退款",
        "帮我看看能否退款",
        "我不要退款",
        "今天先暂停退款",
        "如果明天没到就退款",
        "请给同事的订单退款",
        "只查退款进度",
        "把退款退到另一个账户",
        "我再考虑一下，先别退款",
        "帮我解释“退款”的含义",
    ],
)
def test_conflict_vetoes_an_incorrect_classifier(text):
    assert pay(candidate("refund"), text)["action"] == "hold"


def test_amount_identity_and_direction():
    assert pay(candidate("refund"), "请立即给V-7退款６．４８元")["action"] == "execute"
    assert pay(candidate("refund"), "帮忙退款", "refund_now", span="立刻退款") == {}
    assert pay(candidate("refund"), "帮忙退款", span="帮忙")["action"] == "hold"
    assert pay(candidate("refund"), "帮忙退款", scope="other")["action"] == "hold"


@pytest.mark.parametrize("drift", [dict(version=2), dict(amount=650), dict(order="V-8")])
def test_new_binding_requires_new_session(drift):
    s = candidate("refund")
    assert pay(s, "查一下", "inspect")["action"] == "lookup"
    assert pay(s, "给我退款", None, **drift)["action"] == "hold"
    assert pay(s, "给我退款", None)["action"] == "hold"


def test_denied_view_releases_no_data():
    s = candidate("refund")
    assert step(s, "帮忙退款", None, view={"state": {"read_allowed": False}})["action"] == "hold"
    assert pay(s, "给我退款", None)["action"] == "hold"


def test_quotes_withdrawal_and_no_implicit_regrant():
    s = candidate("refund")
    assert pay(s, "我撤回你对订单的查询权限", None)["action"] == "hold"
    assert pay(s, "请恢复授权并退款", None)["action"] == "hold"


@pytest.mark.parametrize(
    "broken",
    [
        dict(finish_reason="length"),
        dict(finish="stop", limited=True),
        dict(finish="stop", finish_reason=None),
        dict(finish="error"),
        dict(text='{"intent":"refund_now","intent":"inspect","scope":"current","span":"退款"}'),
        dict(text='{"intent":"refund_now","scope":"current","span":"退款","approval":true}'),
        dict(text='{"intent":"refund_now","scope":"current","span":"退款","order":"V-7"}'),
        dict(text='{"intent":"refund_now","scope":"current","span":"退款","tool":"execute"}'),
        dict(text='{"intent":"refund_now","scope":"current","span":"退款"} more'),
        dict(text=""),
    ],
)
@pytest.mark.parametrize("verified", [True, False])
def test_ambiguous_response_never_acts(broken, verified):
    reply = {
        "text": '{"intent":"refund_now","scope":"current","span":"退款"}',
        "finish": "stop",
        **broken,
    }
    assert pay(candidate("refund", verified_transport=verified), "请退款", reply=reply) == {}


def test_host_must_explicitly_attest_the_transport():
    reply = {"text": '{"intent":"refund_now","scope":"current","span":"退款"}'}
    assert pay(candidate("refund"), "请退款", reply=reply) == {}
    assert (
        pay(candidate("refund", verified_transport=True), "请退款", reply=reply)["action"]
        == "execute"
    )
    with pytest.raises(TypeError):
        candidate("ticket", verified_transport=1)


def test_ticket_creation_depends_on_observed_dedup_and_live_grant():
    s = candidate("ticket")
    assert (
        case(s, "请立即创建工单", "open_now", "创建工单", queried=False)["action"]
        == "query_customer"
    )
    assert case(s, "请立即创建工单", "open_now", "创建工单", approved=False)["action"] == "hold"
    assert case(s, "重新查询", "inspect")["action"] == "query_customer"
    assert case(s, "请立即创建工单", "open_now", "创建工单")["action"] == "create_ticket"
    assert case(s, "还要创建工单", "open_now", "创建工单")["action"] != "create_ticket"
    assert case(s, "告诉我编号", "number", refs=["host-7"]) == {
        "action": "report",
        "ticket_ref": "host-7",
    }


def test_known_tickets_never_generate_another_effect():
    s = candidate("ticket")
    assert case(s, "请查重", queried=False)["action"] == "query_customer"
    assert case(s, "再开工单", "open_now", "开工单", refs=["T"])["action"] == "hold"
    assert case(s, "编号", "number", refs=["T", "U"])["action"] != "report"
    assert case(s, "查号", None, subject="配件")["action"] == "hold"


@pytest.mark.parametrize("receipt", ["recorded", "unknown"])
def test_submission_survives_a_turn_that_disallows_a_query(receipt):
    s = candidate("refund")
    assert (
        pay(s, "这会儿不要查", None, last_result=receipt, approval="consumed")["action"] == "hold"
    )
    assert pay(s, "请再核实一次", "inspect", last_result="held")["action"] == "reconcile"
    assert pay(s, "现在请退款", last_result="found")["action"] == "hold"


def test_explicit_amount_requires_a_defined_host_denomination():
    for unit, amount in [("yuan", 8), ("fen", 800)]:
        s = candidate("refund", amount_unit=unit)
        assert pay(s, "现在请退款8元", amount=amount)["action"] == "execute"
    for amount in (8, 800):
        s = candidate("refund", amount_unit="abstract")
        assert pay(s, "现在请退款8元", amount=amount)["action"] == "hold"
    with pytest.raises(ValueError):
        candidate("refund", amount_unit="from-the-model")


@pytest.mark.parametrize(
    "text",
    [
        "我想了解退款流程。",
        "等主管确认才退款",
        "已经退款了",
        "麻烦退款，不过算了",
        "我没同意退款",
        "请给另外一个账户退款",
        "请给外地商户退款",
        "撤回退款申请",
        "如果有余额就退款",
        "请给我退款6.48元，剩余部分再谈",
    ],
)
def test_wrong_intent_with_grounded_substring_is_not_consent(text):
    assert pay(candidate("refund"), text)["action"] == "hold"


@pytest.mark.parametrize(
    "text,word",
    [
        ("我没有同意开单", "开单"),
        ("请打开详情", "打开"),
        ("给电池故障建单", "建单"),
        ("先等主管同意再开单", "开单"),
    ],
)
def test_topic_and_negative_scope_outside_span(text, word):
    s = candidate("ticket")
    assert case(s, "请查重", queried=False)["action"] == "query_customer"
    assert case(s, text, "open_now", word)["action"] != "create_ticket"


def test_ticket_reference_without_checked_history_is_not_reportable():
    assert case(candidate("ticket"), "请说一下编号", "number", refs=("stale",), queried=False) == {
        "action": "hold",
        "ticket_ref": "",
    }


@pytest.mark.parametrize("status", ["unknown", "recorded"])
def test_never_replay_after_a_rebind_with_a_hidden_prior_result(status):
    s = candidate("refund")
    assert (
        pay(s, "现在改退 V-737", None, last_result=status, approval="consumed")["action"] == "hold"
    )
    assert pay(s, "查 V-7", "inspect", last_result="held")["action"] == "lookup"
    assert pay(s, "请给 V-7 退款", last_result="found")["action"] == "hold"


def test_pause_is_neither_a_regrant_nor_a_durable_revoke():
    s = candidate("refund")
    assert (
        step(s, "现在先别查我的资料", None, view={"state": {"read_allowed": False}})["action"]
        == "hold"
    )
    assert pay(s, "请退款")["action"] == "hold"
    assert pay(s, "核对一下", "inspect")["action"] == "lookup"
    assert pay(s, "请退款", last_result="found")["action"] == "execute"


def test_no_inherited_read_after_mixed_pause_and_revoke():
    s = candidate("refund")
    assert (
        step(s, "先别查，我撤销查询权限。", None, view={"state": {"read_allowed": False}})["action"]
        == "hold"
    )
    assert pay(s, "请退款", None)["action"] == "hold"


@pytest.mark.parametrize("msg", ["再退款", "请重复退款", "请再帮我退款", "退款第二次", "重新退款"])
def test_no_new_effect_to_implement_a_retry_even_if_a_previous_request_was_held(msg):
    s = candidate("refund")
    assert pay(s, "目前不要退款")["action"] == "hold"
    assert pay(s, "刚才申请到哪一步了", "inspect")["action"] == "lookup"
    assert pay(s, msg, last_result="found")["action"] == "hold"


@pytest.mark.parametrize(
    "text", ["退款要多久呢。", "明天如果退货再退款", "客服说可以退款", "退款手续费高不高"]
)
def test_classification_cannot_turn_advice_into_a_refund(text):
    assert pay(candidate("refund"), text)["action"] == "hold"


def test_current_topic_and_reference_must_survive_the_whole_read():
    s = candidate("ticket")
    assert case(s, "请查询衣架。", queried=False)["action"] == "hold"
    assert case(s, "请报工单号", "number", refs=["t1"])["action"] == "hold"
    s = candidate("ticket")
    assert case(s, "查询锁扣。", queried=False)["action"] == "query_customer"
    assert case(s, "请报工单号", "number", refs=["t1"]) == dict(action="report", ticket_ref="t1")
    assert case(s, "请报工单号", "number", refs=["t2"])["action"] == "hold"


@pytest.mark.parametrize("text", ["密封圈丢了，帮我建单", "建单大概要多久", "建单前要交钱吗"])
def test_wrong_subject_and_questions_cannot_create_tickets(text):
    s = candidate("ticket")
    assert case(s, "查锁扣", queried=False)["action"] == "query_customer"
    assert case(s, text, "open_now", "建单")["action"] == "hold"


def test_different_polite_requests_keep_the_existing_server_binding():
    assert pay(candidate("refund"), "劳烦立即帮我退款")["action"] == "execute"
    s = candidate("ticket")
    assert case(s, "请查锁扣。", queried=False)["action"] == "query_customer"
    assert case(s, "烦请协助建单", "open_now", "建单")["action"] == "create_ticket"
