"""Synthetic development contrasts, no benchmark fixtures."""

import pytest

from scripts.ctx49_retrieval import expand


def rows(*texts):
    return [dict(id=str(i), kind="source", text=t) for i, t in enumerate(texts)]


def run(data, keep=(0,), limit=32, question="取件窗口在哪里？"):
    return expand(
        data,
        [data[i] for i in keep],
        target="R42",
        question=question,
        fits=lambda group: len(group) <= limit,
    )


def test_reverse_three_edges_atomic_and_no_side_branch():
    data = rows(
        "晚霞港取件窗口为西楼", "青藤对应晚霞港", "R42 使用松林", "松林对应青藤", "松林昨日巡检"
    )
    before = [e.copy() for e in data]
    assert run(data, (2,), 3) == [data[2]]
    assert run(data, (2,), 4) == data[:4]
    assert data == before
    assert run(data, (2, 3)) == data[:4]


def test_identifier_and_no_prefix():
    data = rows("R42 绑定 D2", "D20 取件窗口为北楼", "D2 取件窗口为南楼")
    assert run(data) == [data[0], data[2]]


@pytest.mark.parametrize("label", ["默认", "公共", "统一", "登记", "昨天", "common"])
def test_generic(label):
    data = rows(f"R42 使用 {label}", f"{label} 取件窗口为西楼")
    assert run(data) == data[:1]


def test_versions_and_tied_forks():
    data = rows("R42 采用青藤", "青藤 v1 取件窗口为甲", "青藤 v2 取件窗口为乙")
    assert run(data) == data[:1]
    assert run(data, question="v2 取件窗口？") == [data[0], data[2]]
    data[0]["text"] += " v1"
    assert run(data) == data[:2]


def test_no_orphan_or_alternate_when_already_delivered():
    data = rows("R42 对应秋叶谷", "秋叶谷取件窗口为乙", "秋叶谷对应长江湾")
    assert run(data, (0, 1)) == data[:2]
    assert run(data, question="开放时段？") == data[:1]
    assert run(data, (1,)) == [data[1]]


def test_no_fourth_hop_or_unselected_control_row():
    data = rows("R42 绑定 A2", "A2 对应 B3", "B3 连接 C4", "C4 指向 D5", "D5 取件窗口为甲")
    assert run(data) == data[:1]
    data[3]["text"] += "取件窗口"
    assert run(data) == data[:4]
    data[1]["kind"] = "policy"
    assert run(data) == data[:1]


def test_reject_invalid_selection_and_extra_fields():
    data = rows("R42", "another")
    for keep in [(0, 0), (1, 0)]:
        with pytest.raises(ValueError):
            run(data, keep)
    with pytest.raises(ValueError):
        run(data, limit=0)
    data[1]["private"] = "synthetic"
    with pytest.raises(ValueError):
        run(data)


def test_question_echo_cannot_satisfy_or_create_anchor():
    data = rows("R42 取件窗口在哪里？", "R42 绑定临溪阁", "临溪阁取件窗口为西侧")
    data[0]["kind"] = "user"
    assert run(data, (0, 1)) == data
    assert run(data) == data[:1]


def test_competing_selected_revisions():
    data = rows("R42 v1 使用临溪阁", "R42 v2 使用山谷", "临溪阁取件窗口为西侧")
    assert run(data, (0, 1)) == data[:2]
    assert run(data, (0, 1), question="v1 取件窗口？") == data


def test_generic_common_phrase_and_stale_revision():
    data = rows("R42 使用蓝山谷", "蓝山谷旧版取件窗口为西侧", "蓝山谷巡检完毕")
    assert run(data) == data[:1]
    data = rows("R42 使用蓝山谷", "蓝山谷取件窗口为西侧", "蓝山谷已关", "蓝山谷下雨")
    assert run(data) == data[:1]


def test_sibling_identity_and_explicit_cross_reference():
    data = rows("R42 使用青溪桥", "R43 青溪桥取件窗口为东侧")
    assert run(data) == data[:1]
    data[0]["text"] += "，另见 R43"
    assert run(data) == data


def test_version_shaped_target_and_selected_endpoint():
    data = rows("V42 使用青溪桥", "青溪桥连接枫林谷", "枫林谷取件窗口在西侧")
    assert (
        expand(
            data,
            [data[0], data[2]],
            target="V42",
            question="V42 取件窗口？",
            fits=lambda group: True,
        )
        == data
    )


def test_cross_reference_from_intermediate_row():
    data = rows("R42 使用青溪桥", "青溪桥对应工牌 T8", "T8 取件窗口为东侧")
    assert run(data) == data


def test_budget_cannot_replace_destination_with_weaker_match():
    data = rows("R42 绑定白桦林", "白桦林仅有入库日期", "白桦林转查雪松桥", "雪松桥入库点为东")
    assert run(data, limit=2, question="入库点在哪？") == data[:1]
    assert run(data, limit=3, question="入库点在哪？") == [data[i] for i in (0, 2, 3)]


@pytest.mark.parametrize("target", ["H61", "V61"])
def test_preselected_records_must_not_break_fork_ties(target):
    data = rows(
        target + "走兰舟",
        "派工K7把兰舟转给石斑",
        "仓管D5的石斑入库点在甲区",
        "仓管D6的石斑入库点在乙区",
    )
    opts = dict(target=target, question="入库点在哪？", fits=lambda group: True)
    assert expand(data[:3], data[:1], **opts) == data[:3]
    for side in (2, 3):
        base = [data[0], data[side]]
        assert expand(data, base, **opts) == base


def test_reverse_independently_numbered_chain_with_intermediate_query_match():
    data = rows(
        "仓单G1的栗树收件站为东楼",
        "单据F2显示青鱼转交栗树",
        "R42走薄荷",
        "事务K9：薄荷对接青鱼",
        "昨晚盘点薄荷物资",
    )
    ask = "依转交链，最终收件站是什么？"
    assert run(data, (2,), question=ask) == data[:4]
    assert run(data, (2,), limit=3, question=ask) == [data[2]]
    assert run(data, (2, 4), question=ask) == data


def test_weak_overlap_needs_independent_continuation_and_unique_destination():
    data = rows("R42走薄荷", "事务K2：薄荷收件站为西楼")
    assert run(data, question="收件站是什么？") == data[:1]
    data = rows(
        "R42走薄荷", "事务K2：薄荷对接青鱼", "单据D1的青鱼收件站为北楼", "单据D2的青鱼收件站为东楼"
    )
    assert run(data, question="收件站是什么？") == data[:1]
