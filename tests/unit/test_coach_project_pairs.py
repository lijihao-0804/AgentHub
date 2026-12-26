"""Bounded comparisons are selected locally from one authenticated bundle."""

import json

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import (
    PROJECT_REQUEST,
    cited_probe,
    parse_material,
    probe,
    select_evidence,
    selection_data,
    selection_task,
)
from tests.unit.test_coach_grant import _signed
from tests.unit.test_coach_v1_material import route as route

_FOCUS = "【S7】团队：消息重投采用业务编号去重。"
_NOISE = "【S3】本人：负责缓存预热。"
_CHECK = "【S2】本人：负责消息重投的去重回归测试。"


@pytest.mark.parametrize(
    ("material", "expected"),
    [
        (_FOCUS + _NOISE + _CHECK, "重投"),
        (
            "【S7】团队：订单接口压测 P99 为 120 毫秒。"
            "【S2】非本人：订单接口压测 P99 为 260 毫秒。",
            "口径",
        ),
        ("【S7】本人：负责缓存回填。【S2】待确认：未参与缓存回填，只负责验证。", "分工"),
        ("【S7】团队：启用线程池。【S2】团队：线程池并未上线。", "实际生效"),
        ("【S7】本人：负责查询优化和联合索引。【S2】非本人：设计联合索引。", "实际负责人"),
        ("【S7】团队：缓存命中率提高 15%。【S2】本人：缓存命中率变化为负 3%。", "口径"),
        ("【S7】团队：P95 为 1 秒。【S2】非本人：P95 为 200 毫秒。", "口径"),
        ("【S7】团队：线程池的队列容量为 40。【S2】非本人：线程池的队列容量为 80。", "口径"),
        ("【S7】团队：采用向量检索。【S2】本人：负责向量召回验证。", "向量检索"),
        ("【S7】本人：负责告警实施。【S2】本人：没有参与告警实施。", "分工"),
        ("【S7】团队：缓存回填启用。【S2】团队：缓存回填尚未启用。", "实际生效"),
        ("【S7】非本人：未采用幂等处理。【S2】团队：采用幂等处理。", "实际生效"),
    ],
)
def test_only_two_public_labels_and_one_neutral_check(material, expected):
    evidence = select_evidence(parse_material(material))
    assert [s.label for s in evidence.sources] == ["S7", "S2"]
    assert expected in evidence.question()
    assert "两条关联事实" in selection_task(evidence)
    assert len(json.loads(selection_data(evidence))) == 2
    assert "【" not in selection_data(evidence) + selection_task(evidence)
    assert "缓存预热" not in selection_data(evidence)
    for choice, variant in (("A", 0), (" B ", 1), ("B\n【S9】你负责秘密模块。", 0)):
        answer = cited_probe(evidence, choice)
        assert answer == "【S7】【S2】" + evidence.question(variant=variant)
        assert answer.count("？") == 1
        assert not any(
            s in answer for s in ("你负责", "你主导", "秘密", "120", "260", "15%", "200")
        )
        assert all(s.fact not in answer for s in evidence.sources)


@pytest.mark.parametrize(
    ("focus", "other"),
    [
        ("消息重投采用业务编号去重。", "负责缓存预热。"),
        ("甲项目负责缓存回填。", "乙项目负责缓存回填测试。"),
        ("项目A使用线程池。", "项目B验证线程池。"),
        ("支付接口压测 P99 为 100ms。", "订单接口压测 P99 为 200ms。"),
        ("缓存回填 P99 为 300ms。", "线程池 P99 为 500ms。"),
        ("订单接口 P99 为 130 毫秒。", "订单接口 P95 为 75 毫秒。"),
        ("订单接口错误率 2%。", "缓存命中率 97%。"),
        ("版本V1启用了消息重投。", "版本V2未启用消息重投。"),
        ("缓存回填采用异步任务。", "缓存预热只做验证。"),
        ("缓存回填，更正为线程池扩容。", "缓存回填测试。"),
        ("负责性能测试。", "负责验收测试。"),
        ("接口有 15 个。", "15 个样本交叉验证。"),
        ("负责日志分析。", "未上线告警。"),
        ("负责验证线程池。", "负责验证线程池。"),
    ],
)
def test_no_link_from_generic_overlap_duplicate_or_separate_scope(focus, other):
    sources = parse_material(f"【S11】团队：{focus}【S5】团队：{other}")
    evidence = select_evidence(sources)
    assert evidence.related is None
    assert cited_probe(evidence, "A") == "【S11】" + probe(sources[0])
    # The signed selection is unchanged. Do not pass an explicitly replaced
    # subject to the model as a second possible focus.
    assert evidence.primary.fact == focus
    expected = "线程池扩容。" if focus == "缓存回填，更正为线程池扩容。" else focus
    assert json.loads(selection_data(evidence)) == {"ownership": "团队", "fact": expected}


def test_unresolved_authority_outranks_regression_and_order_breaks_ties():
    material = _FOCUS + _CHECK + "【S9】待确认：未参与消息重投。【S8】待确认：消息重投分工不明。"
    evidence = select_evidence(parse_material(material))
    assert [s.label for s in evidence.sources] == ["S7", "S9"]
    assert "分工" in evidence.question()
    assert "回归" not in selection_data(evidence)
    assert "分工不明" not in selection_data(evidence)


def test_two_related_tail_entries_never_replace_the_authorized_focus():
    evidence = select_evidence(parse_material(_NOISE + _FOCUS + _CHECK))
    assert [s.label for s in evidence.sources] == ["S3"]


@pytest.mark.asyncio
async def test_signed_selection_and_unused_sources_stay_bound_to_retry(route):
    def make(material):
        signed = _signed(route.scope, facts={"project": {"material": material}})
        return signed.model_dump(exclude_none=True)

    material = _FOCUS + _NOISE + _CHECK
    grant = make(material)
    await route.send(input_text=PROJECT_REQUEST, learning_context=grant)
    fields = route.submit.await_args.kwargs
    assert [source.label for source in fields["project_source"].sources] == ["S7", "S2"]
    assert "缓存预热" not in str(fields) and "缓存预热" not in str(route.reserve.await_args)
    digest = route.reserve.await_args.kwargs["digest"]
    modified = material.replace("预热", "更新")
    await route.send(input_text=PROJECT_REQUEST, learning_context=make(modified))
    assert route.reserve.await_args.kwargs["digest"] != digest
    grant["facts"]["project"]["material"] = modified
    with pytest.raises(AgentHubError) as denied:
        await route.send(input_text=PROJECT_REQUEST, learning_context=grant)
    assert denied.value.status_code == 403
    assert route.reserve.await_count == route.submit.await_count == 2
