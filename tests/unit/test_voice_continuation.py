"""Only an explicit same-panel continuation can turn a fragment into evidence."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from apps.api.coach_revocation import revoke_subscribers
from packages.voice import continuation, practice
from packages.voice.contracts import VoiceError
from tests.unit.test_voice_interview_transport import EVENT, PCM, READY, _done, _request, until
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_review_v3 import END, deliver, prompt, start

BRIEF = dict(EVENT, role="质检员", style="project", material="")
FIRST = "这次验收中你负责哪一步？"
NEXT = "你如何复查异常记录？"
REVIEW = "下次用异常样本检验复核流程。"
MARKER = "审批由主管负责，我只核对了十二份交接单"
HOLD = MARKER + "，我还没说完。"
MORE = "我接着说，我还复核了异常记录。"


def pause(state, text=HOLD):
    step = practice.plan(state, text)
    assert step.action == "pause" and not step.finished and not step.concrete
    assert MARKER not in repr(step)
    with pytest.raises(VoiceError):
        practice.messages(state, text, step, [])
    with pytest.raises(VoiceError):
        practice.advance(state, text, NEXT, step)
    paused = deliver(state, text, continuation.WAIT)[0]
    assert paused.history == state.history and paused.answers == state.answers
    assert practice.report(paused) == {**practice.report(state), "continuing": True}
    return paused


@pytest.mark.parametrize(
    "signal",
    ["我还没说完。", "我还没有回答完", "我还没讲完呢，先别评价。", "我还没说完，先别换题。"],
)
def test_wait_is_not_an_answer_and_never_exposed_in_a_review(signal):
    prior, _ = deliver(start(), "我按编号复核。", FIRST)
    held = pause(prior, MARKER + "，" + signal)
    assert held.partial == MARKER and MARKER not in repr(held)
    assert MARKER not in str(prompt(held)) and FIRST not in str(prompt(held))
    final, _ = deliver(held, END, REVIEW)
    assert final.partial is None and "continuing" not in practice.report(final)
    assert practice.report(final)["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}


@pytest.mark.parametrize(
    "prefix",
    [
        "继续说，",
        "我继续回答这题，",
        "接着说，",
        "我接着说，",
        "继续刚才的回答，",
        "我继续同题，",
        "我接着回答刚才的问题，",
    ],
)
def test_resume_preserves_ownership_and_numbers_once(prefix):
    held = pause(start(FIRST))
    reply = prefix + "我还复核了异常记录。"
    messages = prompt(held, reply)
    assert json.loads(messages[1]["content"])["previous_question"] == FIRST
    combined = json.loads(messages[-1]["content"])["question"]
    assert combined.count(MARKER) == 1 and "复核了异常记录" in combined
    assert "没说完" not in combined and prefix not in combined
    answered, _ = deliver(held, reply, NEXT)
    assert answered.round == 2 and answered.evidence == 1 and answered.partial is None
    assert answered.answers[0].response == combined
    assert len(answered.answers) == 1 and answered.answers[0].question == FIRST
    assert combined in str(prompt(answered))


def test_bare_resume_and_repeated_pause_never_duplicate_a_claim():
    state = pause(start(FIRST), "我还没说完。")
    assert state.partial == ""
    state = pause(state, "我接着说，" + HOLD)
    for control in ("继续。", "我接着说。", "我还没说完。", "我接着说，我还没说完。"):
        assert pause(state, control) == state
    again = pause(state, "继续，复核也由我负责，我还没说完。")
    assert again.partial.count(MARKER) == 1 and "复核" in again.partial
    final, _ = deliver(again, END, REVIEW)
    assert practice.report(final)["review"] == {"scope": "none", "answered": 0, "rounds": []}


def test_correction_replaces_only_unfinished_reply():
    answered, _ = deliver(start(), "我按编号归档。", FIRST)
    partial = pause(answered)
    for prefix in ("我接着说，更正一下，", "更正，"):
        correction = prefix + "我只抽检了三份交接单，没有审批。"
        assert "十二份" not in str(prompt(partial, correction))
        revised, _ = deliver(partial, correction, NEXT)
        assert revised.answers[0] == answered.answers[0]
        assert revised.answers[-1].number == 2
        packet = str(prompt(revised))
        assert "三份" in packet and "没有审批" in packet and "十二份" not in packet


@pytest.mark.parametrize(
    "text", ["跳过这题。", "我只核对了一份登记表。", "换个话题。", "请给个提示。"]
)
def test_no_implicit_splice_or_cross_question_carry(text):
    held = pause(start(FIRST))
    assert MARKER not in str(prompt(held, text))
    state, _ = deliver(held, text, NEXT)
    assert state.partial is None and MARKER not in str(prompt(state, MORE))


def test_explicit_cancel_keeps_question_without_giving_credit():
    state = pause(start(FIRST))
    after, _ = deliver(state, "取消刚才的续答。", continuation.DISCARD)
    assert after == start(FIRST)
    assert MARKER not in str(prompt(after, MORE))


@pytest.mark.parametrize(
    "text",
    [
        "我早就说完了。",
        "别人说我还没说完。",
        "“我还没说完”是什么意思？",
        "我不是说我还没说完。",
        "我还没说完工时间，随后补了记录。",
    ],
)
def test_non_commands_do_not_arm_a_pending_reply(text):
    assert practice.plan(start(), text).action != "pause"


def test_twelfth_can_pause_and_resume_without_an_unanswered_thirteenth():
    state = start(FIRST, "fundamentals")
    for n in range(2, 13):
        state, _ = deliver(state, f"核对第{n - 1}批的交接记录。", f"第{n}批如何交接？")
    held = pause(state)
    final, _ = deliver(held, MORE, REVIEW)
    assert final.finished and final.round == 12 and len(final.answers) == 12
    assert MARKER in final.answers[-1].response and "异常记录" in final.answers[-1].response


def test_long_answer_and_overflow_never_retain_a_misleading_excerpt():
    left = "甲" * 117 + "主管审批，我没有签字，只复核12.5%的单据" + "乙" * 124
    right = "丙" * 111 + "并未核对其余样本" + "丁" * 116
    held = pause(start(FIRST), left + "，我还没说完。")
    reply = "我接着说，" + right
    assert left in str(prompt(held, reply)) and right in str(prompt(held, reply))
    after, _ = deliver(held, reply, NEXT)
    assert left in str(prompt(after)) and right in str(prompt(after))
    held = pause(held, reply + "，我还没说完。")
    reset, _ = deliver(held, reply, continuation.OVERFLOW)
    assert reset.partial is None and not reset.answers and reset.round == 1


def test_four_turn_socket_delivers_real_wait_and_only_one_credited_answer(panel):
    opened = _done(panel, BRIEF, answer=FIRST)
    held = _done(panel, BRIEF, text=HOLD, answer="不应触发生成。")
    assert len(panel.prompts) == 1
    assert held["practice"] == {**opened["practice"], "continuing": True}
    assert held["text"] == panel.spoken[-1] == continuation.WAIT
    metrics = panel.ledger.finish.await_args.kwargs["metrics"]
    assert not metrics["expert_called"] and not metrics["classifier_called"]
    assert metrics["tts_started"] and metrics["tts_finished"] and metrics["usage_complete"]
    answer = _done(panel, BRIEF, text=MORE, answer=NEXT)
    assert answer["practice"]["round"] == 2 and "continuing" not in answer["practice"]
    final = _done(panel, BRIEF, text=END, answer=REVIEW)
    assert final["practice"]["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert all(t in panel.prompts[-1] for t in ("主管负责", "十二份交接单", "复核了异常记录"))
    assert "我还没说完" not in str(panel.prompts)
    assert "十二份" not in str(panel.ledger.finish.await_args_list)


@pytest.mark.parametrize("interrupt", ["cancel", "different_subject"])
def test_interruption_cannot_restore_fragment(panel, interrupt):
    _done(panel, BRIEF, answer=FIRST)
    _done(panel, BRIEF, text=HOLD)
    if interrupt == "cancel":
        panel.provider.text, panel.provider.answer = MORE, NEXT
        with _request(panel) as ws:
            assert ws.receive_json() == READY
            ws.send_json(BRIEF)
            ws.send_bytes(PCM)
            ws.send_json({"type": "commit"})
            until(ws, "pcm")
            ws.send_json({"type": "cancel"})
            assert until(ws, "cancelled") == {"type": "cancelled"}
    else:
        panel.grant = replace(panel.grant, access=replace(panel.grant.access, subject_id=uuid4()))
    panel.prompts.clear()
    _done(panel, BRIEF, text=MORE, answer=NEXT)
    assert "十二份" not in str(panel.prompts)


def test_unpunctuated_pause_and_scoped_numeric_repair_preserve_independent_role():
    held = pause(start(FIRST), MARKER + "我还没说完")
    revised, _ = deliver(held, "我接着说，更正一下，我只核对了三份交接单。", NEXT)
    assert revised.round == 2 and revised.evidence == 1
    response = revised.answers[0].response
    assert "主管负责" in response and "三份" in response and "十二" not in response


def test_split_private_value_cannot_reach_model_or_review():
    held = pause(start(FIRST), "核实号码13800，我还没说完。")
    with pytest.raises(VoiceError):
        prompt(held, "我接着说，138000。")
    assert "13800" not in str(prompt(held))


def test_hold_after_rehearsal_does_not_revive_withdrawn_answer():
    state, _ = deliver(start(FIRST), "我复核了八十份申请。", NEXT)
    state, _ = deliver(state, "我想重答上一题。", FIRST)
    state = pause(state)
    result, _ = deliver(state, MORE, NEXT)
    assert [p.number for p in result.answers] == [1]
    assert "十二份" in str(prompt(result)) and "八十份" not in str(prompt(result))


def test_wait_without_a_playback_observation_has_no_first_sound(panel):
    _done(panel, BRIEF, answer=FIRST)
    panel.provider.text = HOLD
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(BRIEF)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        assert until(ws, "done")["practice"]["continuing"] is True
    metrics = panel.ledger.finish.await_args.kwargs["metrics"]
    assert "server_audio_ms" in metrics and "first_sound_ms" not in metrics
    assert "local_silence_ms" not in metrics and "expert_audio_ms" not in metrics


def test_barge_in_during_wait_leaves_no_fragment_or_credit(panel):
    _done(panel, BRIEF, answer=FIRST)
    panel.provider.text = HOLD
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(BRIEF)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "mute", "local_silence_ms": 9})
        ws.send_json({"type": "cancel"})
        assert until(ws, "cancelled") == {"type": "cancelled"}
    receipt = panel.ledger.finish.await_args.kwargs
    assert receipt["status"] == "CANCELLED"
    assert receipt["metrics"]["local_silence_ms"] == 9
    assert "first_sound_ms" not in receipt["metrics"]
    done = _done(panel, BRIEF, text=END, answer=REVIEW)
    assert done["practice"]["review"] == {"scope": "none", "answered": 0, "rounds": []}
    assert "十二份" not in str(panel.prompts)


def test_revoked_fragment_is_gone_even_if_identifiers_reappear(panel):
    _done(panel, BRIEF, answer=FIRST)
    _done(panel, BRIEF, text=HOLD)
    ws = panel.authorize.await_args.args[0]
    revoke_subscribers(ws, panel.grant.thread_id)
    opened = _done(panel, BRIEF, text=MORE, answer=NEXT)
    assert opened["practice"]["round"] == 1
    assert "十二份" not in str(panel.prompts)


@pytest.mark.parametrize(
    "text, focus",
    [
        ("我不确定是十还是十五次。", "数值"),
        ("我用的是 Redis 还是 Spring，我记不太清了。", "技术"),
        ("耗时是 0.5，秒还是毫秒我记不准了。", "单位"),
        ("我说的是会还是不会，刚才没说清。", "否定"),
    ],
)
def test_one_local_clarification_keeps_original_question_and_rejects_uncertain_claim(
    panel, text, focus
):
    event = dict(BRIEF, role="软件工程师", style="fundamentals")
    question = "应用出现超时时，你怎样排查？"
    opened = _done(panel, event, answer="您好，欢迎参加本次面试。" + question)
    assert opened["text"] == panel.spoken[-1] == question
    ambiguous = _done(panel, event, text=text, answer="不应播放。")
    assert len(panel.prompts) == 1 and ambiguous["practice"] == opened["practice"]
    assert focus in ambiguous["text"] and ambiguous["text"].count("？") == 1
    assert panel.spoken[-1] == ambiguous["text"] and "Redis" not in ambiguous["text"]
    metrics = panel.ledger.finish.await_args.kwargs["metrics"]
    assert metrics["recognition_review"] and not metrics["expert_called"]
    assert not metrics["introduction"] and metrics["usage_complete"]
    done = _done(panel, event, text=END, answer=REVIEW)
    assert done["practice"]["review"] == {"scope": "none", "answered": 0, "rounds": []}
    assert "Redis" not in str(panel.prompts)


def test_clarifying_current_duration_does_not_overwrite_previous_answer():
    first, _ = deliver(start(FIRST), "我核对了凭证。", "平均耗时是多少？")
    disputed = "我实测耗时是50。"
    step = practice.plan(first, disputed)
    assert step.action == "verify" and "单位" in step.piece.prompt
    held, _ = deliver(first, disputed, step.piece.prompt)
    revised, _ = deliver(held, "更正，实测耗时五十毫秒。", NEXT)
    assert revised.answers[0] == first.answers[0] and revised.answers[1].number == 2
    assert "五十毫秒" in str(prompt(revised)) and disputed not in str(prompt(revised))


@pytest.mark.parametrize("command", ["继续", "我接着说。", "取消续答。"])
def test_control_without_a_fragment_retains_normal_routing_without_credit(command):
    state = start(FIRST)
    assert practice.plan(state, command).action != "pause"
    result, _ = deliver(state, command, NEXT)
    assert not result.answers and result.partial is None


@pytest.mark.parametrize(
    "uncertain,focus,correction,confirmed,discarded",
    [
        ("我不确定是正五还是负五。", "正负号", "更正，变化量为负五毫秒。", "负五毫秒", "正五"),
        ("我记不清是+5还是−5。", "正负号", "更正，变化量为-5毫秒。", "-5毫秒", "+5"),
        ("五十还是五百我说不清，记不准了。", "数值", "更正，是五十次。", "五十次", "五百"),
        ("耗时是五秒还是五毫秒我没说清。", "单位", "更正，是五毫秒。", "五毫秒", "五秒"),
        ("我不确定用的是线程池还是连接池。", "技术", "更正，用的是线程池。", "线程池", "连接池"),
        (
            "能保证还是不能保证，我没讲清楚。",
            "否定",
            "更正，不能保证只写入一次。",
            "不能保证",
            "还是",
        ),
    ],
)
def test_confirming_a_disputed_value_on_the_actual_socket(
    panel, uncertain, focus, correction, confirmed, discarded
):
    event = dict(BRIEF, style="fundamentals", role="软件工程师")
    opened = _done(panel, event, answer="这个实验的关键条件是什么？")
    check = _done(panel, event, text=uncertain, answer="不应播放。")
    assert check["practice"] == opened["practice"] and focus in check["text"]
    assert len(panel.prompts) == 1
    answered = _done(panel, event, text=correction, answer="怎么验证这个条件？")
    assert answered["practice"]["round"] == 2
    final = _done(panel, event, text=END, answer="建议固定输入，再核查对照样本。")
    assert final["practice"]["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert confirmed in panel.prompts[-1] and discarded not in panel.prompts[-1]
    assert confirmed not in str(panel.ledger.finish.await_args_list)


@pytest.mark.parametrize(
    "wrong", ["实际变化是正五毫秒。", "实际变化是负五秒。", "实际变化是五毫秒。"]
)
def test_review_cannot_replace_a_signed_duration_with_a_different_value(wrong):
    state, _ = deliver(start(), "实测偏差为负五毫秒。", NEXT)
    final, checked = deliver(state, END, wrong)
    assert final.latest_only and checked != wrong
