"""Exercise panel consent over the real ASGI socket with synthetic speech only."""

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import uuid4

import pytest
from starlette.websockets import WebSocketDisconnect

from apps.api import voice_access
from apps.api.coach_revocation import revoke_subscribers
from apps.api.routes import voice
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_voice_transport import lab as lab
from tests.unit.test_voice_transport import start, until

PCM = b"\x08\x00" * 1600
READY = {"type": "ready", "input_rate": 16000, "output_rate": 24000}
ERROR = {"type": "error", "code": "VOICE_UNAVAILABLE"}
BRIEF_MARKER = "海港巡检样例甲"
EVENT = {
    "type": "interview",
    "consent": True,
    "role": "后端开发",
    "material": f"{BRIEF_MARKER}，负责消息去重。",
    "style": "mixed",
}
OPEN = "请开始模拟面试。"
QUESTION = "你具体负责哪个模块？"
ANSWER_MARKER = "我回放了重复消息"
EXAMPLE = f"我负责消息消费，用订单号做唯一索引。{ANSWER_MARKER}，核对订单表只有一条记录。"
END = "结束面试并复盘"
SUMMARY = "你明确了职责。建议补充验证方法。"


@pytest.fixture
def panel(lab, monkeypatch):
    monkeypatch.setenv("AGENTHUB_COACH_TOKEN", "synthetic-panel-boundary-12345")
    lab.prompts = []
    lab.spoken = []
    generate = lab.provider.generate

    async def inspect(messages, **options):
        lab.prompts.append(json.dumps(messages, ensure_ascii=False))
        async for chunk in generate(messages, **options):
            yield chunk

    @asynccontextmanager
    async def speaker(usage):
        async def speak(text):
            lab.spoken.append(text)
            usage.tts_characters += len(text)
            yield PCM

        yield speak

    monkeypatch.setattr(lab.provider, "generate", inspect)
    monkeypatch.setattr(lab.provider, "speaker", speaker)
    return lab


def _request(panel):
    panel.authorize.return_value = replace(panel.grant, request_key=uuid4().hex)
    return panel.open()


def _done(panel, event=EVENT, *, text=OPEN, answer=QUESTION):
    panel.provider.text, panel.provider.answer = text, answer
    spoken = len(panel.spoken)
    with _request(panel) as ws:
        if event is None:
            start(ws)
        else:
            assert ws.receive_json() == READY
            ws.send_json(event)
            ws.send_bytes(PCM)
            ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": 77})
        done = until(ws, "done")
    assert done["text"] and "".join(panel.spoken[spoken:]) == done["text"]
    assert panel.ledger.finish.await_args.kwargs["status"] == "SUCCEEDED"
    return done


@pytest.mark.parametrize(
    ("role", "utterance", "expected"),
    [
        ("后端开发", "请考我一个现成词的问题。", "请考我一个线程池的问题。"),
        ("后端开发", "请考我一个现成值的问题。", "请考我一个线程池的问题。"),
        ("后端开发", "表里有现成值，为什么还要计算？", "表里有现成值，为什么还要计算？"),
        ("软件工程师", "给我出一道关于线程词的面试题", "给我出一道关于线程池的面试题"),
        ("语言学教师", "请考我一个现成词的问题。", "请考我一个现成词的问题。"),
        ("后端开发", "我负责现成词的语料检索。", "我负责现成词的语料检索。"),
        ("后端开发", "别考我现成词的问题。", "别考我现成词的问题。"),
        ("后端开发", "和新线程都忙时先入队", "核心线程都忙时先入队"),
        ("后端开发", "我和新线程都忙于入队", "我和新线程都忙于入队"),
    ],
)
def test_scoped_topic_repair_updates_both_visible_transcript_and_prompt(
    panel, role, utterance, expected
):
    panel.provider.text, panel.provider.answer = utterance, QUESTION
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(dict(EVENT, role=role, style="fundamentals", material=""))
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        assert until(ws, "transcript")["text"] == expected
        until(ws, "done")
    question = json.loads(json.loads(panel.prompts[-1])[-1]["content"])["question"]
    assert question == expected.translate(str.maketrans("，？", ",?"))


def _practice(done, number, *, finished=False):
    assert set(done) == {"type", "intent", "text", "practice"}
    p = done["practice"]
    fields = {"round", "focus", "evidence", "finished", "advice"}
    assert set(p) == (fields | {"review"} if finished else fields)
    assert type(p["round"]) is int and p["round"] == number
    assert type(p["evidence"]) is int and 0 <= p["evidence"] <= number
    assert p["finished"] is finished
    assert p["focus"] in {"scope", "principle", "decision", "evidence", "risk", "summary"}
    assert (p["focus"] == "summary") == finished
    assert p["advice"] in {"example", "tradeoff", "verify", "boundary", "continue"}
    return p


def _rejected(panel, *packets):
    prompts, spoken = len(panel.prompts), len(panel.spoken)
    count = panel.ledger.finish.await_count
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        for item in packets:
            if isinstance(item, bytes):
                ws.send_bytes(item)
            elif isinstance(item, str):
                ws.send_text(item)
            else:
                ws.send_json(item)
        # If an invalid event is accidentally accepted, fail without waiting for idle timeout.
        ws.send_json({"type": "cancel"})
        assert ws.receive_json() == ERROR
    assert panel.ledger.finish.await_count == count + 1
    entry = panel.ledger.finish.await_args.kwargs
    assert entry["status"] == "FAILED" and entry["estimated_cny"] is None
    assert (len(panel.prompts), len(panel.spoken)) == (prompts, spoken)
    assert BRIEF_MARKER not in str(entry)
    assert "synthetic-panel" not in str(entry)


@pytest.mark.parametrize("missing", tuple(EVENT))
def test_every_field_is_required(panel, missing):
    _rejected(panel, {key: value for key, value in EVENT.items() if key != missing})


@pytest.mark.parametrize(
    "change",
    [
        {"consent": False},
        {"consent": 1},
        {"consent": "true"},
        {"role": "　 "},
        {"role": "工" * 61},
        {"material": "📘" * 801},
        {"material": None},
        {"material": "项目\x00摘要"},
        {"role": "后\t端"},
        {"material": "api_key=synthetic-panel-123456"},
        {"role": "Bearer synthetic-panel-123456"},
        {"material": "synthetic-panel-boundary-12345"},
        {"style": "MIXED"},
        {"style": ["project"]},
        {"subject": "other"},
        {"thread_id": "other"},
        {"practice": {"round": 10, "evidence": 10}},
    ],
    ids=[
        "declined",
        "numeric-consent",
        "string-consent",
        "blank",
        "long-role",
        "long-material",
        "null",
        "nul-byte",
        "tab",
        "credential",
        "bearer",
        "service-token",
        "case",
        "array",
        "subject",
        "thread",
        "forged-result",
    ],
)
def test_invalid_or_private_event_fails_closed(panel, change):
    _rejected(panel, EVENT | change)


def test_duplicate_consent_in_raw_json(panel):
    _rejected(panel, '{"consent":false,' + json.dumps(EVENT)[1:])


def test_lone_surrogate_cannot_be_smuggled_through_a_json_escape(panel):
    _rejected(panel, json.dumps(EVENT | {"material": "项目\ud800"}))


@pytest.mark.parametrize("prior", [EVENT, PCM], ids=["duplicate-event", "after-pcm"])
def test_only_one_event_before_first_pcm(panel, prior):
    _rejected(panel, prior, EVENT)


def test_unauthorized_handshake_cannot_reach_interview(panel):
    panel.authorize.side_effect = AgentHubError("FORBIDDEN", EVENT["material"], 403)
    with pytest.raises(WebSocketDisconnect) as exc, panel.open():
        pytest.fail("unauthorized socket accepted")
    assert exc.value.code == 1008 and BRIEF_MARKER not in exc.value.reason
    panel.ledger.reserve.assert_not_awaited()
    assert not panel.provider.calls and not panel.prompts and not panel.spoken


@pytest.mark.parametrize(
    ("role", "material", "style"),
    [
        ("工", "", "fundamentals"),
        ("  " + "工" * 60 + "  ", "📘" * 800, "project"),
        ("后台开发", "服务迁移\n负责压测", "mixed"),
    ],
    ids=["minimum", "unicode-limit", "line-feed"],
)
def test_consent_boundaries_and_styles(panel, role, material, style):
    event = EVENT | {"role": role, "material": material, "style": style}
    done = _done(panel, event)
    assert _practice(done, 1)["evidence"] == 0
    assert role.strip() not in str(panel.ledger.finish.await_args.kwargs)
    if material:
        clean = material.replace("\n", " ")
        assert clean not in str(done) + str(panel.ledger.finish.await_args.kwargs)
        assert clean in panel.prompts[-1]


def test_ordinary_single_turn_is_unchanged(panel):
    done = _done(panel, None, text="请问我一道网络基础题。", answer="什么是拥塞控制？")
    assert set(done) == {"type", "intent", "text"}
    assert BRIEF_MARKER not in str(panel.prompts)


def test_panel_requires_same_consent_each_turn(panel):
    _practice(_done(panel), 1)
    _rejected(panel, PCM, {"type": "commit"})


@pytest.mark.parametrize(
    "change", [{"role": "测试"}, {"material": "陌生项目乙"}, {"style": "project"}]
)
def test_cannot_replace_panel_configuration(panel, change):
    _practice(_done(panel), 1)
    _rejected(panel, EVENT | change)
    assert "陌生项目乙" not in str(panel.ledger.finish.await_args_list)
    _practice(_done(panel, text=EXAMPLE, answer="如何核对结果？"), 2)


def test_question_answer_and_explicit_spoken_review(panel):
    opened = _done(panel)
    first = _practice(opened, 1)
    second = _practice(_done(panel, text=EXAMPLE, answer="如何验证重复投递？"), 2)
    done = _done(panel, text=END, answer=SUMMARY)
    final = _practice(done, 2, finished=True)
    assert first["evidence"] == 0
    assert final["evidence"] == second["evidence"] == 1
    assert final["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert done["text"] == SUMMARY
    assert opened["text"] and opened["text"] != QUESTION
    assert opened["text"] in panel.prompts[1] and QUESTION not in panel.prompts[1]
    assert ANSWER_MARKER in panel.prompts[-1]
    assert "如何验证重复投递" not in panel.prompts[-1]
    assert panel.ledger.finish.await_count == 3
    assert len({c.kwargs["request_key"] for c in panel.ledger.reserve.await_args_list}) == 3
    ledger = str(panel.ledger.finish.await_args_list)
    assert not any(
        s in ledger for s in [BRIEF_MARKER, ANSWER_MARKER, QUESTION, opened["text"], done["text"]]
    )


@pytest.mark.parametrize(
    "bad",
    [
        "你说“核心线程都忙就扩容”不正确，还缺少拒绝策略。",
        "你上一轮没有回答拒绝策略，应该补充验证。",
        "你说“会直接扩容”不对。",
        "你认为「队列满了该怎么办」这个说法正确。",
    ],
)
def test_unsubstantiated_review_does_not_escape_to_text_or_audio(panel, bad):
    brief = dict(EVENT, style="fundamentals", material="")
    _done(panel, brief, text="考我线程池。", answer="什么时候会扩容？")
    _done(panel, brief, text="不会直接扩容，无界队列先入队。", answer="队列满了该怎么办？")
    heard = len(panel.spoken)
    done = _done(panel, brief, text=END, answer=bad)
    assert "对照实验" in done["text"] and "扩容" not in done["text"]
    assert "队列满了" not in panel.prompts[-1]
    assert panel.ledger.finish.await_args.kwargs["metrics"]["fact_corrected"] is True
    assert bad not in "".join(panel.spoken[heard:])


def test_grounded_alternative_uses_the_reply_and_never_the_pending_question(panel):
    brief = dict(EVENT, style="fundamentals", material="")
    _done(panel, brief, text="请考我一个现成值的问题。", answer="线程池何时扩容？")
    _done(panel, brief, text="核心线程都忙时，无界队列先入队。", answer="数据库的左连接如何过滤？")
    done = _done(panel, brief, text=END, answer="你说“忙了就扩容”不准确。")
    assert "线程池" in done["text"] and "无界队列" in done["text"]
    assert "左连接" not in done["text"] and "忙了就扩容" not in done["text"]


def test_twelfth_answer_reviews_without_a_thirteenth_question(panel):
    for number in range(1, 13):
        text = OPEN if number == 1 else EXAMPLE
        done = _done(panel, text=text, answer=f"第{number}题，如何验证订单状态？")
        _practice(done, number)
    review = _done(panel, text=EXAMPLE, answer=SUMMARY)
    final = _practice(review, 12, finished=True)
    assert final["review"] == {"scope": "session", "answered": 12, "rounds": list(range(1, 13))}
    assert review["text"] == SUMMARY


def test_ordinary_turn_after_review_does_not_receive_panel_context(panel):
    _practice(_done(panel), 1)
    _practice(_done(panel, text=EXAMPLE, answer="如何核对结果？"), 2)
    _practice(_done(panel, text=END, answer=SUMMARY), 2, finished=True)
    panel.prompts.clear()
    done = _done(panel, None, text="什么是线程池？", answer="线程池可以复用工作线程。")
    assert set(done) == {"type", "intent", "text"}
    assert panel.prompts
    for marker in (BRIEF_MARKER, ANSWER_MARKER, QUESTION, SUMMARY):
        assert marker not in str(panel.prompts)


def test_same_thread_different_subject_cannot_inherit_brief_or_question(panel):
    _practice(_done(panel), 1)
    panel.prompts.clear()
    panel.grant = replace(panel.grant, access=replace(panel.grant.access, subject_id=uuid4()))
    done = _done(panel, EVENT | {"material": "独立的合成项目乙"}, answer="你怎样做容量规划？")
    _practice(done, 1)
    assert panel.prompts
    assert all(BRIEF_MARKER not in p and QUESTION not in p for p in panel.prompts)


def test_interrupted_question_does_not_advance_the_panel(panel):
    opened = _done(panel)
    _practice(opened, 1)
    panel.provider.text = EXAMPLE
    panel.provider.answer = "你如何确认重复投递的次数？"
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(EVENT)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "cancel"})
        assert until(ws, "cancelled") == {"type": "cancelled"}
    assert panel.ledger.finish.await_args.kwargs["status"] == "CANCELLED"
    done = _done(panel, text="我还没想好。", answer="什么是消息幂等？")
    assert _practice(done, 2)["evidence"] == 0
    assert ANSWER_MARKER not in panel.prompts[-1] and opened["text"] in panel.prompts[-1]
    assert opened["text"] and QUESTION not in panel.prompts[-1]


def test_revocation_before_first_answer_blocks_text_and_audio(panel, monkeypatch):
    monkeypatch.setattr(voice, "watch_voice", voice_access.watch_voice)
    monkeypatch.setattr(voice_access, "recheck_voice", panel.full)
    panel.binding.side_effect = lambda ws, grant: revoke_subscribers(ws, grant.thread_id)
    panel.provider.text = OPEN
    panel.provider.answer = QUESTION
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(EVENT)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        assert ws.receive_json()["type"] == "transcript"
        assert ws.receive_json() == ERROR
    assert not panel.spoken
    entry = panel.ledger.finish.await_args.kwargs
    assert entry["status"] == "CANCELLED" and entry["metrics"]["failure_code"] == "revoked"
    assert BRIEF_MARKER not in str(entry)


def test_streaming_provider_cannot_echo_summary_into_text_audio_or_ledger(panel):
    panel.provider.text = OPEN
    panel.provider.answer = EVENT["material"] + "你承担什么角色？"
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(EVENT)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        assert ws.receive_json()["type"] == "transcript"
        assert ws.receive_json() == ERROR
    assert not panel.spoken
    panel.ledger.finish.assert_awaited_once()
    assert panel.ledger.finish.await_args.kwargs["status"] == "FAILED"
    assert BRIEF_MARKER not in str(panel.ledger.finish.await_args)


def test_revocation_during_settlement_cannot_release_or_restore_practice(panel, monkeypatch):
    monkeypatch.setattr(voice, "watch_voice", voice_access.watch_voice)
    monkeypatch.setattr(voice_access, "recheck_voice", panel.full)
    _practice(_done(panel), 1)
    original = panel.ledger.finish.side_effect

    def withdraw(*args, **kwargs):
        ws = panel.authorize.await_args.args[0]
        revoke_subscribers(ws, panel.grant.thread_id)
        return "CANCELLED"

    panel.ledger.finish.side_effect = withdraw
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(EVENT)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        assert until(ws, "error") == ERROR
    panel.ledger.finish.side_effect = original
    panel.prompts.clear()
    # Synthetic re-admission of the same identifiers exposes any stale in-memory slot.
    fresh = _done(panel, EVENT | {"material": "全新项目丙"})
    _practice(fresh, 1)
    assert BRIEF_MARKER not in str(panel.prompts)
