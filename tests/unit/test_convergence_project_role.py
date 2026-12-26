"""DEV 03: signed synthetic text through the Coach route and final question renderer."""

import json

import pytest

from packages.core.project_evidence import denies_role, effective_fact
from packages.core.project_material import PROJECT_REQUEST, cited_probe
from tests.unit.test_coach_grant import _signed
from tests.unit.test_coach_v1_material import route as route

_RECORDS = (
    "【S2】团队：代码：通知按业务号判重，命中即返回。"
    "【S3】团队：测试：对同一业务号投递两次，断言通知发送一次。"
)
_DRAFT = "你当时为何亲自设计、实现并上线了通知去重？"


async def _submit(route, role, *, owner="本人", records=_RECORDS):
    material = f"【S1】{owner}：{role}{records}"
    grant = _signed(route.scope, facts={"project": {"material": material}})
    await route.send(
        input_text=PROJECT_REQUEST, learning_context=grant.model_dump(exclude_none=True)
    )
    call = route.submit.await_args.kwargs
    source = call["project_source"]
    question = cited_probe(source, _DRAFT)
    assert source.primary.fact == role
    assert question.count("？") == 1
    assert not any(term in question for term in ("你实现", "你负责", "亲自", "你设计", "你上线"))
    return json.loads(call["material_text"]), question


@pytest.mark.asyncio
async def test_personal_delivery_keeps_technical_question(route):
    data, question = await _submit(route, "我负责通知去重")
    assert data["kinds"] == ["职责", "代码", "测试"]
    assert question.startswith("【S1】【S2】【S3】")
    assert "业务号" in question and "只讨论验证范围" not in question


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role",
    [
        "团队实现，我只复核测试",
        "我只复核测试，实际上团队负责实现。",
        "本人仅复核测试，通知去重由同事开发。",
        "我设计了通知去重。更正一下：团队实现，我只复核测试。",
        "我负责通知去重；准确地说，本人仅负责复核测试。",
        "我主导了通知上线，其实我只复核测试。",
    ],
)
async def test_review_only_does_not_project_team_or_retracted_work_as_mine(route, role):
    data, question = await _submit(route, role)
    assert data["ownership"] == "本人"
    assert data["fact"].rstrip("。") in {"我只复核测试", "本人仅复核测试", "本人仅负责复核测试"}
    assert "复核" in question and "业务号" not in question
    assert question.startswith("【S1】") and question.count("【") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role,owner",
    [
        ("通知去重并非由我实现。", "本人"),
        ("通知去重不是由本人负责。", "本人"),
        ("本人从未开发通知去重。", "本人"),
        ("我没有复核测试。", "本人"),
        ("我只复核测试。更正：未复核。", "本人"),
        ("我只复核测试，后来确认复核不是我做的。", "本人"),
        ("通知去重并非 由 我 实现。", "本人"),
        ("我并非实现者。", "本人"),
        ("我们团队并非开发者。", "团队"),
        ("团队没有实现通知去重。", "团队"),
        ("通知去重并非我们团队开发。", "团队"),
        ("我只负责通知去重，后来确认我根本没参与。", "本人"),
        ("我负责通知去重，实际是同事做的。", "本人"),
        ("我负责通知去重。更正一下：复核也不是我做的。", "本人"),
    ],
)
async def test_disclaimed_role_only_asks_for_responsibility_evidence(route, role, owner):
    data, question = await _submit(route, role, owner=owner)
    assert "evidence" not in data
    assert question.startswith("【S1】") and "分工" in question
    assert question.count("【") == 1


@pytest.mark.asyncio
async def test_only_latest_explicit_role_correction_enters_plain_text(route):
    role = "我负责旧缓存。更正一下，我负责通知去重。说错了，我只复核告警。"
    data, question = await _submit(route, role, records="")
    assert data == {"ownership": "本人", "fact": "我只复核告警。"}
    assert "缓存" not in question and "去重" not in question


@pytest.mark.parametrize(
    "fact",
    [
        "我负责实现更正数据的流程。",
        "团队实现通知去重。",
        "我复核未通过的测试。",
        "我负责通知去重，没有重复发送。",
        "我负责通知去重，其实我们按业务号判重。",
        "调用方不是接收方时返回。",
    ],
)
def test_business_predicates_are_not_role_denials(fact):
    assert not denies_role(fact)
    assert effective_fact(fact) == fact
