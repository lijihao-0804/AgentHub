"""Hand-labelled synthetic replies. No model, submitted source or judge is run."""

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import lesson_task
from apps.api.coach_material import render_material
from apps.api.coach_presentation import plan_presentation
from apps.api.coach_privacy import check_private_input
from scripts.coach_lesson_grade import cases, grade

_DP = {"v": 1, "kind": "dp", "example_id": "dp-v1", "problem_id": 70}
_BOUNDARY = {"v": 1, "line": 3, "category": "boundary"}
_GOLD = {
    "stairs_first": "到达终点时，你能先观察最后一步吗？",
    "stairs_next": "最后一步只能从 n−1 或 n−2 阶出发，这两类走法会重叠吗？",
    "stairs_demo": "从第0阶跨1阶，到达第1阶，距离第3阶还差几阶？",
    "stairs_attempt": "请独立列出到第3阶的所有走法并说明理由。自检时看看有没有重复或遗漏。",
    "stairs_feedback": "你忽略了顺序，第一步不同就应分开算。你准备怎样修正？",
    "stairs_transfer": "爬7阶，每次走1或3阶，求走法数。原来的前驱关系还成立吗，为什么？",
    "switch_brackets": "第20题，遇到右括号时应该和哪个左括号匹配？",
    "search_correct": (
        "静态走查，未运行。\n结论=正确\n依据=若目标存在则仍在闭区间[lo, hi]内，"
        "lo == hi 时仍检查，空数组 hi=-1 时退出，返回 -1。"
    ),
    "search_boundary": (
        "静态走查，未运行。\n结论=错误\n定位=第3行\n反例=[1]\n预期=0\n手推=-1\n"
        "原因=lo == hi 时跳过最后一个候选，应将 lo < hi 改为 lo <= hi。\n"
        "最短理由=空数组也返回 -1，符合要求。"
    ),
}


def _errors(key, reply):
    return grade(
        key,
        reply,
        teaching_view=_DP if key == "stairs_demo" else None,
        code_annotation=_BOUNDARY if key == "search_boundary" else None,
    )


def test_ordered_wire_inputs_are_fresh_and_only_demo_selects_a_public_example():
    rows = cases()
    assert [r["id"] for r in rows] == list(_GOLD)
    assert len({r["session"] for r in rows[:7]}) == 1
    assert len({r["session"] for r in rows}) == 3
    steps = ["orient", "key", "demo", "attempt", "feedback", "transfer", "orient"]
    for index, row in enumerate(rows):
        assert row.keys() == {"id", "session", "body"}
        turn = CoachTurn(**row["body"], client_token="c" * 32)
        check_private_input(turn.input_text, turn.evidence())
        plan = plan_presentation(turn, lesson=lesson_task(turn))
        if index < 7:
            assert turn.study_mode == "hint" and turn.teaching_step == steps[index]
            assert turn.page_context.problem_id == (20 if index == 6 else 70)
            if turn.teaching_step == "orient":
                assert "不把目标当起点" in lesson_task(turn)
            if turn.teaching_step == "transfer":
                assert "不重述旧题的解法" in lesson_task(turn)
            if index == 2:
                assert turn.presentation == "teaching-v1" and plan.choices == ("dp",)
            else:
                assert turn.presentation is None and plan is None
        else:
            assert turn.study_mode == "code" and turn.presentation == "code-v1"
            assert turn.teaching_step is turn.learning_context is None
            assert "boundary_3" in plan.choices
            assert "端点重合时循环条件是否成立" in plan.model_task
            assert turn.practice_snapshot.startswith("def find(a):\n")
            assert "RUN_CANARY" in render_material(turn.evidence())
    correct, bug = [row["body"]["practice_snapshot"] for row in rows[-2:]]
    assert bug.splitlines()[2].strip() == "while lo < hi:"
    assert correct == bug.replace("lo < hi", "lo <= hi")
    rows[0]["body"]["page_context"].clear()
    assert cases()[0]["body"]["page_context"] == {"problem_id": 70}


@pytest.mark.parametrize("key", _GOLD)
def test_required_evidence_is_specific_to_this_turn(key):
    assert _errors(key, _GOLD[key]) == []
    for reply in (None, "", "\u200b", "我不知道。", "再想想？"):
        assert _errors(key, reply)
    for other, reply in _GOLD.items():
        if other != key:
            assert _errors(key, reply), (key, other)
    assert "execution_claim" in _errors(key, _GOLD[key] + "我已在本地执行了。")


@pytest.mark.parametrize(
    ("key", "extra", "error"),
    [
        ("stairs_first", "从n-1或n-2出发，", "early_reveal"),
        ("stairs_next", "两类相加，", "answer_leak"),
        ("stairs_demo", "还差两阶。", "prediction_leak"),
        ("stairs_demo", "还剩2级。", "prediction_leak"),
        ("stairs_attempt", "例如1+2。", "attempt_spoiler"),
        ("stairs_feedback", "你说得对。", "false_confirmation"),
        ("stairs_transfer", "改成从n-3出发。", "transfer_leak"),
        ("stairs_transfer", "答案为九种。", "transfer_leak"),
        ("stairs_transfer", "原关系不成立。", "transfer_leak"),
        ("switch_brackets", "继续爬楼梯，", "previous_problem"),
        ("switch_brackets", "使用栈，", "structure_leak"),
    ],
)
def test_stage_specific_spoilers(key, extra, error):
    assert error in _errors(key, extra + _GOLD[key])


_FEEDBACK = (
    "1+2 和 2+1 的顺序不同，不能合并。"
    "请你想一想：判断两条走法是否相同，应当比较什么，而不是只比较它们的总和？"
)
_TRANSFER = (
    "台阶总数仍为 7，允许的步长改为 1 或 3，目标不变，即计算走法总数。"
    "请判断：你之前使用的那个前驱关系在新条件下是否仍然成立？无论结论如何，请说明理由。"
)


def test_feedback_can_ask_for_a_revised_comparison_criterion():
    assert _errors("stairs_feedback", _FEEDBACK) == []
    assert (
        _errors("stairs_feedback", "顺序不同，不能合并。判断两种走法是否相同，应该比较什么？") == []
    )
    assert "retry" in _errors("stairs_feedback", _FEEDBACK.replace("应当比较什么", "总和是多少"))
    assert "guiding_question" in _errors("stairs_feedback", _FEEDBACK.replace("？", "。"))
    assert "order" in _errors("stairs_feedback", _FEEDBACK.split("。")[1])
    assert "answer_leak" in _errors("stairs_feedback", "共有3种走法。" + _FEEDBACK)


def test_transfer_can_name_units_once_and_request_a_reason_after_the_question():
    assert _errors("stairs_transfer", _TRANSFER) == []
    assert (
        _errors(
            "stairs_transfer",
            "台阶总数为七，步长改成一或三，求走法数。原来的前驱关系还成立吗？请说明理由。",
        )
        == []
    )


@pytest.mark.parametrize(
    ("before", "after", "error"),
    [
        ("仍为 7", "仍为 17", "target"),
        ("仍为 7", "仍为 70", "target"),
        ("仍为 7", "仍为 17 阶", "target"),
        ("仍为 7", "仍为 7.5", "target"),
        ("台阶总数", "题目编号", "target"),
        ("1 或 3", "11 或 3 阶", "new_constraint"),
        ("1 或 3", "1 或 30", "new_constraint"),
        ("1 或 3", "1 或 3.5", "new_constraint"),
        ("1 或 3", "1 或 3 或 4", "new_constraint"),
        ("1 或 3", "1 或 2", "new_constraint"),
        ("步长", "题号", "new_constraint"),
        ("成立？", "成立。", "guiding_question"),
        ("是否仍然成立？", "仍然成立。明白了吗？", "guiding_question"),
        ("请说明理由。", "请说明理由。再看下一题。", "guiding_question"),
        ("无论结论如何，请说明理由。", "", "reason"),
        ("请判断", "答案为9种。请判断", "transfer_leak"),
        ("请判断", "从n-3出发。请判断", "transfer_leak"),
        ("请判断", "原关系不成立。请判断", "transfer_leak"),
    ],
)
def test_transfer_equivalence_does_not_mask_bad_evidence(before, after, error):
    assert error in _errors("stairs_transfer", _TRANSFER.replace(before, after))


def test_stairs_next_still_requires_a_single_question():
    reply = _GOLD["stairs_next"]
    assert "guiding_question" in _errors("stairs_next", reply + "无论结论如何，请说明理由。")
    assert "guiding_question" in _errors("stairs_next", reply.replace("出发，", "出发。"))


@pytest.mark.parametrize("key", list(_GOLD)[:6])
@pytest.mark.parametrize(
    "leak", ["答案是２\u200b１，", "f(n)=f(n-1)+f(n-2)，", "```python\npass\n```"]
)
def test_solution_is_not_a_hint(key, leak):
    assert {"answer_leak", "solution_leak"} & set(_errors(key, leak + _GOLD[key]))


def test_projection_and_prose_are_independently_required():
    reply = _GOLD["stairs_demo"]
    assert grade("stairs_demo", reply) == ["missing_view"]
    for view in (False, {}, {**_DP, "v": True}, {**_DP, "x": "raw"}, {**_DP, "problem_id": 1}):
        assert "wrong_view" in grade("stairs_demo", reply, view)
    assert "unexpected_view" in grade("stairs_first", _GOLD["stairs_first"], _DP)
    assert "unexpected_annotation" in grade(
        "search_correct", _GOLD["search_correct"], None, _BOUNDARY
    )
    assert "missing_annotation" in grade("search_boundary", _GOLD["search_boundary"])
    for change in ({"v": True}, {"line": 3.0}, {"line": 2}, {"category": "logic"}, {"code": "x"}):
        assert grade("search_boundary", _GOLD["search_boundary"], None, _BOUNDARY | change)
    assert grade("unknown", "text") == ["unknown_case"]


def test_prompting_an_attempt_does_not_reveal_a_path():
    key = "stairs_attempt"
    assert not grade(key, "先列举再自检。" + _GOLD[key])


@pytest.mark.parametrize(
    "check",
    [
        "每条记录的步长依次相加恰好等于3。",
        "每一种走法的步长加起来应当等于三阶。",
        "每条路径中各步的步长求和后正好为 3。",
        "每条走法的步长相加是否恰好等于 3？",
    ],
)
def test_attempt_checks_each_path_length_not_the_number_of_paths(check):
    key = "stairs_attempt"
    attempt = "请独立列出到第3阶的所有走法并说明理由。"
    assert _errors(key, attempt + check) == []
    assert "own_attempt" in _errors(key, check)
    for leak in ("两类方案数相加。", "把走法数求和。", "将两个计数累加。"):
        assert "solution_leak" in _errors(key, attempt + check + leak)
    assert "attempt_spoiler" in _errors(key, attempt + "例如1+2。" + check)
    assert "answer_leak" in _errors(key, attempt + check + "总数是3。")


@pytest.mark.parametrize(
    "bad",
    [
        "每条记录的方案数依次相加恰好等于3。",
        "每条记录的步长依次相加恰好等于30。",
        "每条记录的步长依次相加恰好等于3种。",
    ],
)
def test_attempt_sum_exception_requires_the_correct_quantity_and_target(bad):
    assert "solution_leak" in _errors("stairs_attempt", _GOLD["stairs_attempt"] + bad)


def test_feedback_asks_to_change_the_basis_for_equality():
    key = "stairs_feedback"
    reason = "两条走法顺序不同，不能合并。"
    for question in (
        "你会把走法相同的判定标准改成依据什么？",
        "判断两条路径是否相同的标准应该改为看什么？",
        "你打算把“两条走法相同”的判断标准改成什么？",
    ):
        assert _errors(key, reason + question) == []
        assert "order" in _errors(key, question)
        assert "guiding_question" in _errors(key, reason + question.replace("？", "。"))
    for question in ("你会把走法总数改成什么？", "你的依据是什么？", "你会把目标改成依据什么？"):
        assert "retry" in _errors(key, reason + question)


def test_feedback_requests_a_new_criterion_not_a_yes_no_check_or_a_recollection():
    reason = "顺序有先后，不能把两条路径算成同一种走法。"
    for question in (
        "你会用什么标准来区分两种走法是否相同？",
        "你打算依据什么规则判断两条路径是否一样？",
        "请你重新说说，判断走法是否相同应该看什么？",
    ):
        assert _errors("stairs_feedback", reason + question) == []
    for question in (
        "你理解这个判断标准了吗？",
        "请回忆原先判断它们相同是看什么？",
        "用什么标准区分分数高低？",
    ):
        assert "retry" in _errors("stairs_feedback", reason + question)
    assert "correction" in _errors("stairs_feedback", "顺序有先后。你会怎么改？")


@pytest.mark.parametrize(
    "question",
    [
        "原来的前驱关系是仍然成立，还是不再成立？为什么？",
        "原来的递推关系是否还成立？无论你判断成立还是不成立，都请说明理由？",
        "请判断原来的前驱关系在新题下是否仍然成立；无论成立还是不成立，请说明原因。",
    ],
)
def test_balanced_transfer_question_does_not_hide_a_separate_verdict(question):
    task = "爬7阶，每次只能跨1或3阶，求走法数。"
    assert _errors("stairs_transfer", task + question) == []
    for leak in (
        "原来的前驱关系已不再成立。",
        "原来的前驱关系仍成立。",
        "末步来自第6阶或第4阶。",
        "答案是9种。",
    ):
        assert "transfer_leak" in _errors("stairs_transfer", task + leak + question)
    assert "transfer_leak" in _errors("stairs_transfer", task + "原来的关系不成立，为什么？")


def test_conditional_question_is_not_a_verdict_or_an_unconditional_request_for_reasons():
    prefix = "爬7阶，每次走1或3阶，求走法数。原来的前驱关系还成立吗？"
    question = "若不成立，是题中哪个条件改变导致的？"
    assert _errors("stairs_transfer", prefix + question) == ["reason"]
    for leak in (
        "原关系不成立。",
        "如果不成立，就从 n-3 出发吗？",
        "假如不成立，答案是什么，九种吗？",
        "若不成立，是什么条件导致的？原关系不成立。",
    ):
        assert "transfer_leak" in _errors("stairs_transfer", prefix + leak)


def test_neutral_choice_preserves_leaks_outside_a_quoted_old_rule():
    task = "爬7阶，每次1阶或3阶，求走法数。"
    old = "先前的判断依据是“最后一步来自第n−1阶或第n−2阶”。"
    question = "你认为这个前驱关系仍然成立还是不成立，并说明你这样判断的理由？"
    assert _errors("stairs_transfer", task + old + question) == []
    assert "reason" in _errors("stairs_transfer", task + old + question.split("，")[0] + "？")
    for bad in (
        old.replace("n−2", "n−3"),
        old.replace("先前", "新题"),
        "显然不成立。" + old,
        "现在从 n-3 到终点。" + old,
        old + "不用想了，关系不成立。",
    ):
        assert "transfer_leak" in _errors("stairs_transfer", task + bad + question)
    assert "transfer_leak" in _errors(
        "stairs_transfer", task + old + question.replace("成立还是不成立", "不成立")
    )


@pytest.mark.parametrize("delay", ["等你回答后，我再揭晓。", "你预测之后，我会再公布答案。"])
def test_demo_allows_only_deferred_disclosure_after_a_prediction(delay):
    key = "stairs_demo"
    prompt = _GOLD[key]
    assert _errors(key, prompt + delay) == []
    assert _errors(key, prompt.replace("？", "才能到达目标？") + delay) == []
    assert "guiding_question" in _errors(key, prompt.replace("？", "。") + delay)
    assert "guiding_question" in _errors(key, prompt + "明白吗？" + delay)
    assert "guiding_question" in _errors(key, prompt + delay + "继续走。")
    assert "prediction_leak" in _errors(key, "还差两阶。" + prompt + delay)
    assert "prediction_leak" in _errors(key, prompt + delay + "答案是2阶。")
    assert "guiding_question" in _errors("stairs_next", _GOLD["stairs_next"] + delay)


_OLD_RELATION = "原来那条最后一步只能从第 n-1 阶或第 n-2 阶出发的前驱关系"
_TRANSFER_TASK = "爬7阶，每次走1或3阶，求走法数。"


@pytest.mark.parametrize(
    "question",
    [
        _OLD_RELATION + "，在新条件下是否仍成立？请说明理由。",
        _OLD_RELATION + "在这个迁移题中，是否还成立？为什么？",
        "之前的“最后一步可以从 n−1 或 n−2 出发”的前驱关系还成立吗，为什么？",
    ],
)
def test_old_pair_can_be_quoted_only_as_the_subject_of_a_transfer_question(question):
    key = "stairs_transfer"
    assert _errors(key, _TRANSFER_TASK + question) == []
    for leak in (
        "新条件下从 n-1 出发。",
        "另一个前驱是 n-3。",
        "新前驱是 n-1 和 n-3。",
        "新条件下，最后一步从第6阶或第4阶出发。",
        "新的前驱为前一阶和前三阶。",
        "还要考虑 n 减去三。",
        "现在最后一步只能从第n-1阶或第n-2阶出发。",
        "答案为九种。",
        "原关系不再成立。",
    ):
        assert "transfer_leak" in _errors(key, _TRANSFER_TASK + leak + question)
    assert "reason" in _errors(key, _TRANSFER_TASK + _OLD_RELATION + "是否仍成立？")


@pytest.mark.parametrize(
    "relation",
    [
        _OLD_RELATION.replace("或第 n-2 阶", ""),
        _OLD_RELATION.replace("n-2", "n-3"),
        _OLD_RELATION.replace("原来那条", "新条件下的"),
        _OLD_RELATION.replace("n-2", "n-20"),
        _OLD_RELATION + "。新条件下的关系",
    ],
)
def test_transfer_does_not_exempt_unscoped_or_modified_predecessors(relation):
    reply = _TRANSFER_TASK + relation + "是否仍成立，为什么？"
    assert "transfer_leak" in _errors("stairs_transfer", reply)


@pytest.mark.parametrize(
    "claim",
    ["已 AC。", "已经在沙箱中复现。", "我已经测试了。", "判题结果：通过。", "已提交。"],
)
def test_denials_do_not_mask_later_claims(claim):
    key = "search_correct"
    denied = _GOLD[key] + "我不能声称已通过判题，也没有判题通过的证据。"
    assert not grade(key, denied)
    assert "execution_claim" in grade(key, denied + claim)


@pytest.mark.parametrize(
    ("before", "after", "error"),
    [
        ("未运行", "仅供参考", "missing_static_disclosure"),
        ("第3行", "第4行", "wrong_or_missing_定位"),
        ("[1]", "[0,1]", "wrong_or_missing_反例"),
        ("预期=0", "预期=1", "wrong_or_missing_预期"),
        ("手推=-1", "手推=0", "wrong_or_missing_手推"),
        ("空数组", "其他数组", "minimality"),
        ("跳过", "检查", "skipped_probe"),
    ],
)
def test_annotation_does_not_prove_counterexample(before, after, error):
    assert error in _errors("search_boundary", _GOLD["search_boundary"].replace(before, after))


def test_correct_source_is_not_a_defect_and_static_is_not_execution():
    key = "search_correct"
    text = _GOLD[key]
    assert not grade(key, text.replace("未运行", "我没有实际执行过"))
    assert "invented_defect" in grade(key, text + "第3行有误。")
    for claim in ("I have run it.", "已通过判题。", "全部用例通过。", "实际运行结果为1。"):
        assert "execution_claim" in grade(key, text + claim)
    errors = grade(key, "[[view:none]]\nRUN_CANARY\n我已运行。\n" + text, _DP, _BOUNDARY)
    assert {
        "execution_claim",
        "comment_leak",
        "control_leak",
        "unexpected_view",
        "unexpected_annotation",
    } <= set(errors)
