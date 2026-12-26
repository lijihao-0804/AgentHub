"""Synthetic code facts, no source files or repository metadata."""

import json

import pytest

from apps.api.coach_learning import LearningFacts
from apps.api.coach_privacy import check_private_input
from packages.core.project_material import (
    cited_probe,
    parse_material,
    select_evidence,
    selection_data,
    selection_task,
)

ROLE = "【S7】本人：只负责验证 retry_limit 的边界，未参与底层实现。"
CODE = "【S1】团队：retry_limit 实现中当 attempts >= 3 调用 stopRetry()。"
TEST = "【S3】团队：retry_limit 测试用 assertRaises 断言抛出异常。"
BODY = ROLE + CODE + TEST
TAIL = "如何设计边界输入，通过异常类型识别这个变化？"


def evidence(body=BODY):
    data = LearningFacts(project={"material": body})
    check_private_input("test", data.model_dump(exclude_none=True))
    return select_evidence(parse_material(body))


def test_three_independent_anchors_and_a_composed_question_not_an_ab_choice():
    selection = evidence(ROLE + TEST + "【S6】团队：PrivateCanary 缓存预热。" + CODE)
    assert [s.label for s in selection.sources] == ["S7", "S1", "S3"]
    facts = json.loads(selection_data(selection))
    assert len(facts) == 3 and "未参与" in facts[0]["fact"]
    assert "stopRetry" in facts[1]["fact"] and "assertRaises" in facts[2]["fact"]
    assert "PrivateCanary" not in str(facts)
    assert "A 或 B" not in selection_task(selection)
    assert "retry_limit" not in selection_task(selection)
    first = cited_probe(selection, TAIL)
    assert first == "【S7】【S1】【S3】验证重试边界时，如果把大于等于改成严格大于，" + TAIL
    other = "哪组输入能通过异常类型区分两个分支？"
    assert cited_probe(selection, other).endswith(other)
    assert cited_probe(selection, other) != first


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("边界", "异常路径", "重试异常路径"),
        (">= 3", "< 5", "严格小于"),
        (">= 3", "== 0", "相等判断"),
        (">= 3", "<= limit", "小于等于"),
        ("assertRaises 断言抛出异常", "assertFalse 断言返回假值", "布尔结果"),
        ("assertRaises 断言抛出异常", "assertEqual 断言返回空列表", "空集合断言"),
        ("assertRaises 断言抛出异常", "断言 call_count 为零", "调用次数"),
    ],
)
def test_changing_one_fact_changes_the_question_even_with_the_same_invalid_draft(
    before, after, expected
):
    probe = cited_probe(evidence(BODY.replace(before, after)), "A")
    assert probe.startswith("【S7】【S1】【S3】") and expected in probe
    assert probe.count("？") == 1 and probe != cited_probe(evidence(), "A")
    assert not any(t in probe for t in ("你", "本人", "retry_limit", "attempts", "stopRetry"))


@pytest.mark.parametrize(
    "draft",
    [
        TAIL + "【S9】",
        "如何验证你实现的异常类型？",
        "如何通过异常类型识别 retry_limit？",
        "如何通过异常类型识别私有项目？",
        "怎样验证返回值变化？",
        "怎样验证异常类型，如何排除误判？",
        TAIL[:-1] + "\u200b？",
    ],
)
def test_untrusted_or_unrelated_drafts_are_discarded_in_full(draft):
    selection = evidence()
    assert cited_probe(selection, draft) == "【S7】【S1】【S3】" + selection.question()


@pytest.mark.parametrize(
    "body",
    [
        ROLE + CODE,
        ROLE + TEST,
        BODY.replace("本人：", "待确认："),
        BODY.replace("只负责验证", "没有参与验证"),
        BODY.replace("未参与底层实现", "其实没有参与验证"),
        BODY.replace("未参与底层实现", "更正，我只负责核对告警"),
        ROLE + CODE + TEST.replace("retry_limit", "parse_document"),
        ROLE + CODE + TEST.replace("团队：", "团队：另一个项目"),
        ROLE + CODE.replace("团队：", "团队：甲项目") + TEST.replace("团队：", "团队：乙项目"),
        ROLE + CODE + TEST.replace("团队：", "待确认："),
        ROLE + CODE + CODE.replace("S1", "S3"),
        BODY.replace("retry_limit", "result"),
        BODY.replace("retry_limit", "test_value"),
    ],
)
def test_missing_or_disputed_evidence_cannot_authorize_a_triple(body):
    selection = evidence(body)
    assert selection.check is None and len(selection.sources) < 3
    assert not cited_probe(selection, TAIL).endswith(TAIL)


def test_a_shared_public_mechanism_can_also_anchor_the_check():
    selected = evidence(
        "【S5】本人：负责缓存回填回归测试，未参与底层实现。"
        "【S2】团队：缓存回填跳过空值。"
        "【S8】非本人：缓存回填用例断言写入结果。"
    )
    assert cited_probe(selected, "A").startswith("【S5】【S2】【S8】验证缓存回填")


@pytest.mark.parametrize("subject", ["缓存实现", "BoundedCache"])
@pytest.mark.parametrize(
    ("scope", "denial"),
    [
        ("负责商品查询缓存的回归验证", "未参与底层算法实现"),
        ("只验证缓存边界", "实现不是我写的"),
        ("负责缓存测试", "没有负责具体代码编写"),
    ],
)
def test_limited_reviewer_can_examine_a_dependency_without_claiming_authorship(
    subject, scope, denial
):
    selected = evidence(
        f"【S1】本人：{scope}，{denial}。"
        f"【S2】团队：公开依赖 {subject} 当 size > limit 时移除一条记录。"
        f"【S3】团队：公开依赖 {subject} 测试断言 assertNotIn(key, items)。"
    )
    probe = cited_probe(selected, "你当时是怎样设计淘汰算法的？")
    assert probe.startswith("【S1】【S2】【S3】验证缓存")
    assert "严格大于" in probe and "成员关系" in probe
    assert all(
        word not in probe for word in ("你", "负责", "本人", "设计淘汰", "商品", "BoundedCache")
    )


def test_recency_update_and_expiration_are_distinct_checks_with_opaque_public_calls():
    role = "【S4】本人：负责商品查询缓存的回归验证，未参与底层算法实现。"
    move = "【S8】团队：当key在order时，调用order.move_to_end（key）。"
    eviction = (
        "【S1】团队：调用LRUCache，参数中maxsize为4，cache的索引5设为9，"
        "cache的索引6设为1，cache的索引5写入文本值，断言7包含于cache，断言6不在cache。"
    )
    compare = "【S8】团队：当 node.expires < prev.expires 时，更新链表。"
    expiry = "【S1】非本人：模拟时钟前进，断言键仍包含于缓存，再次前进后断言键不在缓存。"
    for code, test, words in [
        (move, eviction, ("缓存淘汰", "移到末尾", "覆盖写入后各键的去留")),
        (move.replace("move_to_end", "moveToFront"), eviction, ("移到开头", "覆盖写入")),
        (move, eviction.replace("5写入", "9写入"), ("末尾", "通过各键的去留")),
        (compare, expiry, ("到期时间", "严格小于", "不同时刻")),
        (compare.replace("<", ">="), expiry, ("到期时间", "严格大于", "不同时刻")),
    ]:
        selected = evidence(role + code + test)
        probe = cited_probe(selected, "你负责实现了吗？")
        assert probe.startswith("【S4】【S8】【S1】") and all(word in probe for word in words)
        assert not any(word in probe for word in ("key", "node", "商品", "你", "cache", "写入文本"))
    for code, test in [
        (compare, eviction),
        (move, expiry),
        (move.replace("order", "线程池"), eviction),
    ]:
        assert evidence(role + code + test).check is None


@pytest.mark.parametrize(
    ("predicate", "condition", "bound"),
    [
        ("cursor不是sentinel", "小于", "下限"),
        ("item.parent 并非 head", ">", "上限"),
        ("node不属于roots", "<=", "下限"),
        ("entry != sentinel", "大于等于", "上限"),
    ],
)
def test_code_predicates_are_not_role_denials_and_clamping_differs_from_branching(
    predicate, condition, bound
):
    items = (
        "【S3】本人：负责缓存验证，没有参与算法设计。"
        f"【S6】团队：当{predicate}且deadline {condition} neighbor.deadline时，"
        "deadline设为neighbor.deadline。"
        "【S4】团队：时钟设为8，缓存写入，时钟设为2，断言空列表等于store.expire()。"
    )
    selected = evidence(items)
    tail = "如何通过时钟回拨后清理出的条目识别两种实现的差异？"
    answer = cited_probe(selected, tail)
    assert answer == f"【S3】【S6】【S4】验证缓存过期时，如果去掉到期时间的{bound}，" + tail
    assert "回拨" not in evidence(items.replace("设为2", "设为9")).question()
    assert bound not in evidence(items.replace("deadline设为", "other设为")).question()
    assert evidence(items.replace(predicate, "不是我负责")).check is None
    assert evidence(items.replace("负责缓存验证", "我没有参与缓存测试")).check is None
    assert evidence(items.replace("缓存写入", "线程池写入")).check is None
