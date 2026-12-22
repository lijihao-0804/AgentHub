"""Synthetic routing pairs. No classifier, catalog or live provider required."""

import json

import pytest

from packages.voice import policy

PREVIOUS = "这次交付里你负责哪一部分？"


@pytest.mark.parametrize(
    "text",
    [
        "我牵头做了社区助餐排班，你来追问吧",
        "我在船厂负责过焊缝复检，接着问我",
        "请围绕我的舞台灯光实习经历提问",
        "我参与了茶园防霜改造，你想从哪里开始问",
        "我带队完成了博物馆藏品盘点，请往下问",
        "当面试官，针对我策划的公益募捐活动提问，别透露答案",
        "我之前接手过一批退货纠纷，能不能深挖一下",
        "我做过农机租赁调度，你最想先问什么",
    ],
)
def test_experience_and_invitation(text):
    assert policy.intent(text) == "tech"
    assert policy.interview_mode(text) == "project"
    assert policy.interview_mode(text, PREVIOUS) == "project"


@pytest.mark.parametrize(
    "text",
    [
        "项目先放一边，改问操作系统",
        "别再深挖我的项目了，考考我网络协议",
        "换一道供应链风险管理的场景题",
        "现在切到质量管理",
        "不要出算法题，来道并发基础题，不要给答案",
        "不聊项目了，问我一道非算法题",
        "下一题请考我事务和锁的区别",
        "刚才说错了，改问容器调度",
        "别再考我算法，改问网络基础",
        "你当面试官问我一道质量控制题",
        "请考我仓储，口误，物流",
    ],
)
def test_change_subject_breaks_project_inheritance(text):
    assert policy.intent(text) == "tech"
    assert policy.interview_mode(text, PREVIOUS) == "interview"
    assert not policy.continue_project(text)


@pytest.mark.parametrize(
    "text",
    [
        "我把仓库改成双人复核了",
        "我们先切换到离线模式再对账",
        "我说错了，我负责的是验货，不是采购",
        "刚才口误，实际上是按批次复检",
        "我在后台负责整理单据，请继续追问",
    ],
)
def test_correction_or_implementation_is_not_a_topic_change(text):
    mode = policy.interview_mode(text, PREVIOUS)
    assert mode == "project" or (mode == "interview" and policy.continue_project(text))
    original = policy.expert_messages(text, [], mode="project")[-1]["content"]
    assert json.loads(original)["question"] == policy.normalize(text)


@pytest.mark.parametrize(
    "text",
    [
        "班主任问我做过哪些志愿活动，我怎么回答",
        "老师追问我负责的演出为什么延期",
        "面试官曾问我是否真的参与过项目",
        "不要再追问我负责的系统，请直接讲原理",
        "我负责的活动不方便透露，别再深挖",
        "别考我，直接纠正这句话",
        "考官问我什么是非算法题",
        "请问我的实习经历怎么写",
        "都用了唯一编号，岂不是一定不会重复收费",
        "只要有备份就能保证零丢失，对吧",
        "签过字就永远不能改了，没错吧",
        "不是延迟越小吞吐就越高吗",
        "每个任务都会立即拿到资源，这个前提成立吗",
        "帮我找个反例，别当面试官",
        "我做过现场检修，你觉得我哪里说错了",
        "请考我仓储，不对我是说解释库存周转率",
        "别考我了，直接解释库存周转率",
    ],
)
def test_reported_speech_refusal_review_or_claim_goes_to_answer(text):
    assert policy.intent(text) == "tech"
    assert policy.interview_mode(text) == "answer"
    assert policy.interview_mode(text, PREVIOUS) == "answer"


@pytest.mark.parametrize("text", ["我不想回答", "这题我不方便透露", "不要再追问了"])
def test_refusal_without_another_task(text):
    assert policy.intent(text) == "control"
    assert "停" in policy.simple_answer(text, "control")


def test_spoken_change_of_mind_only_affects_routing():
    text = "请考我网络，口误了，我是说请暂停"
    assert policy.intent(text) == "control"
    assert "停" in policy.simple_answer(text, "control")
    assert policy.interview_mode("请暂停，不对我是说考我网络") == "interview"
