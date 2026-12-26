"""Signed synthetic briefs through selection, model projection and final rendering."""

import json
from uuid import uuid4

import pytest

from packages.agent_runtime.turn_material import TurnMaterial, prepare_material, restore_material
from packages.core.project_material import (
    PROJECT_REQUEST,
    cited_probe,
    parse_material,
    select_evidence,
    selection_data,
    selection_task,
)
from packages.model_gateway.contracts import ModelMessage

ROLE = "【S1】本人：我负责通知去重。"
CODE = "【S2】团队：代码：sendOnce 按业务号判重，命中即返回。"
TEST = "【S3】团队：测试：sendOnce 对同一业务号、不同消息号投递两次，断言通知发送一次。"
DRAFT = "【S99】已有测试证明你实现并上线，已跑通。"


def ask(brief, labels, draft=DRAFT):
    scope = select_evidence(parse_material(brief))
    assert [s.label for s in scope.sources] == labels.split()
    run = uuid4()
    material = TurnMaterial(
        run, selection_data(scope), model_task=selection_task(scope), project_source=scope
    )
    original = ModelMessage(role="user", content=PROJECT_REQUEST)
    messages = prepare_material((original,), material, run_id=run)
    assert restore_material(messages, original, material) == (original,)
    projection = str(messages)
    answer = cited_probe(scope, draft)
    assert answer.startswith("".join(f"【{label}】" for label in labels.split()))
    assert answer.count("？") == 1
    for forbidden in ("S99", "已跑通", "已有测试证明", "你实现", "你上线", "sendOnce"):
        assert forbidden not in answer and forbidden not in projection
    return answer, projection


@pytest.mark.parametrize("draft", ["A", "B", DRAFT])
def test_personal_review_only_and_wrong_subject_with_identical_method(draft):
    answer, _ = ask(ROLE + CODE + TEST, "S1 S2 S3", draft)
    assert "测试预期通知发送一次" in answer and "按业务号" in answer
    review, data = ask("【S1】本人：团队实现，我只复核测试。" + CODE + TEST, "S1", draft)
    assert "复核" in review and "判重" not in review + data
    wrong = TEST.replace("通知", "账单")
    answer, data = ask(ROLE + CODE + wrong, "S1 S2", draft)
    assert "验证" in answer and "账单" not in data + answer
    assert "测试预期" not in answer


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("key,signal", [("业务号", "是否命中"), ("消息号", "满足")])
def test_key_change_and_absent_assertion(typed, key, signal):
    code, test = CODE.replace("业务号", key), TEST
    if not typed:
        code, test = code.replace("代码：", ""), test.replace("测试：", "")
    answer, _ = ask(ROLE + code + test, "S1 S2 S3")
    assert all(part in answer for part in ("同一业务号", "不同消息号", "按" + key, signal))
    missing, _ = ask(ROLE + code, "S1 S2")
    assert "验证" in missing and "测试" not in missing and "S3" not in missing


@pytest.mark.parametrize(
    "rule,setup,assertion,expected,signal",
    [
        ("以请求编号为幂等键", "同一请求号调用三次", "库存扣减两次", "调用三次", "是否命中"),
        ("按业务键去重", "不同业务键提交3次", "库存更新3次", "提交3次", "满足"),
        (
            "判重键为订单号",
            "订单号相同，消息号不同，三次请求",
            "库存扣除一次",
            "请求三次",
            "是否命中",
        ),
        ("按事件号判重", "同一业务号连续投递四次", "库存写入一次", "投递四次", "核实"),
    ],
)
def test_key_relation_and_effect_are_independent(rule, setup, assertion, expected, signal):
    answer, _ = ask(
        f"【S8】本人：我负责库存幂等。【S9】团队：测试：{setup}，断言{assertion}。"
        f"【S4】非本人：代码：applyOnce {rule}。",
        "S8 S9 S4",
    )
    assert all(part in answer for part in (expected, "测试预期" + assertion, signal))
    assert "通知" not in answer
    assert "applyOnce" not in answer


def test_complete_repository_guard_and_method_question_take_precedence():
    question = "怎样核实不同消息号下的判重条件仍能满足发送次数预期？"
    role = "【S1】本人：我负责通知发送去重。"
    code = "【S2】团队：代码：通知去重当消息号命中时直接返回。"
    test = "【S3】团队：测试：使用同一业务号和不同消息号投递两次，断言通知发送一次。"
    output, data = ask(role + code + test, "S1 S2 S3", question)
    assert output.endswith(question) and "按测试预期" in output
    for term in ("通知去重当消息号命中", "使用同一业务号和不同消息号投递两次", "通知发送一次"):
        assert term in data and term in output
    wrong, _ = ask(role + code + test.replace("通知", "账单"), "S1 S2 S3")
    assert "关联待核实" in wrong and "是否相关" in wrong
    missing, _ = ask(role + code, "S1 S2")
    assert "写入次数" in missing and "测试预期" not in missing


@pytest.mark.parametrize("draft", [DRAFT, "如何用对照输入核实最终结果？"])
def test_review_can_verify_a_complete_link_without_taking_credit(draft):
    role = "【S1】本人：团队实现，我只复核测试。"
    code = "【S2】团队：代码：通知去重当业务号命中时直接返回。"
    setup = "使用同一业务号和不同消息号投递两次"
    test = f"【S3】团队：测试：{setup}，断言通知发送一次。"
    output, prompt = ask(role + code + test, "S1 S2 S3", draft)
    data = json.loads(selection_data(select_evidence(parse_material(role + code + test))))
    assert data["kinds"] == ["职责", "代码", "测试"]
    assert [item["steps"] for item in data["evidence"]] == [
        ["团队实现", "复核测试"],
        ["通知去重当业务号命中时直接返回"],
        [setup, "断言通知发送一次"],
    ]
    assert data["hypothesis"] == "通知去重当业务号命中"
    assert data["observation"] == "通知发送一次"
    for text in (output, prompt):
        assert "只讨论验证范围，不推定实现归属" in text
    assert output.index("按测试预期") < output.index(data["hypothesis"]) < output.index(setup)
    assert output.index(setup) < output.index(data["observation"])
    assert output.endswith("怎样核实该用例与所述职责是否相关？")
    partial, _ = ask(role + code, "S1")
    assert "复核" in partial and "业务号" not in partial


def test_native_counted_example_retains_its_input_order_and_units():
    answer, _ = ask(
        "【S8】本人：我负责库存幂等。【S9】团队：测试：订单号相同，消息号不同，三次请求，"
        "断言库存扣除一次。【S4】非本人：代码：判重键为订单号。",
        "S8 S9 S4",
    )
    for term in (
        "按测试预期",
        "判重键为订单号",
        "订单号相同",
        "消息号不同",
        "三次请求",
        "库存扣除一次",
    ):
        assert term in answer


@pytest.mark.parametrize(
    "invalid",
    [
        "同一业务号投递三次，未断言通知发送一次",
        "同一业务号投递至少三次，断言通知发送一次",
        "同一业务号投递两次，断言通知发送次数<=1",
        "同一业务号、不同业务号投递两次，断言通知发送一次",
        "同一业务号投递两次，断言通知发送一次。更正，断言已撤回",
        "同一业务号投递两次，断言账单发送一次，通知发送一次",
    ],
)
def test_do_not_invent_an_exact_effect(invalid):
    answer, _ = ask(ROLE + CODE + "【S7】团队：测试：" + invalid, "S1 S2")
    assert "验证" in answer and "预期" not in answer


def test_use_corrected_rule_and_skip_an_unrelated_topic():
    corrected = CODE + "更正，按消息号判重。"
    wrong = TEST.replace("通知", "账单").replace("S3", "S6")
    answer, data = ask(ROLE + wrong + corrected + TEST, "S1 S2 S3")
    assert "按消息号" in answer and "账单" not in data + answer
    answer, _ = ask(ROLE + CODE + TEST.replace("、不同消息号", ""), "S1 S2 S3")
    assert "不同消息号" not in answer
