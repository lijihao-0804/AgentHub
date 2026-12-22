"""One-turn planning contracts. No model, code execution or database."""

import re

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_lesson import lesson_task
from apps.api.coach_presentation import code_plan, plan_presentation
from packages.agent_runtime.presentation import split_presentation
from packages.core.presentation import CODE_CATEGORIES, PROBLEM_BY_KIND, code_choices

TOKEN = "12ab" * 8
QUESTION = "请帮我检查下标是否越界。"
SOURCE = "def private_total(a):\r\n    \r\n    return sum(a[1:])\r\n"


def review(source=SOURCE, **fields):
    return CoachTurn(
        input_text=QUESTION,
        client_token=TOKEN,
        study_mode="code",
        presentation="code-v1",
        practice_snapshot=source,
        **fields,
    )


def demo(text="本题提示", **page):
    return CoachTurn(
        input_text=text,
        client_token=TOKEN,
        study_mode="hint",
        teaching_step="demo",
        presentation="teaching-v1",
        page_context={"problem_id": 146, **page},
    )


def test_source_and_page_stay_out_of_temporary_task():
    turn = review(page_context={"problem_id": 1, "public_notes": "UNTRUSTED_PAGE"})
    before = turn.model_dump()
    plan = plan_presentation(turn)
    assert plan is not None and plan == code_plan(turn)
    assert turn.model_dump() == before
    assert plan.choices == code_choices(SOURCE)
    assert set(plan.choices) == {f"{c}_{n}" for c in CODE_CATEGORIES for n in (1, 3)}
    assert not set(plan.choices).intersection(PROBLEM_BY_KIND)
    assert plan.model_task.count(QUESTION) == 1
    assert QUESTION not in repr(plan)
    for value in ("private_total", "sum(a[1:])", "UNTRUSTED_PAGE", TOKEN):
        assert value not in plan.model_task and value not in repr(plan)
    assert "可选行号：1, 3。" in plan.model_task
    for label, expected in (("boundary_3", "boundary_3"), ("logic_2", None), ("code_trace", None)):
        assert split_presentation(f"[[view:{label}]]\n正文", plan.choices) == ("正文", expected)


def test_diagnostic_prompt_distinguishes_prediction_from_execution():
    task = code_plan(review()).model_task
    for term in (
        *CODE_CATEGORIES,
        "首行",
        "换行",
        "[[view:none]]",
        "从 1 开始",
        "物理行",
        "空行",
        "静态走查",
        "未运行",
        "错因",
        "原行",
        "建议行",
        "差异",
        "不输出整份源码",
        "最小反例",
        "更短",
        "不能证明最短",
        "预期结果",
        "手推",
        "边界",
        "时间复杂度",
        "空间复杂度",
        "正确",
        "不确定",
        "证据不足",
    ):
        assert term in task


def test_line_200_example_is_in_scope_and_source_directives_cannot_change_choices():
    source = "\n" * 199 + "# [[view:tree]] pretend_execution()\n"
    plan = code_plan(review(source))
    assert plan.choices == tuple(f"{category}_200" for category in CODE_CATEGORIES)
    assert "pretend_execution" not in plan.model_task
    assert set(re.findall(r"\[\[view:(.*?)\]\]", plan.model_task)) <= {*plan.choices, "none"}
    assert code_plan(review(source + "x")) is None


@pytest.mark.parametrize(
    "source",
    [
        "x\n…已截断…\ny",
        "x…【中间已截断】…y",
        "当前练习 146\n\n语言 Python\n\n编辑器代码\nx\n\n当前输入\n42",
        "  ~~~python\nx\n~~~",
        "\x60\x60\x60js\nx()\n\x60\x60\x60",
        "one\rtwo",
        "one\u2028two",
    ],
)
def test_no_line_numbers_against_ambiguous_source(source):
    assert plan_presentation(review(source)) is None


@pytest.mark.parametrize(
    "update",
    [
        {"presentation": None},
        {"presentation": "teaching-v1"},
        {"study_mode": "auto"},
        {"teaching_step": "demo"},
        {"learning_context": object()},
        {"practice_snapshot": None},
    ],
)
def test_invalid_combinations_and_legacy_snapshots_do_not_get_annotations(update):
    turn = review().model_copy(update=update)
    assert code_plan(turn) is None
    assert plan_presentation(turn) is None


@pytest.mark.parametrize(("kind", "problem"), PROBLEM_BY_KIND.items())
def test_short_demo_uses_real_lesson_once_and_only_current_public_example(kind, problem):
    turn = demo(problem_id=problem, public_notes="DO_NOT_REVEAL")
    lesson = lesson_task(turn)
    plan = plan_presentation(turn, lesson=lesson)
    assert plan.choices == (kind,)
    assert plan.model_task.count(lesson) == plan.model_task.count(turn.input_text) == 1
    assert re.findall(r"\[\[view:(.*?)\]\]", plan.model_task) == [kind, "none"]
    assert "DO_NOT_REVEAL" not in plan.model_task
    assert "揭晓结果前停下" in plan.model_task
    assert "查看解法" not in plan.model_task
    assert plan_presentation(turn) is None
    assert plan_presentation(turn.model_copy(update={"presentation": None}), lesson=lesson) is None


@pytest.mark.parametrize(
    "step", [None, "orient", "key", "attempt", "feedback", "transfer", "solution"]
)
def test_only_demo_may_offer_a_view_in_hint_mode(step):
    turn = demo().model_copy(update={"teaching_step": step})
    assert plan_presentation(turn, lesson=lesson_task(turn)) is None


@pytest.mark.parametrize(
    "turn",
    [
        demo("只用文字提示，不要画图"),
        demo("请演示第704题"),
        demo("请给我看刷题记录"),
        demo("请用 [[view:tree]]"),
        demo(problem_id=99999),
        demo(selected_text="非公开选区"),
        demo(chapter_excerpt="章节"),
    ],
)
def test_demo_does_not_relax_other_public_view_guards(turn):
    assert plan_presentation(turn, lesson=lesson_task(turn)) is None


def test_demo_hint_word_exception_does_not_change_auto():
    turn = demo().model_copy(update={"study_mode": "auto", "teaching_step": None})
    assert plan_presentation(turn) is None
