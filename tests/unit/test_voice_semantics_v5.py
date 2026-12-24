"""Local, synthetic speech checks. No recognizer, audio, or model required."""

import json
from itertools import product

import pytest

from packages.voice import policy
from packages.voice.ambiguity import assess
from packages.voice.fact_guard import check_answer
from packages.voice.lexicon import correct_terms
from packages.voice.verification import calculation_evidence
from tests.unit.test_voice_generalization_v2 import turn


@pytest.mark.parametrize(
    "text",
    [
        "不是县城池，是线程池的配置",
        "我说的不是数据库事物，而是数据库事务",
        "我说的是县城池，不是线程池",
        "事物回滚说错了，应该是事务回滚",
        "哈西表，不对，是哈希表",
        "不要把瑞迪斯改写成缓存产品",
        "字段名叫哈西表，不要改",
        "函数名为T C P，别改",
        "原样保留线程持",
    ],
)
def test_explicit_spelling_survives_both_paths(text):
    assert correct_terms(text) == text
    assert policy.normalize(text) == text.replace("，", ",")
    assert correct_terms(correct_terms(text)) == text


def test_literal_protection_is_local_and_does_not_hide_real_terms():
    assert correct_terms("S Q L不是表名，T C P是不是协议") == "SQL不是表名，TCP是不是协议"
    assert correct_terms("变量名为哈西表，怎么处理哈西冲突") == "变量名为哈西表，怎么处理哈希冲突"


@pytest.mark.parametrize(
    "source",
    [
        "两个县城同时读到一个共享变量，然后写回，能保证结果吗？",
        "进城申请一把锁后会阻塞吗？",
        "两个线成分别写入同一个计数器会怎样？",
        "进城访问共享内存，打印“ok”吗？",
    ],
)
def test_unreliable_subject_is_reviewed_without_guessing_a_replacement(source):
    text = policy.normalize(source)
    review = assess(text)
    assert review.risk and review.reason == "term_conflict"
    assert "核实" in review.guidance and "线程" not in review.guidance
    messages = policy.expert_messages(text, [], mode="answer")
    assert review.guidance in messages[0]["content"]
    assert json.loads(messages[-1]["content"]) == {"question": text}
    assert correct_terms(source) == source


@pytest.mark.parametrize(
    "text",
    [
        "城乡业务中两个县城同时访问共享资源池",
        "我说的不是西语言，而是C语言的指针",
        "字段名叫“进城访问共享内存”，可以吗？",
        "两个线程同时读取共享变量，能保证结果吗？",
        "请解释数据库事务的隔离级别",
        "两个进程竞争同一把锁怎么办？",
        "在1秒秒杀活动中统计成交量",
        "请计算 2 << 3",
        "A => 1 是什么语法？",
        "请问这次结果未必等于七？",
        "请问这次结果不一定会是7？",
    ],
)
def test_explicit_questions_do_not_require_clarification(text):
    assert not assess(policy.normalize(text)).risk


@pytest.mark.parametrize(
    "text",
    ["延迟是50毫秒秒，正常吗？", "阈值大于小于三吗？", "取值不超过超过9吗？"],
)
def test_incoherent_quantities_request_review_but_no_expensive_rewrite(text):
    review = assess(text)
    assert review.risk and not review.force_reasoning
    assert "冲突" in review.guidance
    assert calculation_evidence(text) is None
    assert not assess("同一服务的延迟是50毫秒，正常吗？").risk


@pytest.mark.parametrize(
    "text",
    ["阈值不高于负三", "不一定不能通过", "这是必要条件吗？", "能否保证不超限？"],
)
def test_scope_guidance_does_not_trigger_recognition_or_reasoning(text):
    review = assess(text)
    assert "否定" in review.guidance
    assert not review.risk and not review.force_reasoning
    assert not policy.needs_reasoning(text)


def test_interval_endpoints_include_negative_zero_degenerate_and_open_cases():
    for lo, hi in [(-3, 0), (0, 0), (-1, 2)]:
        for left, right, value in product("[(", "])", range(-4, 4)):
            query = f"{value}是否属于区间{left}{lo},{hi}{right}？"
            inside = lo < value < hi or (
                lo <= value <= hi and (value != lo or left == "[") and (value != hi or right == "]")
            )
            assert calculation_evidence(query) == (
                "所问比较成立。" if inside else "所问比较不成立。"
            )


@pytest.mark.parametrize(
    ("text", "true"),
    [
        ("3减去5是不是不小于负二？", True),
        ("负二是否不高于负三？", False),
        ("−0.5≥-50%吗？", True),
        ("十一点一是不是大于等于11.11？", False),
        ("-0.1 + 10% ≤ 0", True),
        ("2−3小于0吗？", True),
        ("50%在(0.5,1]内吗？", False),
        ("负零是否不等于0？", False),
    ],
)
def test_exact_comparison_signs_percentages_and_negation(text, true):
    proof = calculation_evidence(text)
    assert proof and proof.endswith("所问比较成立。" if true else "所问比较不成立。")


@pytest.mark.parametrize(
    "text",
    [
        "2属于[3,1]吗？",
        "版本1.2高于1.10吗？",
        "3毫秒不超过1秒吗？",
        "三四小于五吗？",
        "2026-08",
        "三-五",
        "请问 −5-−2",
        "请问 3%-5% 呢？",
        "9/0",
        "1..2 <= 3",
        "大概3加4",
        "2加1，不对，2加5",
        "n²加2",
    ],
)
def test_no_facts_or_corrections_from_partial_or_unparseable_input(text):
    assert calculation_evidence(text) is None
    assert check_answer(text, "结果是七。", []) is None


def test_only_exact_bound_scalar_contradictions_can_replace_an_answer():
    question = "请计算负三除以六"
    for false in ("答案是0.5。", "结果是负零点五，也就是50%。"):
        correction = check_answer(question, false, [])
        assert correction == "精确结果是负2分之1。"
        assert check_answer(question, correction, []) is None
    for preserve in (
        "答案是-50%。",
        "结果是负零点五，也就是-50%。",
        "中间结果是3。",
        "结果是0.5吗？",
        "答案是0.5，这个说法不对。",
        "答案是2²。",
        "答案是1 2。",
        "结果约为0。",
        "是。",
    ):
        assert check_answer(question, preserve, []) is None
    assert check_answer("1加2是否等于4？", "结果是四。", []) is None


def test_refuted_or_qualified_assertions_are_not_replaced_by_canned_corrections():
    question = "TCP 会保留消息边界吗？"
    claim = "TCP 保留消息边界"
    assert check_answer(question, claim + "。", [])
    for suffix in ("；这是误解。", "；仅在另行定义的协议里。", "，这个结论是错的。"):
        assert check_answer(question, claim + suffix, []) is None
    cards = [{"id": "interview.ranking"}]
    assert check_answer("同分不跳号用哪个？", "用 RANK。", cards)
    assert check_answer("同分不要求排名连续用哪个？", "用 RANK。", cards) is None
    assert check_answer("同分不跳号用哪个？", "用 RANK，但还需额外处理。", cards) is None


@pytest.mark.asyncio
async def test_review_reaches_expert_without_an_early_guess_and_does_not_carry_over():
    source = "两个县城同时读到一个共享变量，然后写回，能保证结果吗？"
    p = await turn(source, reply="请确认执行读写的对象。")
    assert p.stats.recognition_review and not p.stats.computed_check
    assert "foreground" not in p.inputs
    assert p.spoken == ["请确认执行读写的对象。"]
    assert p.events[0] == {"type": "transcript", "text": source}
    clear = await turn("请问 50% 属于 (0.5,1] 吗？", reply="不属于。")
    assert clear.stats.computed_check and not clear.stats.recognition_review
    assert not clear.stats.fact_corrected and clear.spoken == ["不属于。"]


@pytest.mark.asyncio
async def test_exact_contradiction_replaced_before_first_visible_or_spoken_segment():
    p = await turn("请计算负三除以六", reply="结果是0.5。")
    assert p.stats.computed_check and p.stats.fact_corrected
    assert p.spoken == ["精确结果是负2分之1。"]
    assert all("0.5" not in e.get("text", "") for e in p.events if isinstance(e, dict))
