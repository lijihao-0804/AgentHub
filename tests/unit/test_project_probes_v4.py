"""No provider, production data or session state is needed for probe selection."""

import pytest

from packages.voice.project_probes import improve_probe


def probe(answer, *, candidate="", material="", asked=(), opening=False):
    return improve_probe(
        answer, material=material, candidate=candidate, asked=asked, opening=opening
    )


@pytest.mark.parametrize(
    "question",
    [
        "你会怎样验证 P99 从 2.5ms 降至 1.8ms 的结论？",
        "在 Δt=0.3 s 时，如何复核 Q₁/Q₂？",
        "你负责的环节里，什么情况下需要暂停交付？",
        "你具体负责哪个模块？",
        "在你看来，哪个约束最影响方案选择？",
        "若 A 与 B 不一致，怎么判断哪一方可信？",
        "面对“为什么？”这个追问，你会怎么回答？",
        "为什么采用这个办法，而没有沿用旧流程？",
        "怎样判断一个完全陌生的术语是否适用?",
    ],
)
def test_untouched_single_question(question):
    assert probe(question, opening=True) == question


@pytest.mark.parametrize(
    "question",
    ["你在这个项目中具体负责什么？", "你本人负责哪一部分？", "你的分工是什么？"],
)
def test_scope_only_when_already_answered_or_asked(question):
    assert probe(question, material="项目助理", opening=True) == question
    assert probe(question, material="负责整理交接记录。", opening=True) != question
    assert probe(question, candidate="我只负责复查。") != question
    assert probe(question, asked=("你主要承担哪些工作？",)) != question
    assert probe(question, candidate="我只负责复查。", opening=True) == question


def test_distinct_numbers_names_operators_and_negation_are_not_near_duplicates():
    old = "如何验证 A 在 12ms 以内生效？"
    for new in ("A 在 13ms 以内生效", "B 在 12ms 以内生效", "A 在 12ms 以内不生效"):
        question = f"如何验证 {new}？"
        assert probe(question, asked=(old,)) == question
    assert probe("怎样验证 A>B？", asked=("怎样验证 A<B？",)) == "怎样验证 A>B？"


def test_strong_repeat_is_local_and_has_a_second_angle():
    old = "你会怎么验证这个结果？"
    draft = "请问，您具体如何验证这个结果呢?"
    first = probe(draft, asked=(old,))
    second = probe(first, asked=(old, first))
    assert draft != first != second
    assert first.count("？") == second.count("？") == 1
    assert probe(draft) == draft


def test_first_complete_question_retains_units_and_punctuation():
    first = "若 T<0.05，怎么判定 ΔP 是否显著?"
    assert probe(first + " 你依据哪条记录？") == first
    assert probe(first + " 你依据哪条记录？", asked=(first,)) == "你依据哪条记录？"


def test_other_peoples_roles_do_not_establish_personal_scope():
    question = "你在这个项目中具体负责什么？"
    assert probe(question, material="同事负责交付。", opening=True) == question
    assert probe(question, candidate="我们负责交付。") == question


def test_skips_repeated_scope_and_does_not_copy_source_or_assign_ownership():
    scope = "你具体负责哪部分？"
    followup = "你会怎样确认结果？"
    source = "同事负责紫色标记，我只负责归档。"
    assert probe(scope + followup, candidate=source) == followup
    result = probe(scope + "能读出那串数字吗？", candidate=source)
    assert "紫色" not in result and "归档" not in result and "数字" not in result
    assert "你会" in result and result.count("？") == 1
