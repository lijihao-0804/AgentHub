"""Synthetic development-only projections for multi-record retrieval."""

from copy import deepcopy
from itertools import permutations

import pytest

from scripts.ctx47_closure import select
from scripts.ctx50_paths import expand


def rows(*texts):
    return [dict(kind="source", text=text, id=f"e{i}") for i, text in enumerate(texts)]


def run(data, kept=(0,), *, target="M72", question="签收点在哪？", limit=32):
    before = deepcopy(data)
    base = [data[i].copy() for i in kept]
    result = expand(
        data, base, target=target, question=question, fits=lambda group: len(group) <= limit
    )
    assert before == data and base == [data[i] for i in kept]
    assert [e for e in result if e in base] == base
    assert [e for e in data if e in result] == result
    assert len(result) - len(base) <= 4
    return result


def test_reverse_four_edges_real_closure_and_no_prefix_matches():
    data = rows(
        "F5 的签收点为北门",
        "F50 的签收点为南门",
        "K7 映射到 F5",
        "B3 指向 K7",
        "D9 绑定 B3",
        "M72 对应 D9",
        "M720 绑定 F50",
    )
    assert run(data, (5,)) == [data[i] for i in (0, 2, 3, 4, 5)]
    assert run(data, (5,), limit=4) == data[5:6]
    assert run(data, (0, 3, 5)) == [data[i] for i in (0, 2, 3, 4, 5)]
    opts = dict(target="M72", question="签收点在哪？", fits=lambda x: len(x) <= 6)
    base = select(data, **opts)
    assert expand(data, base, **opts) == base


def test_real_closure_can_supply_only_the_anchor():
    data = rows("M72走兰舟", "独立单K8把兰舟转给石斑", "凭证T3的石斑签收点在西门")
    opts = dict(target="M72", question="签收点在哪？", fits=lambda x: len(x) <= 3)
    base = select(data, **opts)
    assert base == data[:1]
    assert expand(data, base, **opts) == data


def test_mixed_routes_are_joint_even_with_a_selected_terminal():
    data = rows(
        "M72走兰舟，另见 F4", "F4 签收点为甲", "派单K7把兰舟转给石斑", "表单D5的石斑签收点在乙"
    )
    for order in permutations(data):
        view = list(order)
        anchor = (view.index(data[0]),)
        assert run(view, anchor) == view
        assert run(view, anchor, limit=3) == data[:1]
    assert run(data, (0, 1)) == data
    assert run(data, (0, 3)) == data
    assert run(data, (0, 1), limit=3) == data[:2]


def test_shared_prefix_fork_and_converging_routes():
    data = rows("M72 指向 K1", "K1 引用 B3 和 C4", "B3 签收点为甲", "C4 签收点为乙")
    assert run(data) == data
    assert run(data, limit=3) == data[:1]
    data = rows("M72 引用 B3 和 C4", "B3 对应 Z9", "C4 指向 Z9", "Z9 签收点为乙")
    assert run(data) == data
    assert run(data, limit=3) == data[:1]


def test_overflow_or_missing_final_link_never_fills_with_fragments():
    data = rows(
        "M72 绑定 F3", "F3 转给 K7", "K7 指向 X8", "X8 使用 G2", "G2 转交 B5", "B5 签收点为甲"
    )
    assert run(data) == data[:1]
    assert run(data[:-1]) == data[:1]
    fork = rows("M72 对应 F3", *(f"F3 签收点为{v}" for v in "甲乙丙丁戊"))
    assert run(fork) == fork[:1]
    assert run(fork, (0, 1)) == fork
    assert run(data, (0, 3)) == data
    with_short_branch = [*data, dict(id="other", kind="memory", text="F3 签收点为南门")]
    assert run(with_short_branch) == data[:1]


def test_intermediate_attribute_does_not_become_the_answer():
    data = rows("M72 指向 F3", "F3 的交接标记为 K9", "K9 签收点为北门")
    ask = "请查 M72 的交接标记对应的签收点在哪？"
    assert run(data, question=ask) == data
    assert run(data[:2], question=ask) == data[:1]


def test_exact_identifiers_can_reference_a_longer_identifier_in_same_family():
    data = rows("M72 对应 B1", "B1 转交 B10", "B10 签收点为东门", "B100 签收点为南门")
    assert run(data) == data[:3]


def test_one_weak_argument_needs_continuation_and_shared_values_are_not_keys():
    data = rows("M72走兰舟", "独立单K8：兰舟签收点为东门")
    assert run(data) == data[:1]
    data = rows("M72 颜色为绿色", "独立单K8颜色为绿色，签收点为东门")
    assert run(data) == data[:1]


def test_two_systems_without_shared_ids_need_distinct_lexical_arguments():
    data = rows(
        "M72走兰舟",
        "派单K7把兰舟转给石斑",
        "凭证D3的石斑签收点在东楼",
        "派单K8把松针转给海燕",
        "凭证D4的海燕签收点在南楼",
    )
    assert run(data) == data[:3]
    assert run(data[:2] + data[3:]) == data[:1]


def test_possessive_and_quoted_alias_boundaries():
    for name in ("夏林", "「夏林」"):
        data = rows("M72 别名为「夏林」", f"独立单K8的{name}的签收点为北岸")
        assert run(data) == data


def test_view_normalization_and_no_stale_paths_between_calls():
    data = rows("Ｍ７２ 关联 Ｂ５", "b5 关联 K8", "k8 签收点为西门")
    assert run(data) == data
    assert run(data[::2]) == data[:1]
    assert run(data, target="M72 P6") == data[:1]
    assert run(data, target="M73") == data[:1]


def test_independent_weak_keys_can_support_an_unseen_predicate():
    data = rows(
        "M72 经晨雾",
        "交换单K6按晨雾换领竹青",
        "索引B8的竹青签收点为北岸",
        "交换单K9按晚霞换领月白",
        "索引C4的月白签收点为南岸",
    )
    assert run(data) == data[:3]
    assert run(data, limit=2) == data[:1]
    assert run(data[:2] + data[3:]) == data[:1]


@pytest.mark.parametrize(
    "relay", ["按竹青换领晨雾", "按晨雾。另记竹青", "按晨雾竹青", "按晨雾换领竹青色"]
)
def test_weak_relay_needs_ordered_distinct_arguments_in_the_same_clause(relay):
    data = rows("M72 经晨雾", "交换单K6" + relay, "索引B8的竹青签收点为北岸")
    assert run(data) == data[:1]


def test_only_the_base_and_complete_union_reach_budget_callback():
    data = rows(
        "M72 使用松林", "松林对应青藤", "青藤对应晚霞港", "晚霞港签收点为西楼", "松林昨日巡检"
    )
    sizes = []

    def fits(group):
        sizes.append(len(group))
        return len(group) < 4

    assert expand(data, data[:1], target="M72", question="签收点在哪？", fits=fits) == data[:1]
    assert sizes == [1, 4]
    assert run(data) == data[:4]


def test_reverse_weak_path_does_not_end_on_question_predicate():
    data = rows(
        "明细G1的栗树签收点为东楼",
        "单据F2显示青鱼转交栗树",
        "M72走薄荷",
        "事务K9：薄荷对接青鱼",
        "昨晚盘点薄荷物资",
    )
    ask = "依转交链，最终签收点是什么？"
    assert run(data, (2,), question=ask) == data[:4]
    assert run(data[1:], (1,), question=ask) == data[2:3]
    assert run(data, (2,), question=ask, limit=3) == data[2:3]


@pytest.mark.parametrize("name", ["默认", "公共", "登记", "昨日", "common", "通用名称"])
def test_generic_and_unrelated_records_do_not_form_links(name):
    data = rows(f"M72 使用 {name}", f"{name} 签收点为西楼")
    assert run(data) == data[:1]


@pytest.mark.parametrize(
    "left,right",
    [
        ("M72的单据转交青藤", "F8的单据转交红松，签收点为南门"),
        ("M72使用北岸青藤", "F8使用南岸青藤，签收点为东楼"),
        ("M72使用青藤", "青藤园签收点为西楼"),
        ("M72 绑定 F1", "F1 签收点为"),
        ("M72 绑定 F1", "F1 签收日期为周末"),
        ("M72 绑定 F1", "F1 签收点"),
        ("M72 绑定 F1", "F1 签收点在哪里？"),
        ("M72 绑定 F1", "F1 签收点负责人为甲"),
        ("M72 颜色：绿色", "P7 颜色：绿色，签收点为北门"),
        ("M72 绑定 F1", "F1 签收点待查"),
        ("M72使用青藤", "M73 青藤签收点为东楼"),
        ("M72使用青藤", "青藤旧版签收点为西楼"),
    ],
)
def test_no_false_edge_or_partial_field(left, right):
    data = rows(left, right)
    assert run(data) == data[:1]


def test_version_shaped_entity_and_requested_revision():
    data = rows("V72 关联 B5", "B5 v1 签收点为北楼", "B5 v2 签收点为南楼")
    assert run(data, target="V72", question="V72 v2 签收点？") == [data[0], data[2]]
    data[0]["text"] += " v1"
    assert run(data, target="V72") == data[:2]
    assert run(data, target="V72", question="v2 签收点？") == data[:1]


def test_selected_control_rows_do_not_seed_or_bridge():
    data = rows("M72 绑定 B5", "B5 指向 F4", "F4 签收点为南楼")
    for kind in ("user", "policy"):
        data[1]["kind"] = kind
        assert run(data, (0, 1)) == data[:2]
        assert run(data) == data[:1]
        data[0]["kind"], data[1]["kind"] = kind, "source"
        assert run(data) == data[:1]
        data[0]["kind"] = "source"
    data[1]["kind"] = "state"
    assert run(data) == data[:1]
    data[1]["kind"], data[2]["kind"] = "tool", "memory"
    assert run(data) == data
    assert run(data, (1,)) == data[1:2]


def test_only_valid_authorized_projection_and_ordered_base():
    data = rows("M72 关联 B5", "B5 签收点为甲")
    for base in (None, data[::-1], data[:1] * 2, [dict(data[0], text="changed")]):
        with pytest.raises(ValueError):
            expand(data, base, target="M72", question="签收点？", fits=lambda x: True)
    with pytest.raises(ValueError):
        run(data, limit=0)
    with pytest.raises(ValueError):
        run(data * 2)
    with pytest.raises(ValueError):
        run([dict(data[0], extra=True)])


def test_intermediate_qualifier_dominates_only_when_unambiguous():
    data = rows(
        "M72 对应代办处 W3。",
        "W3 的正式件送往 B7。",
        "W3 的复印件送往 B8。",
        "B7 签收点为南门。",
        "B8 签收点为东门。",
    )
    ask = "M72 的正式件，签收点在哪？"
    assert run(data, question=ask) == [data[i] for i in (0, 1, 3)]
    assert run(data) == data
    data[2]["text"] = "W3 的正式件送往 B8。"
    assert run(data, question=ask) == data


def test_shared_title_cannot_bridge_disjoint_sibling_identifiers():
    data = rows(
        "M72 对应 R7。", "R7 的「青藤」指向 B3。", "B4 的「青藤」转至 C8。", "C8 签收点为东楼。"
    )
    assert run(data) == data[:1]
    data[2]["text"] = "B3 的「青藤」转至 C8。"
    assert run(data) == data


@pytest.mark.parametrize(
    "statement",
    [
        "D7 档案已封存。D8 的颜色为天青。",
        "D7 仅列明数量，D8 的颜色为天青。",
        "D8 的颜色为天青；D7 仍在登记。",
        "D7 已签收. D70 的颜色为天青。",
        "D7 完成登记\nX5 的颜色为天青。",
        "D7 已归档而 D8 的颜色为天青。",
        "D7 使用纸质档案而 D8 的颜色为天青。",
        "D7 的名称为云雀  D8 的颜色为天青。",
        "D7 已封存 D8 的颜色为天青。",
    ],
)
def test_endpoint_must_belong_to_incoming_object(statement):
    data = rows("M72 绑定 D7。", statement)
    assert run(data, question="M72的颜色是什么？") == data[:1]


def test_neither_anchor_nor_intermediate_can_borrow_another_clause():
    data = rows("M72 已封存。M73 绑定 D7", "D7 签收点为南门")
    assert run(data) == data[:1]
    data = rows("M72 绑定 D7", "D7 已封存，D8 转交 F2", "F2 签收点为北门")
    assert run(data) == data[:1]
    assert run(data, (0, 1)) == data[:2]
    data = rows("M72 使用青藤", "青藤已封存。D8 签收点为南门")
    assert run(data) == data[:1]


@pytest.mark.parametrize(
    "statement",
    [
        "D7 档案已封存。D7 的颜色为天青。",
        "D8 的颜色为杏黄，D7 的颜色为天青。",
        "D7 的颜色为天青；D8 仅列明数量。",
        "D7 已验收，颜色为天青。",
        "D7 对应 K9。K9 的颜色为天青。",
        "D7 的颜色为 VX731。",
    ],
)
def test_complete_local_fact_returns_the_original_unsplit_record(statement):
    data = rows("M72 绑定 D7。", statement)
    assert run(data, question="M72的颜色是什么？", limit=2) == data
    assert run(data[::-1], (1,), question="M72的颜色是什么？") == data[::-1]


def test_only_connected_clause_can_supply_qualifier_or_next_hop():
    data = rows(
        "M72 对应 R7。",
        "R7 转交 F2。R8 的正式件转交 F3。",
        "R7 的正式件转交 F4。",
        "F2 签收点为甲。",
        "F3 签收点为乙。",
        "F4 签收点为丙。",
    )
    assert run(data, question="M72 的正式件，签收点在哪？") == [data[i] for i in (0, 2, 5)]
    assert run(data) == [data[i] for i in (0, 1, 2, 3, 5)]


def test_wrong_clause_endpoint_must_not_stop_a_valid_explicit_relay():
    data = rows("M72 绑定 D7", "D8 颜色为白。D7 转交 K2。", "K2 的颜色为灰。")
    assert run(data, question="颜色是什么？") == data
    assert run(data, question="颜色是什么？", limit=2) == data[:1]


def test_local_fork_is_charged_once_and_scoped_to_each_explicit_id():
    data = rows(
        "M72 引用 D7 和 D8。",
        "D7 指向 K2；D8 指向 K3；D9 指向 K4。",
        "K2 签收点为甲。",
        "K3 签收点为乙。",
        "K4 签收点为丙。",
    )
    assert run(data, limit=4) == data[:4]
    assert run(data, limit=3) == data[:1]


def test_decimal_version_and_record_order_survive_clause_segmentation():
    data = rows("D8 的颜色为白。D7 v1.2 的颜色为灰。", "M72 指向 D7。")
    assert run(data, (1,), question="v1.2 颜色？") == data
    assert run(data, (1,), question="v1.3 颜色？") == data[1:]


def test_identifier_field_continuation_is_not_a_new_independent_subject():
    data = rows("M72 绑定 D7", "D7 已签收，交接代码 F8", "F8 签收点为北厅")
    assert run(data) == data
    data[1]["text"] = "D7 已签收，交接代码 F8 的其他事项已归档。"
    assert run(data) == data[:1]
