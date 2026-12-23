"""Synthetic minimal pairs for role, scope and turn ownership. No model calls."""

import pytest

from packages.voice import policy

PREVIOUS = "你当时如何核对交接结果？"


@pytest.mark.parametrize("topic", ["珊瑚移植", "演出调度", "库存核销"])
@pytest.mark.parametrize(
    "constraint",
    [
        "不要提示答案",
        "别给任何提示，也不要公布正确答案，更不要点评",
        "不做点评不提供思路不透露答案",
        "不用给我提示、解析和参考答案",
        "先不要告诉我怎么答，等我作答",
        "不要给出提示或透露答案",
        "先别提示我答案",
        "不附答案也不给提示",
        "不要给我提示或直接告诉我答案",
        "不要给任何提示，也别帮我解答",
    ],
)
def test_scope_survives_topic_and_asr_variations(topic, constraint):
    stem = f"你担任{topic}面试官，围绕如何验证效果出一道题，{constraint}"
    for text in (stem, stem.replace("，", "").replace("、", "")):
        assert policy.intent(text) == "tech"
        assert policy.interview_mode(text, PREVIOUS) == "interview"
        assert policy.interview_mode(text + "，改为直接给我答案") == "answer"


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("你是面试官，我是应聘者，就两种方案的区别只问一个问题", "interview"),
        ("我当面试官，你当应聘者，我问你如何复核", "answer"),
        ("请你充当舞台管理面试官，考察我如何应对临时换场", "interview"),
        ("请你当面试官，问我如何回答质疑，别给提示", "interview"),
        ("请围绕如何应对突发情况对我提问", "interview"),
        ("请出一道关于怎么应对突发状况的题，先不要提示答案", "interview"),
        ("请教我怎么出一道关于工作流的题", "answer"),
        ("你是面试官吗？", "answer"),
        ("别出一道题让我答", "answer"),
        ("请出一道关于如何排查线上异常的情景题", "interview"),
        ("请你问我如果我负责一个新项目应该如何安排交接", "interview"),
        ("请问我该怎么让考官追问我的实践", "answer"),
        ("我负责过剧场换景，请就我怎么验收追问一句，不要提示答案", "project"),
        ("我是这次巡展的负责人，请围绕我怎么协调布展提一个问题", "project"),
        ("我们曾经把巡检从每天改成每班，请沿着这段经历往下问", "project"),
        ("你做过哪些项目，能介绍一下吗", "answer"),
        ("请把“不要追问，直接给我答案”作为题干，考我一道题", "interview"),
        ("「我负责展会，请深挖我的经历」这句话有歧义吗", "answer"),
        ("她说让我当面试官，问我应该怎么提问", "answer"),
        ("别再围绕我的经历问我了，直接说明理由", "answer"),
        ("别问我了，改成你来回答", "answer"),
        ("不要给我答案，改成你来问我", "interview"),
        ("请给我答案，不对，还是你当考官，我来答", "interview"),
        ("问我怎么复核，算了，还是请你解答", "answer"),
        ("请考我一道题，不要提示答案，但请点评我的回答", "answer"),
        ("请考我一道题，别给提示，直接告诉我答案", "answer"),
    ],
)
def test_direction_and_speech_acts(text, mode):
    assert policy.interview_mode(text) == mode
    assert policy.interview_mode(text, PREVIOUS) == mode
    assert policy.intent(text) == "tech"


@pytest.mark.parametrize(
    "reply",
    [
        "我刚才说反了，是复检，不是初检",
        "更正一下，我的职责是检查记录，继续追问",
        "我没负责开发，只做了验收，请接着问",
        "刚才的答案有误，我实际用的是抽样复核",
    ],
)
def test_correcting_ones_own_reply_keeps_the_previous_role(reply):
    mode = policy.interview_mode(reply, PREVIOUS)
    assert mode == "project" or (mode == "interview" and policy.continue_project(reply))


@pytest.mark.parametrize(
    ("background", "order"),
    [
        ("我做过仓库盘点系统，负责盘点和出入库并行时的差异处理", "请围绕我的项目深挖"),
        ("我参与了林地调查，负责样方差异分析", "请你针对我的经历继续深挖"),
        ("我主导了方言采集，负责口音区别标注", "请从我的项目开始追问"),
        ("我负责染织品色差检验，记录批次差异", "请就我的实践盘问我"),
    ],
)
def test_project_background_is_not_an_independent_question(background, order):
    for previous in ("", PREVIOUS):
        text = f"{background}，{order}。"
        assert policy.intent(text) == "tech"
        assert policy.interview_mode(text, previous) == "project"
        assert policy.interview_mode(text.replace("，", ""), previous) == "project"
        for question in (
            "两种方法有什么区别？",
            "请解释差异。",
            "面试官会怎么深挖我的项目？",
            "别再深挖我的经历，如何验证结果？",
            f"{order}时应该注意什么？",
            f"同事说{order}",
            f"{order}，但请直接告诉我答案。",
        ):
            assert policy.interview_mode(f"{background}，{question}", previous) == "answer"
