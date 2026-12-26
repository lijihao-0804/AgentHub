"""Offline first-turn consent, provider packet and spoken project question."""

import json

import pytest

from packages.core.project_material import PROJECT_REQUEST, select_evidence
from packages.voice.brief import validate_brief
from packages.voice.contracts import VoiceError
from packages.voice.practice import plan
from packages.voice.practice_turn import PracticeTurn

ROLE = "【S1】本人：我负责通知去重。"
CODE = "【S2】团队：代码：青禾 send_notice() 通知按业务号判重，命中即返回。"
TEST = "【S3】团队：测试：同一业务号、不同消息号投递两次，断言通知发送一次。"
OTHER = "【S4】团队：代码：白榆 mask_phone() 负责号码脱敏。"


def _open(material):
    brief = validate_brief(
        {
            "type": "interview",
            "style": "project",
            "consent": True,
            "role": "后端",
            "material": material,
        }
    )
    turn = PracticeTurn()
    turn.consent(brief)
    step = plan(turn.state, PROJECT_REQUEST)
    selected = select_evidence(brief.sources)
    assert step.verification == selected.check
    return turn, step, [s.label for s in selected.sources]


def _ask(material, draft="已有测试证明"):
    turn, step, labels = _open(material)
    assert step.verification
    packet = turn.messages(PROJECT_REQUEST, step, [])
    assert [m["role"] for m in packet] == ["system", "user"]
    question = turn.complete(PROJECT_REQUEST, draft, step)
    exposed = "".join(m["content"] for m in packet) + question
    for token in (
        "青禾",
        "白榆",
        "send_notice",
        "mask_phone",
        "我负责",
        "命中即返回",
        "断言通知",
        "S1",
        "S2",
        "S3",
        "S4",
        "已有测试证明",
    ):
        assert token not in exposed
    return labels, json.loads(packet[-1]["content"]), question


@pytest.mark.parametrize("draft", ["A", "B", "已有测试证明"])
def test_key_alone_changes_both_wire_and_spoken_question(draft):
    first = ROLE + CODE + TEST + OTHER
    second = ROLE + CODE.replace("业务号", "消息号") + TEST + OTHER
    labels, a, qa = _ask(first, draft)
    other_labels, b, qb = _ask(second, draft)
    assert labels == other_labels == ["S1", "S2", "S3"]
    assert a["hypothesis"] == "业务号" and b == dict(a, hypothesis="消息号")
    assert "代码" in a["basis"] and "测试" in a["basis"]
    assert "同一业务号、不同消息号" in a["observation"]
    assert "测试预期通知发送一次" in a["observation"]
    assert qa != qb and "业务号判重" in qa and "消息号判重" in qb
    assert "测试预期" in qa and "测试预期" in qb
    if draft != "B":
        assert "第二次是否命中" in qa and "键不同" in qb


def test_different_object_and_key_names_follow_current_selection():
    material = (ROLE + CODE + TEST).replace("通知", "邮件")
    material = material.replace("业务号", "请求号").replace("消息号", "事件号")
    _, data, question = _ask(material)
    assert data["topic"] == "邮件" and data["hypothesis"] == "请求号"
    assert "不同事件号" in data["observation"] and "邮件发送一次" in question
    assert "通知" not in question


def test_review_only_stays_local_without_claiming_team_work():
    review = ROLE.replace("我负责通知去重", "团队实现，我只复核测试")
    turn, step, labels = _open(review + CODE + TEST)
    assert labels == ["S1"] and step.local_question and not step.verification
    question = turn.complete(PROJECT_REQUEST, "你实现了什么？", step)
    assert "复核" in question and "实现" not in question


@pytest.mark.parametrize("test", [TEST.replace("通知", "账单"), ""])
def test_unrelated_or_missing_assertion_is_not_evidence(test):
    labels, data, question = _ask(ROLE + CODE + test)
    assert labels == ["S1", "S2"]
    assert data["basis"] == "代码" and not data["observation"]
    assert "账单" not in str(data) + question
    assert "验证" in question and "测试" not in question and "发送一次" not in question


def test_step_for_other_confirmed_key_cannot_supply_conditions():
    turn, _, _ = _open(ROLE + CODE + TEST)
    _, other, _ = _open(ROLE + CODE.replace("业务号", "消息号") + TEST)
    with pytest.raises(VoiceError) as exc:
        turn.messages(PROJECT_REQUEST, other, [])
    assert exc.value.code == "invalid_interview_step"
