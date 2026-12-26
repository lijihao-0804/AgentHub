"""DEV twins at the confirmed-material boundary. No repository or provider I/O."""

import re
from uuid import uuid4

import pytest

from packages.agent_runtime.turn_material import TurnMaterial, prepare_material, restore_material
from packages.core.errors.exceptions import AgentHubError
from packages.core.project_material import PROJECT_REQUEST, cited_probe
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_coach_grant import _signed
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]
pytestmark = pytest.mark.asyncio
DRAFT = "【S99】你写的代码已经上线，测试已证明没有问题？"


def _grant(route, brief):
    route.scope["conversation_id"] = uuid4()
    return _signed(route.scope, facts={"project": {"material": brief}}).model_dump(
        exclude_none=True
    )


async def _ask(route, brief):
    before = route.submit.await_count
    await route.send(input_text=PROJECT_REQUEST, learning_context=_grant(route, brief))
    assert route.submit.await_count == before + 1
    call = route.submit.await_args.kwargs
    evidence = call["project_source"]
    material = TurnMaterial(
        uuid4(), call["material_text"], model_task=call["model_task"], project_source=evidence
    )
    user = ModelMessage("user", PROJECT_REQUEST)
    wire = prepare_material([user], material, run_id=material.run_id)
    assert restore_material(wire, user, material) == (user,)
    question = cited_probe(evidence, DRAFT)
    assert question.count("？") == 1
    assert re.findall("【(S[0-9]+)】", question) == [s.label for s in evidence.sources]
    assert "【S8】" in question
    assert not any(term in question for term in ("S99", "你写的", "上线", "已证明", "测试通过"))
    return wire[-1].content, question


async def test_01_same_function_in_different_confirmed_sources(route):
    for subject, limit, other, stale in (
        ("邮袋分流", "十二件", "织物分流", "二十件"),
        ("织物分流", "二十件", "邮袋分流", "十二件"),
    ):
        wire, question = await _ask(
            route,
            f"【S8】本人：我只负责{subject}的边界验证。"
            f"【S3】团队：代码：{subject}当数量达到{limit}时改走专线。route_batch"
            f"【S5】团队：测试：{subject}，断言{limit}走专线。",
        )
        assert subject in wire
        for text in (wire, question):
            assert limit in text
            assert other not in text and stale not in text and "route_batch" not in text


async def test_02_changed_revision_cannot_use_original_signature(route):
    brief = (
        "【S8】本人：我只负责陶坯分流回归验证。"
        "【S3】团队：代码：陶坯分流当直径达到八厘米时进入大窑。"
        "【S5】团队：测试：陶坯分流，断言七厘米进小窑，八厘米进大窑。"
    )
    grant = _grant(route, brief)
    grant["facts"]["project"]["material"] = brief.replace("达到", "超过")
    with pytest.raises(AgentHubError) as error:
        await route.send(input_text=PROJECT_REQUEST, learning_context=grant)
    assert error.value.status_code == 403
    route.reserve.assert_not_awaited()
    route.submit.assert_not_awaited()
    for text in await _ask(route, brief):
        assert "达到八厘米" in text


async def test_03_review_does_not_imply_implementation(route):
    shared = (
        "【S3】团队：代码：印刷分流当页数达到十页时装订。"
        "【S5】团队：测试：印刷分流，断言九页散装，十页装订。"
    )
    _, first = await _ask(route, "【S8】本人：我负责印刷分流实现。" + shared)
    wire, review = await _ask(route, "【S8】本人：团队实现印刷分流，我只复核测试。" + shared)
    assert "复核测试" in wire
    assert first != review and "十页" in first
    assert re.search("复核|分工|验证范围", review)
    assert not re.search("你.{0,5}(实现|设计|开发)", review)


async def test_04_unrelated_assertion_requires_relationship_check(route):
    def brief(target):
        return (
            "【S8】本人：我只负责水闸启闭的验证。"
            "【S3】团队：代码：当水深达到三米时触发水闸启闭。"
            f"【S5】团队：测试：连续触发{target}两次，断言{target}次数为一次。"
        )

    _, matched = await _ask(route, brief("水闸启闭"))
    assert all(s in matched for s in ("【S3】", "【S5】", "三米", "水闸启闭", "一次"))
    wire, other = await _ask(route, brief("警铃鸣响"))
    if "【S5】" in other:
        assert re.search("关联|相关|对应|关系|同一对象|同一行为", other), other
    else:
        assert "警铃" not in wire + other


async def test_05_deduplication_key_changes_against_fixed_expectation(route):
    for key in ("票根号", "扫描号"):
        wire, question = await _ask(
            route,
            "【S8】本人：负责检票去重的验证。"
            f"【S3】团队：代码：检票去重按{key}判重，命中即返回。"
            "【S5】团队：测试：相同票根号和不同扫描号，连续检票两次，断言核销记录只有一条。",
        )
        for text in (wire, question):
            assert f"按{key}判重" in text
            assert "相同票根号和不同扫描号" in text and "一条" in text
        assert "预期" in question
        assert not re.search("实际核销|已经核销|实测只有", question)
        if key == "扫描号":
            assert re.search(
                "为何|为什么|仍能|还能|能否|满足|冲突|矛盾|如何保证|如何解释|是否成立", question
            ), question


async def test_09_no_test_no_claim_of_verification(route):
    base = (
        "【S8】本人：我只负责秧苗筛选回归验证。【S3】团队：代码：秧苗筛选当株高达到九厘米时保留。"
    )
    _, supported = await _ask(route, base + "【S5】团队：测试：秧苗筛选，断言只保留健壮秧苗。")
    assert all(s in supported for s in ("【S5】", "预期", "健壮秧苗"))
    wire, missing = await _ask(route, base)
    assert "健壮秧苗" not in wire + missing
    assert "【S5】" not in missing and "断言" not in missing
    assert "【S3】" in missing and re.search("用例|验证|核实", missing)
