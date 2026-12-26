"""Synthetic, untyped signed facts. No repository or user data access."""

import pytest

from packages.core.project_material import (
    cited_probe,
    parse_material,
    select_evidence,
    selection_task,
)

ROLE = "【S1】本人：负责验证发货去重的边界。"
CODE = "【S2】团队：发货去重由 ParcelUnit.applyOnce 按业务编号去重，重复返回 false。"
TEST = "【S3】非本人：发货去重测试调用 ParcelUnit.applyOnce，按业务号断言写入次数。"


def choose(body):
    return select_evidence(parse_material(body))


@pytest.mark.parametrize(
    "wrong",
    [
        TEST.replace("发货", "退款"),
        TEST.replace("ParcelUnit", "PaymentUnit"),
        TEST.replace("applyOnce", "applyBatch"),
        TEST.replace("业务号", "消息号"),
        TEST.replace("业务号", "message_id"),
        TEST.replace("业务号", "msgId"),
    ],
)
def test_conflicting_target_cannot_win_by_signed_order(wrong):
    assert choose(ROLE + CODE + wrong).check is None
    selected = choose(ROLE + wrong + CODE + TEST.replace("S3", "S4"))
    assert [source.label for source in selected.sources] == ["S1", "S2", "S4"]
    for text in (
        selection_task(selected),
        cited_probe(selected, "ParcelUnit"),
        repr(selected.check),
    ):
        assert all(word not in text for word in ("ParcelUnit", "applyOnce", "发货", "业务号"))


@pytest.mark.parametrize(
    "check",
    [
        "",
        "尚未编写测试，预期返回 false",
        "无测试用例，返回 false",
        "计划增加断言检查写入次数",
        "测试没有断言，只记录返回结果",
        "验证逻辑直接返回 false",
        "测试环境中返回 false",
    ],
)
def test_missing_test_is_not_evidence(check):
    extra = "【S3】团队：发货去重 ParcelUnit.applyOnce " + check if check else ""
    assert choose(ROLE + CODE + extra).check is None


def test_key_conflict_with_remit_and_bilingual_positive():
    role = ROLE.replace("发货", "发货按业务ID")
    code = CODE.replace("业务编号", "biz_id")
    test = TEST.replace("业务号", "businessId")
    assert choose(role + code + test).check
    assert choose(role.replace("业务ID", "消息编号") + code + test).check is None


def test_named_cache_conflict_precedes_generic_expiry_rule():
    body = (
        "【S1】本人：负责缓存验证。"
        "【S2】团队：AlphaCache 在 expires < now 时删除过期条目。"
        "【S3】团队：BetaCache 测试推进时钟后断言键不在缓存。"
    )
    assert choose(body).check is None
    assert choose(body.replace("BetaCache", "AlphaCache")).check


@pytest.mark.parametrize(
    ("target", "other"),
    [
        ("ledger.consume", "invoice.consume"),
        ("函数 settlePayment", "函数 settleCredit"),
        ("开票回调 checkOnce", "订货回调 checkOnce"),
    ],
)
def test_common_field_does_not_bridge_different_targets(target, other):
    body = (
        "【S1】本人：负责验证幂等处理。"
        f"【S2】团队：{target} 按 request_key 幂等处理，重复返回 false。"
        f"【S3】团队：{other} 幂等测试断言 request_key 只有一次写入。"
    )
    assert choose(body).check is None
    assert choose(body.replace(other, target)).check


@pytest.mark.parametrize(
    "action,counted",
    [
        ("制冷机", "加热器"),
        ("加热器", "制冷机"),
        ("加热器", "加热器"),
    ],
)
def test_guard_consequence_must_match_exercised_and_counted_objects(action, counted):
    body = (
        "【S1】本人：我负责制冷机的测试。"
        "【S2】团队：代码：当温度超过八度时启动制冷机。"
        f"【S3】团队：测试：连续启动{action}三次，断言{counted}次数为一次。"
    )
    selected = choose(body)
    assert "S3" not in {s.label for s in selected.sources}
    assert "加热器" not in selection_task(selected) + selected.question()
    positive = choose(body.replace("加热器", "制冷机"))
    assert len(positive.sources) == 3
    assert "八度" in positive.question() and "一次" in positive.question()


@pytest.mark.parametrize(
    "field,quantity,conflict",
    [("批次号", "一条", True), ("凭证号", "一条", False), ("批次号", "三条", False)],
)
def test_only_the_varying_identity_with_singleton_expectation_needs_challenge(
    field, quantity, conflict
):
    selected = choose(
        "【S1】本人：负责登记去重的测试。"
        f"【S2】团队：代码：登记按{field}去重，命中即返回。"
        f"【S3】团队：测试：不同批次号与相同凭证号，连续登记三次，断言登记记录只有{quantity}。"
    )
    assert len(selected.sources) == 3
    assert selected.check.facts.varying_identity is conflict
    for text in (selection_task(selected), selected.question()):
        assert field in text and quantity in text
        assert ("能否满足预期" in text) is conflict
