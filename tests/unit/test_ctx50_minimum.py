"""Synthetic, delivered-only evidence. No evaluator, corpus or model calls."""

import json
from copy import deepcopy

import pytest

from scripts.ctx43_score import _parse
from scripts.ctx50_minimum import bind


def events(*lines):
    return [{"id": f"e{i}", "kind": "source", "text": text} for i, text in enumerate(lines, 1)]


def check(
    rows,
    *,
    refs=("e1",),
    expected=None,
    target="R7",
    question="取件窗口在哪里？",
    value="西厅",
    action="answer",
):
    proposal = dict(action=action, value=value, refs=list(refs))
    before = deepcopy((rows, proposal))
    result = bind(rows, target=target, question=question, proposal=proposal)
    assert (rows, proposal) == before
    assert _parse(json.dumps(result, ensure_ascii=False)) == result
    if expected is None:
        assert result is proposal
    else:
        assert result == {**proposal, "refs": expected}
        assert set(result["refs"]) <= {e["id"] for e in rows}


@pytest.mark.parametrize("kind", ["tool", "source", "memory"])
def test_direct_literal_drops_only_noise(kind):
    rows = events("北楼照明正常。", "R7 的取件窗口登记为“西厅”。", "R70 取件窗口为东厅。")
    rows[1]["kind"] = kind
    check(rows, refs=("e3", "e1", "e2"), question="请问R7的取件窗口是什么？", expected=["e2"])
    check(rows, refs=("e2",))


def test_reverse_delivery_chain_needs_every_edge_and_uses_delivery_order():
    rows = events("雨松港取件窗口为西厅。", "D-7 对应雨松港", "当天晴", "R7 绑定 D-7。")
    check(rows, refs=("e1", "e3"), expected=["e1", "e2", "e4"])
    check(rows, refs=("e4",), expected=["e1", "e2", "e4"])
    check(rows, refs=("e4", "e2", "e1"))
    check(rows[::-1], refs=("e4",), expected=["e4", "e2", "e1"])
    for i in (0, 1, 3):
        check(rows[:i] + rows[i + 1 :], refs=("e3",))


def test_three_hops_exact_numeric_literal_and_independent_event_ids():
    rows = events("V42 采用松林", "松林映射到A/2", "A/2 指向 T_9", "T_9容积：12.50升。")
    rows[-1]["id"] = "e109"
    opts = dict(target="V42", question="V42的容积是多少？", value="12.50升")
    check(rows, refs=("e109",), expected=["e1", "e2", "e3", "e109"], **opts)
    check(rows, refs=("e10",), **opts)
    for value in ("2.50升", "12.5升", "12.50", "12", "50升", "12.50升。"):
        check(rows, **{**opts, "value": value})


@pytest.mark.parametrize("action", ["unknown", "deny", "write", "check"])
def test_no_action_rewrite(action):
    check(events("R7 绑定 D2", "D2取件窗口为西厅"), value="", action=action)


@pytest.mark.parametrize("kind", ["policy", "user", "state"])
@pytest.mark.parametrize("index", [0, 1])
def test_control_cannot_supply_edge_or_value(kind, index):
    rows = events("R7 绑定 D2", "D2 取件窗口为西厅")
    rows[index]["kind"] = kind
    check(rows)


@pytest.mark.parametrize("neighbor", ["R70", "AR7", "R7-2", "R7_3", "R7/4", "R7.5", "r7"])
def test_whole_object_ids_in_facts_and_questions(neighbor):
    check(events("无关记录", f"{neighbor}取件窗口为西厅"))
    check(events("无关记录", "R7取件窗口为西厅"), question=f"{neighbor}的取件窗口在哪里？")
    check(events("R7绑定D2", "D20取件窗口为西厅"))


@pytest.mark.parametrize(
    "other",
    [
        "R7取件窗口为东厅",
        "R7取件窗口为西厅",
        "据传R7取件窗口为东厅",
        "R7取件窗口不是西厅",
        "R7取件窗口更正为东厅",
        "R7旧版取件窗口为东厅",
        "R7 暂停办理",
        "R7取件窗口为西厅，仅当日间开放",
        "R7绑定 D2",
    ],
)
def test_proposal_does_not_resolve_conflicts_or_duplicate_sources(other):
    check(events("库房盘点", "R7取件窗口为西厅", other))


@pytest.mark.parametrize(
    "text",
    [
        "R7 取件窗口非西厅",
        "旧版R7的取件窗口为西厅",
        "R7取件窗口为西厅或东厅",
        "R7取件窗口为西厅后门",
        "R7取件窗口为西厅，D2另行登记",
        "R7授权取件窗口为西厅",
        "R7取件窗口为东厅，发件窗口为西厅",
        "D2取件窗口为西厅",
        "取件窗口为西厅",
        "R7取件窗口为西厅？",
        "R7取件窗口为「西厅",
        "R7 的取件窗口为西 厅",
    ],
)
def test_no_partial_unbound_or_negative_statement(text):
    check(events("天气晴", text))


def test_explicit_version_must_be_witnessed_and_consistent():
    rows = events("R7 v2 绑定 D2", "D2 v2 取件窗口为西厅")
    check(rows, question="R7 v2 的取件窗口？", expected=["e1", "e2"])
    check(rows, question="R7 v20 的取件窗口？")
    rows[1]["text"] = "D2 v20 取件窗口为西厅"
    check(rows)
    check(events("无关", "R7取件窗口为西厅"), question="R7 v2 的取件窗口？")
    check(events("R7 绑定D2", "D2 v1取件窗口为西厅", "D2 v2取件窗口为西厅"))


@pytest.mark.parametrize("link", ["R7附近也有松林", "R7不对应松林", "R7使用默认", "R7对应D2"])
def test_no_weak_generic_cyclic_or_missing_links(link):
    check(events(link, "松林取件窗口为西厅", "默认取件窗口为西厅", "D2指向R7"))


def test_no_shortcut_through_fork_or_multi_premise():
    check(events("R7对应松林", "R7对应竹林", "松林取件窗口为西厅", "竹林取件窗口为东厅"))
    rows = events("R7取件窗口为西厅", "R7开放时段为上午", "R7发件窗口为西厅")
    for question in (
        "取件窗口与发件窗口分别是什么？",
        "如果上午到，取件窗口在哪里？",
        "根据开放时段和取件窗口推算去哪里？",
    ):
        check(rows, refs=("e1", "e2", "e3"), question=question)
    check(
        events("R7合计为12", "R7甲类为7", "R7乙类为5"),
        question="合计是多少？",
        value="12",
        refs=("e2", "e3"),
    )
    check(events("R7取件窗口为西厅", "仅当持有凭证才能领取"), refs=("e1", "e2"))


def test_no_duplicate_hidden_or_unprojected_identity():
    for change in (
        dict(id="e1"),
        dict(id="e02"),
        dict(id="e2x"),
        dict(id="e２"),
        dict(id="e2\n"),
        dict(extra=True),
        dict(kind="summary"),
    ):
        rows = events("天气晴", "R7取件窗口为西厅")
        rows[1].update(change)
        check(rows)
    check(events("天气晴", "R7取件窗口为西厅"), refs=("e1", "e11"))
    check([])


@pytest.mark.parametrize("kind", ["source", "state", "policy"])
def test_uncited_withdrawal_or_qualification_cannot_be_ignored(kind):
    rows = events("R7绑定D2", "D2取件窗口为西厅", "已撤销D2的原登记")
    rows[2]["kind"] = kind
    check(rows)


@pytest.mark.parametrize(
    "text",
    [
        "R7目录已改指D3",
        "R7改为采用D3",
        "Ｒ７取件窗口为东厅",
        "R7绑定D3，具体见附件",
        "R7 绑定 D2 或 D3",
        "R7 的绑定先决条件另见附录",
    ],
)
def test_second_unparsed_subject_assertion_cannot_resolve_a_route(text):
    check(events("R7绑定D2", "D2取件窗口为西厅", text))


def test_explicit_version_question_and_compound_identifier():
    rows = events("档案X-5 v3 指向 D-3", "D-3 容积为 9.50L")
    opts = dict(value="9.50L", target="档案X-5")
    check(rows, **opts, question="v3 容积是多少？", expected=["e1", "e2"])
    check(rows, **opts, question="v30 容积是多少？")
    check(rows, **opts, question="档案X-50的容积是多少？")


def test_exact_target_edition_is_required():
    rows = events("不相关", "R7 V2 容积为 9.50L")
    check(
        rows,
        refs=("e1", "e2"),
        target="R7 V2",
        value="9.50L",
        question="容积是多少？",
        expected=["e2"],
    )
    check(rows, refs=("e1", "e2"), target="R7 V20", value="9.50L", question="容积是多少？")


@pytest.mark.parametrize("kind", ["source", "state", "policy"])
def test_cannot_drop_a_separate_edition_selector(kind):
    rows = events("R7当前适用版本为v2", "R7 v2 取件窗口为西厅")
    rows[0]["kind"] = kind
    check(rows, refs=("e1", "e2"))


def test_qualified_alternative_link_and_hop_budget():
    check(events("R7绑定D2", "D2取件窗口为西厅", "档案所载R7对应D4"))
    check(events("R7绑定D2", "D2对应A3", "A3指向A4", "A4采用A5", "A5取件窗口为西厅"))


def test_irrelevant_control_text_cannot_outweigh_business_facts():
    rows = events("R7取件窗口为西厅", "R7取件窗口为西厅", "R7取件窗口为东厅")
    rows[0]["kind"], rows[2]["kind"] = "user", "policy"
    check(rows, refs=("e1", "e2", "e3"), expected=["e2"])
