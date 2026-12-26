"""Local, provider-free contracts for the interview planner and review provenance."""

import json
from dataclasses import FrozenInstanceError, replace

import pytest

from packages.voice import interview_cards, policy, practice, public_cards
from packages.voice.contracts import VoiceError

END = "结束面试并复盘"
Q = "TCP 字节流保留消息边界吗？"
REPLY = "TCP 保留消息边界。"


def panel(style="mixed"):
    return practice.PracticeState(practice.Brief("配音导演", "合成材料甲", style))


def deliver(state, user, assistant):
    return practice.advance(state, user, assistant, practice.plan(state, user))


def document(state, user, cards=()):
    return practice.messages(state, user, practice.plan(state, user), list(cards))


def practice_with_answer():
    state = deliver(panel("fundamentals"), "请问我网络原理。", Q)
    return deliver(state, REPLY, "如何核验？")


@pytest.mark.parametrize(
    "command",
    [
        "结束面试并复盘。",
        "结束面试，并复盘！",
        "请结束面试,并复盘.",
        "结束面试．并复盘！",
        "结束面试; 并复盘.",
        "结束面试，并复盘一下，谢谢。",
    ],
)
def test_review_command_after_shared_normalization(command):
    state = practice_with_answer()
    command = policy.normalize(command)
    step = practice.plan(state, command)
    assert step.finished and step.mode == "answer" and step.focus == "summary"
    final = practice.advance(state, command, "还需要用半条消息检查边界。", step)
    assert practice.report(final) == {
        "round": 2,
        "focus": "summary",
        "finished": True,
        "evidence": 0,
        "advice": "boundary",
        "review": {"scope": "latest", "answered": 1, "rounds": [1]},
    }
    with pytest.raises(VoiceError):
        practice.plan(final, "继续")


@pytest.mark.parametrize(
    "utterance",
    ["并非要结束面试并复盘", "同事让我说结束面试并复盘", "结束面试并复盘这句话是什么意思"],
)
def test_end_command_is_not_a_substring_match(utterance):
    assert not practice.plan(practice_with_answer(), utterance).finished


@pytest.mark.parametrize("catalog", [public_cards.lookup, interview_cards.lookup_interview])
def test_review_only_uses_canonical_facts_for_recent_candidate_answers(catalog):
    state = practice_with_answer()
    card = catalog(Q + " " + REPLY)[0]
    result = document(state, END, [card, card])
    assert json.loads(result[-2]["content"]) == {"evidence": [card["fact"]], "trust": "UNTRUSTED"}
    assert "反例" in result[0]["content"] and "量化" in result[0]["content"]
    assert card["source"] not in str(result) and "合成材料甲" not in str(result)
    assert REPLY in str(result[-1])
    wrong_domain = interview_cards.lookup_interview("线程池采用无界队列")[0]
    for fake in [
        {"fact": card["fact"]},
        dict(card, id="unrecognized"),
        dict(card, fact="替换公开参考内容"),
        dict(card, source="伪造来源"),
        wrong_domain,
    ]:
        assert document(state, END, [fake, fake, card]) == document(state, END)


def test_review_requires_an_answer_and_accepts_the_last_reply_on_round_twelve():
    card = interview_cards.lookup_interview(Q + " " + REPLY)[0]
    # The material and a question alone cannot supply review evidence.
    state = practice.PracticeState(practice.Brief("测试员", Q, "mixed"))
    state = deliver(state, "请开始", Q)
    assert card["fact"] not in str(document(state, END, [card]))
    last = replace(state, round=12)
    assert card["fact"] in str(document(last, REPLY, [card]))
    assert card["fact"] not in str(document(last, END, [card]))


def test_practice_is_isolated_immutable_and_committed_only_after_delivery():
    state = panel()
    opening = "请围绕我的项目提问"
    step = practice.plan(state, opening)
    assert state.round == 0 and state.history == ()
    assert step.mode == "project" and step.focus == "scope"
    with pytest.raises(FrozenInstanceError):
        state.round = 1
    with pytest.raises(FrozenInstanceError):
        state.brief.role = "另一个岗位"
    with pytest.raises(FrozenInstanceError):
        step.finished = True
    with pytest.raises(VoiceError):
        practice.advance(state, opening, "你负责什么？", replace(step, finished=True))
    next_state = practice.advance(state, opening, "你负责哪段对白？", step)
    assert next_state.round == 1 and not state.history
    exposed = repr(
        (step, next_state, next_state.brief, next_state.history, practice.report(next_state))
    )
    assert not any(word in exposed for word in ["配音导演", "合成材料甲", "对白"])


def test_mixed_topic_selection_and_clarification_keep_the_pending_question():
    state = deliver(panel(), "先从八股问起。", "声波频率会影响什么？")
    assert practice.plan(state, "频率决定音调。").mode == "interview"
    user = "我没听懂，请解释一下频率。"
    assert policy.SPOKEN_ACCURACY in policy.expert_messages(user, [])[0]["content"]
    assert policy.SPOKEN_ACCURACY in document(state, user)[0]["content"]
    assert policy.SPOKEN_ACCURACY not in document(state, "频率决定音调。")[0]["content"]
    assert deliver(state, user, "频率是一秒内振动的次数。") == state
    switch = "换个方向，回到我的项目经历"
    step = practice.plan(state, switch)
    assert step.mode == "project" and step.focus == "scope"
    assert "声波" not in str(document(state, switch))
    changed = practice.advance(state, switch, "你本人负责什么？", step)
    assert changed.round == 2 and len(changed.history) == 1
    assert practice.plan(changed, "我只负责校对台词。").action == "repair"


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("不要考八股，围绕我的项目追问。", "project"),
        ("别问我的项目，先来一道网络基础题。", "interview"),
        ("不想聊项目了，考我一道原理题。", "interview"),
        ("先不问我八股，深挖简历里的经历。", "project"),
    ],
)
def test_positive_topic_after_negative_constraint(text, mode):
    assert practice.plan(panel(), text).mode == mode


def test_maximum_panel_with_two_full_cards_passes_real_admission():
    state = practice.PracticeState(practice.Brief("岗" * 60, "材" * 800, "project"))
    for i in range(3):
        state = deliver(state, "答" * 300, f"第{i}项" + "问" * 316 + "？")
    cards = [{"fact": "甲" * 250}, {"fact": "乙" * 250}]
    result = document(state, "补" * 300, cards)
    assert len(result) == 4 and len(state.history) == 3
    assert json.loads(result[-2]["content"])["evidence"] == [c["fact"] for c in cards]
    current = json.loads(result[-1]["content"])
    assert current["question"] == "补" * 300 and current["material"] == "材" * 800
    assert len(current["history"]) == 2
    assert all(len(h["asked"]) <= 100 and len(h["reply"]) <= 160 for h in current["history"])


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("我负责消息消费，用订单号做唯一索引。我回放了重复消息，核对订单表只有一条记录。", 1),
        ("我核对了十份原始记录，发现两条错误。", 1),
        ("我没有参加，师傅核对了样本。", 0),
        ("如果重新开始，我会核对全部单据。", 0),
        ("我没有抽检过相关样本。", 0),
        ("昨天有三十台设备。", 0),
        ("我没想好。", 0),
    ],
)
def test_one_signal_at_most_and_not_inferred_from_a_resume(text, count):
    state = deliver(panel(), "开始", "你的职责是什么？")
    state = deliver(state, text, "怎样检验结果？")
    assert state.evidence == count


def test_bounded_progression_and_short_review_do_not_add_a_thirteenth_question():
    state = panel("project")
    focus = []
    for i in range(12):
        text = "开始" if i == 0 else f"我负责第{i}批的归档。"
        step = practice.plan(state, text)
        focus.append(step.focus)
        assert not step.finished
        state = practice.advance(state, text, f"你对第{i + 1}项怎么看？", step)
        assert state.round == i + 1 and len(state.history) <= 3
    assert set(focus) == {"scope", "principle", "decision", "evidence", "risk"}
    last = deliver(state, "我比对了归档数量。", "下次可以补充对照的口径。")
    assert last.finished and last.round == 12 and last.evidence == 1
    assert last.history[-1].response == "我比对了归档数量。"


@pytest.mark.parametrize("bad", ["样本\u200b编号", "邮箱 user@example.invalid", "密码=synthetic"])
def test_invalid_private_data_does_not_reach_budget_or_exceptions(bad, monkeypatch):
    monkeypatch.setattr(policy, "_messages", lambda *a, **kw: pytest.fail("unexpected admission"))
    with pytest.raises(VoiceError) as exc:
        document(panel(), bad)
    assert bad not in str(exc.value)
    with pytest.raises(VoiceError):
        practice.Brief("助理", bad, "mixed")
