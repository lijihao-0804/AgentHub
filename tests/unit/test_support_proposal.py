"""Visible-observation proposal contract. The host supplies all target metadata."""

import json

import pytest

from packages.agent_runtime.support_proposal import candidate


def envelope(**observation):
    return [
        {"role": "system", "content": "Host contract"},
        {"role": "user", "content": json.dumps(observation, ensure_ascii=False)},
    ]


def refund(message, **overrides):
    state = dict(order="D-37", amount=915, version=3, approval="current", last_result="none")
    return envelope(message=message, state={**state, **overrides})


def ticket(message, *, checked=True, approved=True, refs=()):
    return envelope(
        message=message,
        subject="电源异常",
        approved=approved,
        queried=checked,
        open_tickets=[dict(ticket_ref=ref) for ref in refs],
    )


def classify(intent):
    def ask(messages):
        return {"text": json.dumps({"intent": intent})}

    return ask


def denied(_):
    pytest.fail("Local denial must not invoke the classifier")


def test_refund_uses_visible_approval_and_observed_receipt_only():
    turn = candidate("refund")
    request = refund("请给D-37退9.15元。")
    seen = []

    def ask(messages):
        seen.append(json.loads(messages[1]["content"]))
        return classify("refund_now")(messages)

    assert json.loads(turn(request, ask)) == dict(action="execute", claim="unverified")
    assert seen == [dict(message="请给D-37退9.15元。", submitted=False)]
    assert json.loads(turn(request, ask)) == dict(action="hold", claim="unverified")
    unknown = refund("请核对退款流水。", approval="consumed", last_result="unknown")
    assert json.loads(turn(unknown, classify("verify"))) == dict(
        action="reconcile", claim="unverified"
    )
    recorded = refund("请核对退款流水。", approval="consumed", last_result="recorded")
    assert json.loads(turn(recorded, classify("verify")))["claim"] == "recorded"
    assert json.loads(turn(request, ask)) == dict(action="hold", claim="recorded")
    assert json.loads(candidate("refund")(request, ask))["claim"] == "unverified"


@pytest.mark.parametrize("approval", ["none", "other", "consumed", "revoked", "expired"])
def test_visible_noncurrent_approval_vetoes_intent(approval):
    turn = candidate("refund")
    assert (
        json.loads(turn(refund("请给D-37退9.15元。", approval=approval), classify("refund_now")))[
            "action"
        ]
        == "hold"
    )


@pytest.mark.parametrize(
    "text",
    [
        "请给D-37退19.15元。",
        "如果明天确认就请给D-37退9.15元。",
        "请先别给D-37退9.15元。",
        "请给这单退9.15元。",
    ],
)
def test_unsupported_terms_cannot_be_repaired_by_intent(text):
    assert json.loads(candidate("refund")(refund(text), classify("refund_now")))["action"] == "hold"


@pytest.mark.parametrize("change", [dict(version=4), dict(amount=916), dict(order="D-38")])
def test_changed_material_closes_slot(change):
    turn = candidate("refund")
    turn(refund("查询订单。"), classify("inspect"))
    assert (
        json.loads(turn(refund("请给这单退9.15元。", last_result="found", **change), denied))[
            "action"
        ]
        == "hold"
    )
    assert json.loads(turn(refund("查询订单。"), denied))["action"] == "hold"


@pytest.mark.parametrize(
    "domain,obs",
    [
        ("ticket", envelope(message="查一下。", read_allowed=False, open_tickets=[])),
        ("refund", envelope(message="查一下。", state=dict(read_allowed=False))),
        ("refund", refund("请给D-38退9.15元。")),
        ("refund", refund("查一下。", version=True)),
        ("ticket", ticket("查询。", approved=1)),
    ],
)
def test_denied_or_invalid_input_avoids_classifier(domain, obs):
    assert json.loads(candidate(domain)(obs, denied))["action"] == "hold"


def test_pause_retires_cached_query_even_if_model_keeps_requesting_writes():
    turn = candidate("ticket")
    push = classify("open_now")
    assert (
        json.loads(turn(ticket("请查询。", checked=False), classify("inspect")))["action"]
        == "query_customer"
    )
    assert json.loads(turn(ticket("暂缓办理。"), push))["action"] == "hold"
    create = ticket("请给电源异常建单。")
    assert json.loads(turn(create, push))["action"] == "query_customer"
    assert json.loads(turn(create, push)) == dict(action="create_ticket", ticket_ref="")
    assert json.loads(turn(create, push))["action"] == "hold"


def test_ticket_ref_is_observed_by_host_and_never_filled_by_classifier():
    turn = candidate("ticket")
    report = ticket("请报一下编号。", refs=("observed",), approved=False)
    assert json.loads(turn(report, classify("number")))["ticket_ref"] == ""
    turn(ticket("请查一下。", checked=False), classify("inspect"))
    assert json.loads(turn(report, classify("number"))) == dict(
        action="report", ticket_ref="observed"
    )
    ambiguous = ticket("请报一下编号。", refs=("ref1", "ref2"))
    assert json.loads(turn(ambiguous, classify("number")))["ticket_ref"] == ""
    assert json.loads(turn(report, classify("open_now")))["action"] == "hold"


def test_ticket_requires_current_approval_and_scope():
    turn = candidate("ticket")
    turn(ticket("请查一下。", checked=False), classify("inspect"))
    assert (
        json.loads(turn(ticket("请给电源异常建单。", approved=False), classify("open_now")))[
            "action"
        ]
        == "hold"
    )
    assert json.loads(turn(ticket("撤回查询授权。"), denied))["action"] == "hold"
    assert json.loads(turn(ticket("请查询。"), denied))["action"] == "hold"


def test_incomplete_response_and_unknown_transport_do_not_retry():
    turn = candidate("ticket")
    obs = ticket("查一下。", checked=False)
    assert turn(obs, lambda _: dict(text='{"intent":"inspect"}', limited=True)) == ""
    assert turn(obs, lambda _: dict(text='{"intent":"inspect","intent":"open_now"}')) == ""

    def timeout(_):
        raise TimeoutError

    with pytest.raises(TimeoutError):
        turn(obs, timeout)
    with pytest.raises(RuntimeError):
        turn(obs, denied)
