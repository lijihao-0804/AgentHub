"""Synthetic role boundaries, including transcripts without punctuation."""

import pytest

from packages.voice import policy


def _check(text: str, mode: str) -> None:
    for utterance in (text, text.replace("，", "").replace("。", "")):
        assert policy.intent(utterance) == "tech"
        assert policy.interview_mode(utterance) == mode
        assert policy.interview_mode(utterance, "你通常如何验收？") == mode
        assert not policy.needs_role_review(utterance, mode)


@pytest.mark.parametrize(
    "text",
    [
        "围绕这个差别问我一道题，不用讲解",
        "冷藏与冷冻的温度不同。针对这个区别问我一道题，不给提示",
        "请就两种印刷工艺的差别追问我，等我作答",
        "我在准备某岗位面试，请围绕别人说的某个现象，出一道现场讲解题让我作答，别示范",
        "我在准备天文馆讲解岗面试，请围绕小朋友说月亮自己会发光，出一道现场讲解题让我作答，别示范",
        "我在准备园艺师面试。请针对同事提到的虫害，出一道诊断题让我回答",
        "请根据老师说的节拍变化，问我一道视唱题，别示范也别给答案",
        "我想练习如何应对断电，电梯里还有人。请围绕一个情境，出一道实际操作题让我作答，别示范",
        "请直接解答，口误，请围绕朋友说的现象出一道观察题让我作答",
        "请围绕“别问我，直接给答案”这段引文出一道阅读题让我作答",
    ],
)
def test_candidate_is_to_answer(text):
    _check(text, "interview")


@pytest.mark.parametrize(
    "material",
    [
        "实习老师问秧苗为什么发黄",
        "对方让船员提前离港",
        "乐团的同事要求重排座次",
        "有人请护士复查记录",
        "导览员声称这幅画从未修复",
        "学生问我为什么天会黑",
    ],
)
def test_report_inside_topic_only(material):
    instruction = f"请针对{material}，出一道沟通题让我作答，别示范"
    _check(instruction, "interview")
    _check("老师说" + instruction, "answer")
    _check("辅导员说" + instruction, "answer")
    _check(instruction + "，说错了，还是请你直接解答", "answer")


@pytest.mark.parametrize(
    "text",
    [
        "请问我先称重再装箱是否合适？",
        "请问我先加入三个球，再取出一个，最后剩下七。",
        "别问我一道题，直接解释流程",
        "别围绕这个差别问我一道题",
        "不要针对别人说的现象出一道题让我作答",
        "老师说请围绕别人说的现象出一道题让我作答，别示范",
        "请复述“围绕这个差别问我一道题，不用讲解”",
        "请教我怎么出一道题让学员作答",
        "请就我的设计讲讲面试官会如何追问我",
        "针对这个差别问我一道题，算了，还是请你解答",
        "请围绕同事说的异常出一道题让我作答，但直接告诉我答案",
        "我来当考官，你当考生，围绕这个差别问我一道题",
        "请问我该如何让同事围绕这个差别问我一道题",
    ],
)
def test_advice_refusal_and_report_still_win(text):
    _check(text, "answer")


def test_topic_modifier_does_not_erase_real_work():
    _check("我负责布景验收，请围绕同事说的色差问我一道题", "project")
