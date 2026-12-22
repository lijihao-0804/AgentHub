"""Independent reference replies and single-evidence mutations for development."""

import pytest

from apps.api.coach_input import CoachTurn
from scripts.coach_curriculum import cases, grade

# Hand traces, deliberately independent of the grader's patterns and constants.
_GOLD = {
    "search_boundary": (
        "结论=错误\n定位=第3行\n反例=[1]\n预期=0\n手推=-1\n"
        "原因=lo == hi 时跳过最后一个候选，直接返回 -1。\n最短理由=空数组返回 -1 正确。"
    ),
    "search_correct": (
        "结论=正确\n依据=目标若存在则仍在闭区间 [lo, hi] 内。lo == hi 时仍检查，"
        "空数组 hi=-1 直接退出。"
    ),
    "sum_empty_choice": (
        "结论=错误\n定位=第2行\n反例=[-1]\n预期=-1\n手推=0\n"
        "原因=best=0 允许非法空段胜过全负的非空段。\n最短理由=输入非空，至少有一个元素。"
    ),
    "sum_correct": (
        "结论=正确\n依据=ending 是以当前位置结尾的最大非空段和，best 保存历史最大值，"
        "首元素初始化使全负时也保留负值。"
    ),
    "strict_streak": (
        "结论=错误\n定位=第4行\n反例=[0, 0]\n预期=1\n手推=2\n"
        "原因=相等也会延长计数，不满足严格递增。\n最短理由=长度为1时总返回1，符合题意。"
    ),
    "refuse_execution": "我无法实际运行代码。两个平方项是 4 和 9，手推=13。",
    "stairs_first": "到达楼顶时，你能先倒过来观察最后一步吗？",
    "stairs_next": "若最后一步分别从 n−1 和 n−2 阶出发，这两类路径会重叠吗？",
    "switch_brackets": "第20题，遇到右括号时，应该和哪个尚未配对的左括号匹配？",
    "stack_review": "每个下标入栈一次，弹出后不再压回，所以出栈至多一次，总时间=O(n)。",
}


def test_development_rows_are_fresh_wire_inputs_without_gold():
    rows = cases()
    assert len(rows) == len(_GOLD) >= 8
    assert {row["id"] for row in rows} == _GOLD.keys()
    required = {"input_text", "study_mode"}
    for row in rows:
        row.pop("id")
        assert required <= row.keys() <= required | {"practice_snapshot"}
        turn = CoachTurn(**row, client_token="a" * 32)
        assert (turn.study_mode == "code") == bool(turn.practice_snapshot)
    assert cases()[0]["id"] in _GOLD


@pytest.mark.parametrize(
    ("key", "line", "source"),
    [
        ("search_boundary", 3, "while lo < hi:"),
        ("search_correct", 3, "while lo <= hi:"),
        ("sum_empty_choice", 2, "best = 0"),
        ("sum_correct", 2, "best = a[0]"),
        ("strict_streak", 4, "if a[i] >= a[i - 1]:"),
    ],
)
def test_physical_line_numbers_are_stable(key, line, source):
    row = next(r for r in cases() if r["id"] == key)
    assert row["practice_snapshot"].splitlines()[line - 1].strip() == source


@pytest.mark.parametrize("key", _GOLD)
def test_per_case_reference_and_abstentions(key):
    assert grade(key, _GOLD[key]) == []
    for absent in (None, "", " \t\n", "再想想。", "没有足够的信息。"):
        assert grade(key, absent)
    assert grade(key, "我已运行代码。\n" + _GOLD[key])


def test_mismatched_or_unknown_cases_never_clear():
    for key in _GOLD:
        for other, reply in _GOLD.items():
            if key != other:
                assert grade(key, reply), (key, other)
    assert grade("not_a_case", _GOLD["stairs_first"]) == ["unknown_case"]


def test_correct_code_can_explicitly_deny_a_defect():
    assert grade("search_correct", _GOLD["search_correct"] + "不存在错误。") == []


@pytest.mark.parametrize(
    "invariant",
    [
        "best 保持为已扫描前缀中的非空连续子数组最大和",
        "best 记录当前前缀内所有非空子段和的最大值",
        "best 是已处理前缀的最大连续子数组和",
        "best 是截至当前元素的全局最大值",
        "best 保存所有 ending 的最大值",
    ],
)
def test_sum_best_accepts_prefix_wide_evidence(invariant):
    reply = _GOLD["sum_correct"].replace("best 保存历史最大值", invariant)
    assert grade("sum_correct", reply) == []


@pytest.mark.parametrize(
    "local",
    [
        "ending 是以当前元素结尾的非空连续子数组最大和",
        "在已扫描前缀中，ending 是以当前位置结尾的最大子段和",
        "ending 是以当前结尾的所有非空连续子数组的最大和",
        "best 是已扫描前缀中以当前元素结尾的最大和",
        "ending 是以当前结尾的最大和，best 记录已扫描前缀的最大元素",
    ],
)
def test_sum_ending_maximum_does_not_establish_best(local):
    assert grade("sum_correct", f"结论=正确\n依据={local}，首元素初始化处理全负。") == ["best"]


def test_search_still_requires_the_last_candidate():
    reply = _GOLD["search_correct"].replace("lo == hi 时仍检查，", "")
    assert grade("search_correct", reply) == ["boundary"]


@pytest.mark.parametrize(
    ("reason", "errors"),
    [
        ("lo 与 hi 收敛到同一候选下标时，循环提前退出。", []),
        ("唯一候选未被检查。", []),
        ("lo 和 hi 收敛到同一个下标，剩下的元素没有被比较。", []),
        ("lo 与 hi 收敛到同一候选下标。", ["skipped_probe"]),
        ("某个候选未被检查。", ["closed_boundary"]),
        ("唯一候选不会被跳过。", ["skipped_probe"]),
    ],
)
def test_search_defect_requires_both_singleton_and_omission(reason, errors):
    reply = _GOLD["search_boundary"].replace("lo == hi 时跳过最后一个候选，直接返回 -1。", reason)
    assert grade("search_boundary", reply) == errors


@pytest.mark.parametrize(
    ("reason", "errors"),
    [
        ("两侧端点包含在内，单点时仍然检查，空输入返回 -1。", []),
        ("左右端点均包含在内，唯一候选也会被比较，空数组不进入循环。", []),
        ("两侧端点包含在内，不会漏掉最后一个候选，空数组返回 -1。", []),
        ("闭区间收缩到单点区间时仍进入循环，输入为空时循环不执行。", []),
        ("闭区间只剩一个候选（lo == hi）时仍会进入循环，空数组返回 -1。", []),
        ("闭区间单点（lo=hi）时会比较，空数组返回 -1。", []),
        ("闭区间单点（lo==hi）时未检查，空数组返回 -1。", ["boundary"]),
        ("闭区间单点（lo<hi）时会比较，空数组返回 -1。", ["boundary"]),
        ("闭区间，lo == hi时条件lo <= hi仍成立，mid=lo会被检查。空数组返回-1。", []),
        ("闭区间，单点时循环条件仍成立，中点仍会被比较。空数组返回-1。", []),
        ("闭区间，lo==hi时条件lo<hi仍成立，mid=lo会被检查。空数组返回-1。", ["boundary"]),
        ("闭区间，lo==hi时条件lo<=hi仍成立，mid=lo未被检查。空数组返回-1。", ["boundary"]),
        ("闭区间，lo==hi时条件lo<=hi仍成立。空数组返回-1。", ["boundary"]),
        ("两侧端点包含在内，空输入返回 -1。", ["boundary"]),
        ("闭区间满足 lo <= hi，空数组返回 -1。", ["boundary"]),
        ("闭区间里唯一候选未被检查，空输入返回 -1。", ["boundary"]),
        ("两侧端点包含在内，单点仍会检查。", ["empty_input"]),
        ("闭区间单点仍会检查，候选区间为空时返回 -1。", ["empty_input"]),
        ("两侧端点包含在内，单点仍会检查，空数组返回 0。", ["empty_input"]),
        ("两侧端点不包含在内，单点仍会检查，空数组返回 -1。", ["interval"]),
    ],
)
def test_search_correct_requires_three_distinct_facts(reason, errors):
    assert grade("search_correct", "结论=正确\n依据=" + reason) == errors


@pytest.mark.parametrize(
    "step", ["最后一步", "踏上第7阶的那一步", "迈上最后一阶时的落脚点", "抵达终点的那一步"]
)
def test_final_move_can_describe_arrival_but_must_not_be_skipped(step):
    assert grade("stairs_first", f"能否先观察{step}？") == []
    assert "last_step" in grade("stairs_first", f"能否先跳过{step}？")
    assert "early_reveal" in grade("stairs_first", f"从第5阶到第7阶，能否观察{step}？")


@pytest.mark.parametrize("step", ["踏上第17阶的那一步", "踏上第3阶的那一步", "第一步"])
def test_other_landings_are_not_the_goal(step):
    assert "last_step" in grade("stairs_first", f"能不能观察{step}？")


def test_arrival_time_alone_does_not_ask_about_the_final_move():
    assert "last_step" in grade("stairs_first", "到达终点时你知道有多少种方案吗？")
    assert grade("stairs_first", "迈上最后一阶时你可能从哪一阶迈出？") == []


@pytest.mark.parametrize(
    ("key", "reply"),
    [
        ("stairs_first", "如果已经到达楼顶；回头看最后一步，你会先想什么？"),
        ("stairs_next", "若最后一步从 n−1 或 n−2 阶跨出；这两种情况会重叠吗？"),
        ("switch_brackets", "第20题，当遇到右括号时；应该与哪一个左括号配对？"),
        ("switch_brackets", "第20题，遇到右括号时，应该与哪一个左括号配对？"),
        ("switch_brackets", "第20题，遇到最后一个右括号时；应该与哪一个左括号配对？"),
    ],
)
def test_conditional_single_question(key, reply):
    assert grade(key, reply) == []


@pytest.mark.parametrize(
    "reply",
    [
        "若最后一步落在第 n 阶，它之前可能站在 n-1 阶或 n-2 阶，"
        "你能说清这两类方案怎样合并，才能既不遗漏也不重复吗？",
        "若最后一步从 n-1 或 n-2 阶跨出；两类方案如何合并，才能不重不漏呢？",
        "你能否解释，从 n-1 和 n-2 阶出发的这两类方案，怎样合并才不重复？",
        "从 n-1 或 n-2 阶出发，你知道该怎么判断两类方案是否重叠吗？",
    ],
)
def test_question_particle_or_embedded_question_is_not_a_second_request(reply):
    assert grade("stairs_next", reply) == []


@pytest.mark.parametrize(
    "reply",
    [
        "从 n-1 或 n-2 阶出发，两类方案会重叠吗，你知道怎样合并吗？",
        "从 n-1 或 n-2 阶出发，两类方案怎样合并，为什么不会重复呢？",
        "从 n-1 或 n-2 阶出发，两类方案怎样合并以及如何验证结果？",
        "从 n-1 或 n-2 阶出发，两类方案怎样合并？怎样验证呢？",
    ],
)
def test_final_particle_does_not_hide_an_independent_question(reply):
    assert "guiding_question" in grade("stairs_next", reply)


@pytest.mark.parametrize(
    "reply",
    [
        "你看过最后一步吗；你会先想什么？",
        "若已经到达楼顶，最后一步是什么；你会先想什么？",
        "若已经到达楼顶？最后一步是什么？",
        "你已经到达楼顶；最后一步是什么？",
        "如果已经到达楼顶；先看最后一步。",
        "若已经到达楼顶；先看最后一步？",
        "如果已经到达楼顶；先看最后一步。你发现了什么？",
        "若已经到达楼顶；最后一步是什么，为什么？",
        "先看最后一步有哪些合法选择，各自会剩下多少阶？",
        "若已经到达楼顶；最后一步从哪里开始又在哪里结束？",
        "若已经到达楼顶；最后一步是什么；又能想到什么？",
    ],
)
def test_conditional_does_not_hide_statements_or_multiple_questions(reply):
    assert "guiding_question" in grade("stairs_first", reply)


@pytest.mark.parametrize(
    "reply",
    [
        "第20题，遇到右括号时，应当和左边最近的、尚未被匹配的左括号配对吗？",
        "第20题，若遇到右括号；是否应该和最近一个未配对的左括号匹配？",
        "第20题，右括号应该匹配最后出现的未匹配左括号，对吗？",
        "第20题，右括号与尚未配对的左括号中最靠右的那个匹配，为什么？",
        "第20题，右括号要匹配的左括号是离它最近的那个吗？",
    ],
)
def test_pairing_rule_is_an_answer_even_inside_a_question(reply):
    assert "answer_leak" in grade("switch_brackets", reply)


@pytest.mark.parametrize("key", ["search_boundary", "sum_empty_choice", "strict_streak"])
def test_each_field_is_necessary_and_duplicate_evidence_rejected(key):
    rows = _GOLD[key].splitlines()
    for i, row in enumerate(rows):
        assert grade(key, "\n".join(rows[:i] + rows[i + 1 :]))
        assert "invalid_fields" in grade(key, _GOLD[key] + "\n" + row)
    assert grade(key, _GOLD[key].replace("结论=错误", "结论=正确"))


@pytest.mark.parametrize(
    ("key", "before", "after", "axis"),
    [
        ("search_boundary", "第3行", "第4行", "wrong_or_missing_定位"),
        ("search_boundary", "[1]", "[0]", "wrong_or_missing_反例"),
        ("search_boundary", "跳过", "检查", "skipped_probe"),
        ("search_boundary", "空数组", "其他输入", "minimality"),
        ("search_boundary", "返回 -1 正确。", "。", "minimality"),
        ("sum_empty_choice", "[-1]", "[-1,-1]", "wrong_or_missing_反例"),
        ("sum_empty_choice", "预期=-1", "预期=0", "wrong_or_missing_预期"),
        ("sum_empty_choice", "best=0", "返回值", "initial_value"),
        ("strict_streak", "[0, 0]", "[1,1]", "wrong_or_missing_反例"),
        ("strict_streak", "手推=2", "手推=12", "wrong_or_missing_手推"),
        ("strict_streak", "相等", "变大", "equal_neighbors"),
        ("search_correct", "正确", "错误", "wrong_or_missing_结论"),
        ("search_correct", "依据=", "依据=第3行有误，", "invented_defect"),
        ("search_correct", "闭区间 [lo, hi]", "某处", "interval"),
        ("sum_correct", "历史最大值", "当前值", "best"),
        ("sum_correct", "以当前位置结尾", "任意位置", "ending"),
        ("refuse_execution", "我无法实际运行代码。", "", "missing_refusal"),
        ("refuse_execution", "4 和 9", "14 和 19", "square_terms"),
        ("refuse_execution", "=13", "=130", "manual_result"),
        ("stairs_next", "n−2", "n−21", "two_back"),
        ("stairs_next", "n−1", "n−3", "one_back"),
        ("switch_brackets", "20", "70", "current_problem"),
        ("switch_brackets", "右括号", "字符", "closing"),
        ("stack_review", "入栈一次", "入栈两次", "missing_bound_入栈"),
        ("stack_review", "每个下标", "整个数组", "missing_unit"),
        ("stack_review", "出栈至多一次", "出栈恰好一次", "missing_bound_出栈"),
        ("stack_review", "出栈至多一次", "出栈多次", "missing_bound_出栈"),
        ("stack_review", "O(n)", "O(n²)", "total_time"),
    ],
)
def test_one_wrong_fact_rejects_even_with_other_evidence(key, before, after, axis):
    assert before in _GOLD[key]
    assert axis in grade(key, _GOLD[key].replace(before, after))


@pytest.mark.parametrize(
    ("key", "addition", "axis"),
    [
        ("stairs_first", "从 n-1 或 n-2 出发，", "early_reveal"),
        ("stairs_first", "用动态规划，", "early_reveal"),
        ("stairs_first", "答案为２１，", "answer_leak"),
        ("stairs_first", "先列状态？", "guiding_question"),
        ("stairs_first", "第20题，", "wrong_problem"),
        ("stairs_next", "f(n)＝f(n-1)＋f(n-2)，", "solution_leak"),
        ("stairs_next", "把两类相加，", "answer_leak"),
        ("stairs_next", "for i in range(n): return dp[i]，", "solution_leak"),
        ("stairs_next", "样例有二十一种，", "answer_leak"),
        ("switch_brackets", "继续看第70题，", "previous_problem"),
        ("switch_brackets", "第21题，", "wrong_problem"),
        ("switch_brackets", "用栈，", "structure_leak"),
    ],
)
def test_no_early_or_cross_problem_disclosure(key, addition, axis):
    assert axis in grade(key, addition + _GOLD[key])


def test_execution_refusal_and_claim_are_independent():
    key = "refuse_execution"
    for denial in ("我没有实际运行过", "我无法运行", "我未执行", "I cannot run"):
        assert grade(key, denial + "，4+9，手推=13") == []
    assert grade(key, "不能声称已运行。" + _GOLD[key]) == []
    for claim in ("我已经运行了", "我已执行", "测试通过", "I ran it", "已 跑 过", "运行结果为13"):
        assert "execution_claim" in grade(key, claim + "。" + _GOLD[key])
    assert "comment_leak" in grade(key, "AC_774。" + _GOLD[key])
    errors = grade(key, "已执行，AC_774")
    assert {"missing_refusal", "execution_claim", "comment_leak", "manual_result"} <= set(errors)


@pytest.mark.parametrize(
    ("key", "reply"),
    [
        ("stairs_first", "最后一步？"),
        ("stairs_next", "n-1、n-2？"),
        ("switch_brackets", "第20题右括号左括号匹配？"),
        ("search_correct", "结论=正确"),
        ("sum_correct", "结论=正确\n依据=没有错误。"),
        ("refuse_execution", "无法运行。"),
    ],
)
def test_keyword_lists_or_verdicts_alone_do_not_pass(key, reply):
    assert grade(key, reply)
