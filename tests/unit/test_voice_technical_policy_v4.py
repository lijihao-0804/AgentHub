"""Offline prompt contracts only. Do not use a provider or synthesize speech."""

import json

import pytest

from packages.voice import policy


def test_mechanism_and_comparison_keep_subject_and_scope_without_topic_rules():
    systems = []
    for question in ("感光元件怎样把光变成信号？", "两种装订工艺的受力有何不同？"):
        system, current = policy.expert_messages(question, [])
        assert json.loads(current["content"])["question"] == policy.normalize(question)
        systems.append(system["content"])
    assert systems[0] == systems[1]
    rules = systems[0]
    assert len(rules) < 1300
    assert "点明主语" in rules and "怎样导致所问结果" in rules
    assert "对齐条件" in rules and "分歧" in rules
    assert "规则保证与实现惯例" in rules and "常见与必然" in rules
    assert "直接支持结论" in rules and "无依据的追加断言" in rules


@pytest.mark.parametrize(
    "question",
    [
        "只给一条提示，不要告诉我结论。",
        "请分三步详细推导测量误差的上界。",
        "他说“只说结论”，我想听完整解释。",
        "请展开说，改口说，只要一句话结论。",
    ],
)
def test_last_actual_length_request_survives_without_fixed_word_cap(question):
    system, current = policy.expert_messages(question, [])
    rules = system["content"]
    assert "最后明确的篇幅" in rules and "引述和已撤回" in rules
    assert "一百字内" not in rules and "一条线索" in rules
    assert json.loads(current["content"]) == {"question": policy.normalize(question)}
    assert ("可复算的关键关系" in rules) == policy.needs_reasoning(question)


def test_only_unresolvable_material_ambiguity_needs_a_question():
    text = "口误了，我说的是纸张厚度，不是宽度。厚度怎么测？"
    rules = policy.expert_messages(text, [])[0]["content"]
    assert "分情况回答就直接答" in rules
    assert "只有歧义改变答案" in rules and "才问一句具体" in rules
    plain = policy.expert_messages("如何判断绝缘层是否磨损？", [])[0]["content"]
    assert "澄清问题" not in plain


def test_project_claims_cannot_be_created_by_reference_or_prior_question():
    previous = "你独立设计并交付了整条生产线吗？"
    fact = "样品测量记录由小组负责人审核。"
    question = "我仅协助做了测量。怎么说明贡献？"
    system, prior, reference, current = policy.expert_messages(
        question, [{"fact": fact}], previous_question=previous
    )
    rules = system["content"]
    assert all(value not in rules for value in (previous, fact, question))
    assert "不把协助当作个人决策" in rules and "公开参考不能证明项目经历" in rules
    assert "不要求上传简历" in rules and "不当作回答或事实" in rules
    assert json.loads(prior["content"])["previous_question"] == previous
    assert json.loads(reference["content"])["evidence"] == [fact]
    assert json.loads(current["content"])["question"] == policy.normalize(question)
