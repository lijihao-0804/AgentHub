"""Local rehearsal tests with credited questions, ASGI sockets and synthetic PCM."""

import json

import pytest

from packages.voice import practice, rehearsal
from packages.voice.contracts import VoiceError
from packages.voice.practice_turn import PracticeTurn
from tests.unit.test_voice_interview_transport import EVENT, PCM, READY, _done, _request, until
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_review_v3 import END, deliver, prompt, start

RETRY = "我想重答上一题。"
FIRST = "你如何确定验收范围？"
OLD = "我核对了四十二份底稿。"
PENDING = "如何确认全部底稿的来源？"
REVISED = "只有主管审批，我只复核了三份交接单。"
NEXT = "如何核实交接时间？"
GUIDANCE = "可在交接时更换样本，按同一规则复核。"


def answered():
    return deliver(start(FIRST), OLD, PENDING)[0]


def repeat(state, text=RETRY):
    step = practice.plan(state, text)
    assert step.action == "replay" and not step.finished and not step.concrete
    question = step.reopened.history[-1].question
    return deliver(state, text, question)[0]


@pytest.mark.parametrize(
    "text",
    [
        RETRY,
        "请让我重新回答上一题。",
        "上一题再答一次",
        "我想更正上一题的回答。",
        "我刚才说错了",
        "我说错了",
        "更正一下",
        "上一题我答错了",
        "我想重答上一题，我还没想好。",
    ],
)
def test_replay_withdraws_the_answer_only_on_delivery_and_excludes_unanswered(text):
    state = answered()
    assert state.round == 2 and state.evidence == 1
    original = state.answers[0].question
    step = practice.plan(state, text)
    with pytest.raises(VoiceError):
        practice.advance(state, text, "编造的新题？", step)
    assert state.answers[0].response == OLD
    again = repeat(state, text)
    assert again.round == 1 and again.evidence == 0 and not again.answers
    assert again.history[-1].question == original
    assert repeat(again) == again
    final, spoken = deliver(again, END, "回答得很好。")
    assert "还没有可复盘" in spoken
    assert practice.report(final)["review"] == {"scope": "none", "answered": 0, "rounds": []}
    assert OLD not in str(prompt(again)) and PENDING not in str(prompt(again))


@pytest.mark.parametrize("inline", [True, False])
def test_replacement_keeps_earlier_answers_and_uses_original_question(inline):
    state = start("如何确定交接范围？")
    state, _ = deliver(state, "我按清单分组。", FIRST)
    state, _ = deliver(state, OLD, PENDING)
    anchor = state.answers[1].question
    original = state.answers[0]
    if inline:
        reply = "更正上一题，" + REVISED
    else:
        state = repeat(state)
        assert state.round == 2 and state.answers == (original,)
        assert repeat(state).answers == (original,)
        reply = REVISED
    messages = prompt(state, reply)
    assert json.loads(messages[1]["content"])["previous_question"] == anchor
    assert "四十二" not in str(messages) and "全部底稿" not in str(messages)
    assert "本次重答" in messages[0]["content"]
    assert reply not in repr(practice.plan(state, reply))
    revised, _ = deliver(state, reply, NEXT)
    assert revised.round == 3 and revised.answers[0] == original
    assert revised.answers[-1].response == reply and revised.answers[-1].question == anchor
    assert OLD not in str(prompt(revised)) and REVISED in str(prompt(revised))
    final, _ = deliver(revised, END, GUIDANCE)
    assert practice.report(final)["review"] == {"scope": "session", "answered": 2, "rounds": [1, 2]}


def test_this_question_and_a_gap_never_erase_an_earlier_reply():
    state = answered()
    corrected, _ = deliver(state, "更正这题，" + REVISED, NEXT)
    assert corrected.answers[:-1] == state.answers
    assert corrected.answers[-1].question == state.history[-1].question
    same = repeat(state, "我想重答这题。")
    assert same.round == 2 and same.answers == state.answers
    skipped, _ = deliver(state, "跳过这题。", NEXT)
    after_gap = repeat(skipped)
    assert after_gap.round == 3 and after_gap.answers == state.answers
    assert after_gap.history[-1].question == skipped.history[-1].question


def test_retry_at_question_limit_does_not_consume_a_thirteenth_question():
    state = start("第1批的处理流程？", "fundamentals")
    for number in range(2, 13):
        state, _ = deliver(state, f"依据批次{number - 1}的凭证。", f"第{number}批的处理流程？")
    again = repeat(state)
    assert again.round == 11 and not again.finished and len(again.answers) == 10
    limited, _ = deliver(state, "换个场景再练同一原理。", GUIDANCE)
    assert limited.finished and limited.answers == state.answers and limited.round == 12
    corrected, _ = deliver(again, REVISED, NEXT)
    assert corrected.round == 12 and len(corrected.answers) == 11
    final, _ = deliver(corrected, END, GUIDANCE)
    assert practice.report(final)["review"]["rounds"] == list(range(1, 12))


@pytest.mark.parametrize(
    "text",
    [
        "我不想重答上一题。",
        "同事说我想重答上一题。",
        "“我想重答上一题”是什么意思？",
        "更正上一题是什么意思？",
        "我说的是更正数据，不是换题。",
        "这题需要换个场景考虑。",
        "给我讲一下线程池原理。",
    ],
)
def test_ordinary_or_quoted_text_does_not_reopen(text):
    assert rehearsal.intent(text) is None
    assert practice.plan(answered(), text).reopened is None


def test_refusing_a_retry_is_not_an_answer():
    state = answered()
    after, _ = deliver(state, "我不想重答上一题。", NEXT)
    assert after.answers == state.answers


@pytest.mark.parametrize(
    ("request_text", "action"),
    [("换个场景再练同一原理。", "variant"), ("请用一个反例追问我。", "counterexample")],
)
def test_variation_is_a_question_not_an_answer(request_text, action):
    state = answered()
    step = practice.plan(state, request_text)
    assert step.action == action and not step.concrete
    messages = prompt(state, request_text)
    assert state.history[-1].question in str(messages)
    assert (OLD in str(messages)) == (action == "counterexample")
    assert "不提前透露预测结果" in messages[0]["content"]
    after, _ = deliver(state, request_text, "如果改为验收仪器，如何核实序列号？")
    assert after.round == 3 and after.answers == state.answers
    final, _ = deliver(after, END, GUIDANCE)
    assert practice.report(final)["review"]["rounds"] == [1]


def test_replay_uses_exact_speech_without_model_or_extra_credit(panel):
    event = dict(EVENT, material="", style="project", role="质检员")
    opened = _done(panel, event, answer=FIRST)
    _done(panel, event, text=OLD, answer=PENDING)
    n = len(panel.prompts)
    replay = _done(panel, event, text=RETRY, answer="不应调用模型。")
    assert replay["text"] == opened["text"] == panel.spoken[-1]
    assert replay["practice"]["round"] == 1 and replay["practice"]["evidence"] == 0
    assert len(panel.prompts) == n
    metrics = panel.ledger.finish.await_args.kwargs["metrics"]
    assert not metrics["expert_called"] and metrics["script_matched"]
    assert metrics["usage_complete"] and not metrics["expert_in"]
    _done(panel, event, text=REVISED, answer=NEXT)
    done = _done(panel, event, text=END, answer=GUIDANCE)
    assert "四十二" not in panel.prompts[-1] and "三份交接单" in panel.prompts[-1]
    assert done["practice"]["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert RETRY not in str(panel.ledger.finish.await_args_list)


def test_pending_replay_cannot_resume_with_another_brief():
    state = answered()
    turn = PracticeTurn(prior=state)
    with pytest.raises(VoiceError):
        turn.consent(practice.Brief("另一岗位", "", "project"))
    assert turn.result is None and state.answers[0].response == OLD


def test_cancelled_replay_does_not_withdraw_delivered_reply(panel):
    event = dict(EVENT, material="", style="project", role="质检员")
    _done(panel, event, answer=FIRST)
    _done(panel, event, text=OLD, answer=PENDING)
    panel.provider.text = RETRY
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(event)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "cancel"})
        assert until(ws, "cancelled") == {"type": "cancelled"}
    done = _done(panel, event, text=END, answer=GUIDANCE)
    assert OLD in panel.prompts[-1] and PENDING not in panel.prompts[-1]
    assert done["practice"]["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}


def test_spoiler_is_repaired_before_voice_or_display(panel):
    event = dict(EVENT, material="", style="fundamentals")
    _done(panel, event, answer="线程池还剩一个队列空位，下一次提交会怎样？")
    draft = "答案是入队。你知道原因吗？"
    done = _done(panel, event, text="换个场景再练同一原理。", answer=draft)
    assert done["text"] == panel.spoken[-1]
    assert "入队" not in done["text"] and "图片处理" in done["text"]
    assert done["text"].count("？") == 1
    final = _done(panel, event, text=END, answer=GUIDANCE)
    assert final["practice"]["review"] == {"scope": "none", "answered": 0, "rounds": []}
