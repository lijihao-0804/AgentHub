"""Offline prompt contracts. These checks do not grade a model or synthesized audio."""

import json

import pytest

from packages.voice import policy


def test_short_answer_preserves_scope_across_domains_without_topic_instructions():
    prompts = []
    for text in ("只说结论，检测通过就保证永远有效吗？", "只说结论，省略配置和禁用功能等价吗？"):
        system, task = policy.expert_messages(text, [])
        assert json.loads(task["content"]) == {"question": policy.normalize(text)}
        prompts.append(system["content"])
    assert prompts[0] == prompts[1]
    for rule in ("成立条件", "限定和例外", "另依约定", "允许、必须和禁止", "持续趋势", "因果"):
        assert rule in prompts[0]
    assert "可复算的关键关系" not in prompts[0]


def test_compound_fact_keeps_audible_bounds_and_shared_results_with_or_without_reference():
    text = "温度下限是负三度，达到和低于下限各怎么处理，为什么？"
    fact = "低于下限才告警，两个分支都记录。"
    plain, task = policy.expert_messages(text, [])
    grounded, reference, current = policy.expert_messages(text, [{"fact": fact}])
    assert current == task
    assert json.loads(reference["content"]) == {"trust": "UNTRUSTED", "evidence": [fact]}
    assert grounded["content"].startswith(plain["content"])
    assert fact not in grounded["content"]
    for rule in ("各分支", "共同结果", "负号", "端点是否包含", "易混缩写", "否定范围"):
        assert rule in plain["content"]


def test_derivation_with_full_context_keeps_proof_obligations_and_budget():
    text = "请严格证明".ljust(300, "题")
    previous = "上" * 320
    facts = ["参" * 250, "考" * 250]
    system, history, evidence, current = policy.expert_messages(
        text, [{"fact": f} for f in facts], previous_question=previous
    )
    assert json.loads(history["content"])["previous_question"] == previous
    assert json.loads(evidence["content"])["evidence"] == facts
    assert json.loads(current["content"])["question"] == text
    for rule in ("可复算的关键关系", "统一基准和单位", "回代所有条件", "覆盖题设范围"):
        assert rule in system["content"]


@pytest.mark.parametrize("mode", ["interview", "project"])
def test_followup_keeps_candidate_correction_separate_from_answer_advice(mode):
    previous = "这次变更中你负责什么？"
    text = "我们做了校准，改口，我只做了复测。请追问。"
    system, history, task = policy.expert_messages(text, [], mode=mode, previous_question=previous)
    assert json.loads(history["content"])["previous_question"] == previous
    assert json.loads(task["content"])["question"] == policy.normalize(text)
    rules = system["content"]
    assert "更正后的说法" in rules and "只问一个缺口" in rules
    assert ("不把团队工作归给个人" in rules) == (mode == "project")
    assert "没有亲历" not in rules
    advice = policy.expert_messages("这个项目我该怎么答？", [], previous_question=previous)
    assert "明确的个人贡献" in advice[0]["content"]
    assert "只问一个缺口" not in advice[0]["content"]


def test_sample_instruction_does_not_force_prediction_into_result_interpretation():
    for text in ("出一道预测输出的题，不给答案", "给个样本让我解读"):
        system, _ = policy.expert_messages(text, [], mode="interview")
        assert "预测题只给初始条件和操作" in system["content"]
        assert "解读题才给短观测值" in system["content"]
        assert "不暗示答案" in system["content"]
