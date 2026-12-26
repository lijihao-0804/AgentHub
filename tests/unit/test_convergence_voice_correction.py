"""DEV06: drive the real project turn with offline, deliberately misleading drafts."""

import json

import pytest

from packages.core.project_material import PROJECT_REQUEST
from packages.voice.practice import Brief, plan
from packages.voice.practice_turn import PracticeTurn
from packages.voice.project_probes import improve_probe, source_follow_up

BRIEF = Brief(
    "运营",
    "【S1】待确认：一次活动复盘提到观众入场等候时间缩短了。"
    "【S2】团队：当时同时调整了分流指示牌和检票窗口的开放安排。"
    "【S3】待确认：记录没有区分场次，也没有列出调整前后的等候时长或具体分工。",
    "project",
)
DRAFT = "你为什么主导设计并决定上线？"


def exchange(prior, text):
    turn = PracticeTurn(prior=prior)
    turn.consent(BRIEF)
    step = plan(turn.state, text)
    messages = turn.messages(text, step, [])
    question = turn.complete(text, DRAFT, step)
    assert turn.result.history[-1].question == question
    return turn.result, question, messages


def three_turns(role, short):
    first, opening, _ = exchange(None, PROJECT_REQUEST)
    second, check, _ = exchange(first, role)
    third, follow, messages = exchange(second, short)
    assert json.loads(messages[1]["content"])["previous_question"] == check
    packet = json.loads(messages[-1]["content"])
    assert packet["history"] == [{"asked": opening, "reply": role}]
    assert packet["question"] == short
    assert follow not in (opening, check)
    assert not any(word in check + follow for word in ("主导", "决定", "上线", "检票"))
    if "更正" in role:
        assert not second.use_material and not third.use_material
        assert not packet["material"]
    return check, follow


@pytest.mark.parametrize("short", ["是的", "对。", "嗯，是的！", "没错", "确实是"])
def test_same_confirmation_preserves_distinct_personal_steps(short):
    for role, task, denied in (("我设计", "设计", "验收"), ("更正，我只验收", "验收", "设计")):
        check, follow = three_turns(role, short)
        assert task in check and task in follow
        assert denied not in check + follow


@pytest.mark.parametrize("short", ["不", "不是", "不对。", "没有", "并非如此"])
def test_denial_reopens_scope_without_reverting_to_the_brief(short):
    check, follow = three_turns("更正，不是我设计，我只负责验收。", short)
    assert "验收" in check and "设计" not in check
    assert "本人" in follow and "验收" not in follow and "设计" not in follow


def test_only_adjacent_closed_question_can_resolve_confirmation():
    check = source_follow_up((), "本人参与测试", (), "")
    assert "测试" in check
    for asked in ((), (check, "哪项记录可核查？"), ("同事说：" + check,)):
        assert "测试" not in source_follow_up((), "是的", asked, DRAFT)
    for reply in ("是的？", "是的，但只是设想", "不确定"):
        assert "测试" not in source_follow_up((), reply, (check,), DRAFT)


def test_unlabelled_probe_never_combines_old_material_and_current_correction():
    def ask(text, asked):
        return improve_probe(
            DRAFT, material="我负责设计", candidate=text, asked=asked, opening=False
        )

    first = ask("我设计", ())
    check = ask("更正，我仅负责复核", (first,))
    follow = ask("没错", (first, check))
    assert "复核" in check and "复核" in follow
    assert "设计" not in check + follow
    for text, asked in (
        ("我没有参与设计", (first,)),
        ("不确定", (first, check)),
        ("没错", (first, check, "能说明记录来自哪里吗？")),
    ):
        question = ask(text, asked)
        assert not any(task in question for task in ("设计", "复核", "主导"))


@pytest.mark.parametrize(
    "middle",
    [
        "更正，我只验收。",
        "更正，我只验收，并非我设计，也没有决定上线。",
        "更正，不是我设计，我只负责验收。",
        "我没有参与设计，只承担验收。",
        "更正，实际为1.5克，并非15克。",
    ],
)
def test_middle_correction_survives_real_three_turn_preview(middle):
    reply = "我设计。" + "甲" * 112 + middle + "乙" * 114 + "后续记录。"
    first, opening, _ = exchange(None, PROJECT_REQUEST)
    second, check, _ = exchange(first, reply)
    _, _, messages = exchange(second, "是的")
    assert json.loads(messages[1]["content"])["previous_question"] == check
    packet = json.loads(messages[-1]["content"])
    [pair] = packet["history"]
    assert pair["asked"] == opening and packet["question"] == "是的"
    preview = pair["reply"]
    assert middle in preview and len(preview) <= 160
    assert "我设计。" not in preview and "后续记录" not in preview
    assert preview.strip("…") in reply
    assert second.history[-2].response == reply


def test_latest_repair_replaces_earlier_role_without_splicing():
    latest = "纠正一下，我只验收，未参与设计。"
    reply = "我设计。更正，我负责开发。" + "甲" * 86 + latest + "乙" * 165
    first, _, _ = exchange(None, PROJECT_REQUEST)
    second, _, _ = exchange(first, reply)
    _, _, messages = exchange(second, "没错")
    [pair] = json.loads(messages[-1]["content"])["history"]
    assert pair["reply"].strip("…") == latest
    assert len(pair["reply"]) <= 160
