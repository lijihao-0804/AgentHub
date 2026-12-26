"""P0 review provenance, using only synthetic questions and replies."""

import json
from dataclasses import replace

import pytest

from apps.api.voice_interview import InterviewQuestions
from packages.voice import continuation, practice
from packages.voice.contracts import VoiceError
from packages.voice.practice_turn import PracticeTurn
from tests.unit.test_voice_interview import grant
from tests.unit.test_voice_review_v3 import END, deliver, prompt, start

GUIDANCE = "可以把交接记录和复核记录逐项比对。下次替换一个样本，核实结论是否仍然成立。"


def review(state, text=END, draft=GUIDANCE):
    turn = PracticeTurn(prior=state)
    turn.consent(state.brief)
    step = practice.plan(state, text)
    messages = turn.messages(text, step, [])
    packet = json.loads(messages[-1]["content"])
    spoken = turn.complete(text, draft, step)
    return packet, practice.report(turn.result)["review"], spoken


def test_review_retains_full_middle_and_pairs_by_original_question_number(caplog):
    question = "原始记录" + "甲" * 96 + "由谁批准入库" + "乙" * 96 + "？"
    # The first response's middle is absent from the normal 160-character preview.
    middle = "审批由主管负责，我并未签字。我只抽检了12.5%的样本，没有批准整批。"
    response = "丙" * 112 + middle + "丁" * 112
    state, _ = deliver(start(question), response, "待跳过的第二问？")
    assert middle not in str(prompt(state, "继续。"))
    state, _ = deliver(state, "跳过这题。", "第三批如何清点？")
    state, _ = deliver(state, "我按批号核对了装箱单。", "第四批如何交接？")
    state, _ = deliver(state, "请再解释一下。", "这里指的是双方签收。")
    state, _ = deliver(state, "我不知道。", "第五批如何抽查？")
    state, _ = deliver(state, "逐件和出库凭证比对。", "待答的第六问？")
    packet, receipt, _ = review(state)
    assert packet["history"] == [
        {"asked": question, "reply": response},
        {"asked": "第三批如何清点？", "reply": "我按批号核对了装箱单。"},
        {"asked": "第五批如何抽查？", "reply": "逐件和出库凭证比对。"},
    ]
    assert packet["material"] == packet["role"] == packet["question"] == ""
    assert receipt == {"scope": "session", "answered": 3, "rounds": [1, 3, 5]}
    assert middle not in repr(state) + repr(state.answers) + str(receipt) + caplog.text


def test_mid_answer_correction_removes_prior_claim_and_refuses_team_credit():
    state, _ = deliver(start(), "我独自审核了87批样本。", "如何核验？")
    reply = "甲" * 110 + "更正，87批由同事审核，我只复核了3批，不是全部。" + "乙" * 110
    state, _ = deliver(state, reply, "具体交接时间？")
    packet, receipt, spoken = review(state, draft="审核完成87批。")
    assert packet["history"] == [{"asked": "如何核验？", "reply": reply}]
    assert "独自" not in str(packet)
    assert "87" not in spoken and "交接" in spoken
    assert receipt == {"scope": "latest", "answered": 1, "rounds": [2]}


def test_rejected_multi_question_draft_reports_local_fallback_scope():
    state, _ = deliver(start(), "我核对了两份交接单。", "如何确认误差范围？")
    state, _ = deliver(state, "误差并非15%，实际不到2%。", "谁做的复测？")
    packet, receipt, spoken = review(state, draft="实测误差为15%。")
    assert len(packet["history"]) == 2 and "15%" not in spoken
    assert receipt == {"scope": "latest", "answered": 2, "rounds": [2]}


@pytest.mark.parametrize(
    "text",
    [
        "继续",
        "请继续提问。",
        "我还没想好。",
        "不知道",
        "下一题",
        "我不知道，跳过这题。",
        "我答不上来。",
        "请给个提示",
        "什么是线程池？",
    ],
)
def test_last_question_control_never_enters_the_review_as_a_reply(text):
    state, _ = deliver(start(), "我核对验收单。", "尚未答复的问题？")
    last = replace(state, round=12)
    packet, receipt, _ = review(last, text)
    assert packet["question"] == ""
    assert "尚未" not in str(packet) and text not in str(packet)
    assert receipt == {"scope": "latest", "answered": 1, "rounds": [1]}


def test_no_answer_or_withdrawn_topic_means_no_evidence():
    state, _ = deliver(start(), "我核对了入库单。", "如何复查？")
    state, _ = deliver(state, "忘掉之前的项目，换个话题。", "如何确定抽检比例？")
    packet, receipt, spoken = review(state)
    assert not packet["history"] and "入库" not in str(packet)
    assert receipt == {"scope": "none", "answered": 0, "rounds": []}
    assert "还没有可复盘" in spoken


@pytest.mark.parametrize("fill", ["问", "x", '"'])
def test_review_admits_the_full_serialized_packet_above_the_old_character_cutoff(fill):
    state = practice.PracticeState(practice.Brief("质检员", "", "project"))
    for i in range(12):
        text = "开始面试" if not i else f"答复{i}" + "答" * 295
        state = practice.advance(
            state, text, f"问题{i + 1}" + fill * 315 + "？", practice.plan(state, text)
        )
    reply = "答" * 125 + "我未批准这批，主管核实了18件。" + "尾" * 125
    packet, receipt, _ = review(state, reply)
    assert packet["question"] == reply and len(packet["history"]) == 11
    assert packet["history"][0] == {
        "asked": "问题1" + fill * 315 + "？",
        "reply": "答复1" + "答" * 295,
    }
    assert receipt == {"scope": "session", "answered": 12, "rounds": list(range(1, 13))}


def test_twelve_extended_replies_over_budget_keep_only_the_intact_last_pair():
    state = practice.PracticeState(practice.Brief("质检员", "", "project"))
    for i in range(12):
        text = "开始面试" if not i else "我继续说，" + "乙" * 292
        question = f"问题{i + 1}" + "问" * 315 + "？"
        state = practice.advance(state, text, question, practice.plan(state, text))
        part = f"第{i + 1}批" + "甲" * 284 + "，我还没说完。"
        state = practice.advance(state, part, continuation.WAIT, practice.plan(state, part))
    reply = "我继续说，我未批准这批，主管核实了18件。" + "尾" * 270
    packet, receipt, _ = review(state, reply)
    assert packet["history"] == [] and "第12批" in packet["question"]
    assert "我未批准这批，主管核实了18件。" in packet["question"]
    assert receipt == {"scope": "latest", "answered": 12, "rounds": [12]}


def test_no_partial_review_when_even_the_last_pair_is_rejected(monkeypatch):
    state, _ = deliver(start(), "我核对过数量。", "如何核对？")
    state, _ = deliver(state, "我盘点了库存。", "如何复查？")
    attempts = []

    def reject(*args, **kwargs):
        attempts.append(kwargs.get("review"))
        raise VoiceError("context_budget")

    monkeypatch.setattr(practice.policy, "_admit", reject)
    with pytest.raises(VoiceError, match="context_budget"):
        review(state)
    assert attempts == [True, True] and not state.finished


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["discard", "finish", "close"])
async def test_panel_cleanup_drops_answers_and_rejects_late_publication(action):
    slots = InterviewQuestions()
    owner = grant()
    panel, _ = slots.begin(owner)
    state, _ = deliver(start(), "我核对了样品编号。", "是否异常？")
    slots.finish_practice(owner.thread_id, panel, state)
    assert panel.practice.answers[0].response == "我核对了样品编号。"
    if action == "discard":
        slots.discard(owner.thread_id)
    elif action == "finish":
        final, _ = deliver(state, END, GUIDANCE)
        slots.finish_practice(owner.thread_id, panel, final)
    else:
        slots.close()
    slots.finish_practice(owner.thread_id, panel, state)
    assert panel.practice is None and panel.timer.cancelled()
    fresh, _ = slots.begin(owner)
    assert fresh.practice is None
    slots.close()


@pytest.mark.parametrize(
    ("reply", "draft"),
    [
        ("我只传递结果，最终签字的是主管。", "你批准了整批入库。"),
        ("我测得的是-12.5%。", "测得的结果为12.5%。"),
        ("等待时间是12毫秒。", "等待时间为12秒。"),
    ],
)
def test_spoken_review_cannot_promote_authority_or_flip_sign_and_unit(reply, draft):
    state, _ = deliver(start(), reply, "如何重测？")
    packet, receipt, spoken = review(state, draft=draft)
    assert packet["history"][0]["reply"] == reply
    assert spoken != draft and receipt["rounds"] == [1]


def test_a_short_number_and_denial_still_answer_their_questions():
    state, _ = deliver(start("复核了多少份？"), "12", "有权决定放行吗？")
    state, _ = deliver(state, "没有", "谁批准放行？")
    packet, receipt, _ = review(state)
    assert [entry["reply"] for entry in packet["history"]] == ["12", "没有"]
    assert receipt == {"scope": "session", "answered": 2, "rounds": [1, 2]}
