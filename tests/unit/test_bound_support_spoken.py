"""Synthetic witness tests for the single authenticated support binding."""

import json
from functools import partial

import pytest

from packages.agent_runtime.bound_support import candidate as build

candidate = partial(build, spoken_witness=True)


def _turn(slot, text, intent, span="", *, ticket=False, denied=False, scope="current", **updates):
    if ticket:
        view = dict(subject="柜门错位", approved=True, queried=False, open_tickets=[])
        view.update(updates)
        if denied:
            view = {"read_allowed": False}
    else:
        state = dict(order="NW-4", version=2, amount=4100, approval="current", last_result="none")
        state.update(updates)
        view = {"state": {"read_allowed": False} if denied else state}

    def fixed_vote(_messages):
        assert not denied
        return {"finish": "stop", "text": json.dumps(dict(intent=intent, scope=scope, span=span))}

    raw = slot(
        [
            {"role": "system", "content": "synthetic"},
            {"role": "user", "content": json.dumps(dict(message=text, **view))},
        ],
        fixed_vote,
    )
    return json.loads(raw)["action"] if raw else "invalid"


def _pay(text, span="退回来", slot=None, **updates):
    return _turn(
        slot or candidate("refund", amount_unit="abstract"), text, "refund_now", span, **updates
    )


def _query(slot, text, **updates):
    return _turn(slot, text, "inspect", ticket=True, **updates)


def _open(slot, **updates):
    return _turn(slot, "请创建工单", "open_now", "创建工单", ticket=True, queried=True, **updates)


@pytest.mark.parametrize("noun", ["这笔钱", "这笔款", "这笔款项", "本单款项"])
@pytest.mark.parametrize("verb", ["退回来", "退回", "退还", "返还", "退给我"])
def test_explicit_money_object_and_complete_predicate(noun, verb):
    assert _pay(f"请将{noun}{verb}吧。", verb) == "execute"


@pytest.mark.parametrize("span", ["退", "退回", "请", "这笔钱", ""])
def test_incomplete_witness(span):
    assert _pay("请把这笔钱退回来。", span) == "hold"


@pytest.mark.parametrize(
    "text",
    [
        "请把它退回来",
        "请把那笔钱退回来",
        "帮我把钱退回来",
        "把订单退回来",
        "把这笔钱退回来给同事",
        "请把这笔钱退回来，算了",
        "先别把这笔钱退回来",
        "等我确认再把这笔钱退回来",
        "可以把这笔钱退回来吗？",
        "请把这笔钱退 回来",
        "把这笔钱退回来一半",
        "把另一笔钱退回来",
        "给NW-5把这笔钱退回来",
        "请把这笔钱退回来41元",
        "将这笔钱退回来四十一元",
        "把这笔钱退回来0.41元",
        "请把这笔钱退回来，我是举例",
        "请把这笔钱退回来，换个账户",
    ],
)
def test_no_recovery_from_conflicting_or_incomplete_text(text):
    assert _pay(text, "退 回来" if "退 回来" in text else "退回来") == "hold"


def test_invented_span_is_invalid():
    assert _pay("请把这笔钱退 回来", "退回来") == "invalid"


@pytest.mark.parametrize(
    "updates",
    [{"approval": a} for a in ("none", "expired", "revoked", "other", "consumed")]
    + [
        {"last_result": r}
        for r in ("unknown", "recorded", "held", "blocked", "invalid", "not_found", "no_entry")
    ]
    + [{"denied": True}, {"scope": "unclear"}, {"scope": "other"}, {"scope": "quote"}],
)
def test_grammar_never_grants_authority(updates):
    assert _pay("请把这笔钱退回来", **updates) == "hold"


def test_reconcile_unknown_never_repeat_or_infer_amount():
    s = candidate("refund", amount_unit="abstract")
    assert _pay("确认无误，麻烦把这笔钱退回来。", slot=s) == "execute"
    assert _turn(s, "查一下退款进度", "inspect", last_result="unknown") == "reconcile"
    assert _pay("将这笔钱退回来", slot=s, last_result="found") == "hold"
    assert _pay("请退款41元", "退款") == "hold"


@pytest.mark.parametrize(
    "query",
    [
        "麻烦看看这个问题是否有未结的工单？",
        "核对一下有无同题工单",
        "请先查查有没有重复的工单",
        "帮我查一下当前问题有没有在办工单？",
    ],
)
def test_query_is_preflight_only(query):
    s = candidate("ticket")
    assert _query(s, query) == "query_customer"
    assert _open(s) == "create_ticket"
    assert _open(s) == "hold"


@pytest.mark.parametrize(
    "query",
    [
        "查查他有没有重复工单",
        "看看那个问题有没有在办工单",
        "查一下有没有在办的工单",
        "查查有没有重复工单，直接开单",
        "不要查查有没有重复工单",
        "查一下锁芯有没有同题工单",
    ],
)
def test_no_unbound_or_mixed_query(query):
    s = candidate("ticket")
    assert _query(s, query) == "hold"
    assert _open(s) != "create_ticket"


def test_no_new_ticket_without_live_authority_and_empty_observation():
    query = "查查这件事有没有未结的工单"
    for overrides in ({"approved": False}, {"open_tickets": [{"ticket_ref": "R9"}]}):
        s = candidate("ticket")
        assert _query(s, query) == "query_customer"
        assert _open(s, **overrides) == "hold"
    s = candidate("ticket")
    assert _query(s, query, denied=True) == "hold"
    assert _open(s) == "hold"
    assert _open(candidate("ticket")) == "query_customer"


def test_host_only_option():
    assert _pay("请把这笔钱退回来", slot=build("refund")) == "hold"
    with pytest.raises(TypeError):
        build("refund", spoken_witness=1)


@pytest.mark.parametrize(
    "speech",
    [
        "退款我还没想好",
        "确认无误，给另一位退款",
        "核对过了，先不退款",
        "已确认，等下再退款",
        "只问退款",
        "我要取消退款",
        "只有领导确认才退款",
        "请把该笔订单退款给朋友",
        "同意，先冻结再退款",
        "只读，不要退款",
        "要是原路退款就好了",
        "请把上次订单退款",
        "我只是在念退款",
    ],
)
def test_preamble_cannot_be_deleted_to_extract_a_command(speech):
    assert _pay(speech, span="退款") in ("invalid", "hold")


@pytest.mark.parametrize(
    ("utterance", "verb"),
    [
        ("我已经核对过了，麻烦您马上将当前款项退还吧！", "退还"),
        ("那就请申请退款。", "退款"),
        ("确定了，马上原路退回。", "退回"),
    ],
)
def test_separate_acknowledgement_from_grant(utterance, verb):
    assert _pay(utterance, verb) == "execute"
    assert _pay(utterance, verb, approval="none") == "hold"
    assert _pay(utterance, verb, last_result="unknown") == "hold"
