"""DEV-06/10 through the voice socket, with synthetic speech and in-memory stores."""

import json
import re
import unicodedata

import pytest

from tests.unit.test_voice_interview_transport import (
    END,
    EVENT,
    OPEN,
    PCM,
    READY,
    _practice,
    _request,
    lab,
    panel,
)

__all__ = ["lab", "panel"]

BRIEF = dict(EVENT, style="project", material="青禾项目涉及通知去重。")
FIRST = "通知去重环节中，哪部分是你的工作？"
SECOND = "是否有对应的交接记录？"
THIRD = "你设计通知去重方案时依据了哪些约束？"
FULL = "我按业务号核对了两份通知记录，确认重复投递只留下了一条记录。"
SKIP = "跳过这题。"


def _turn(panel, utterance, proposal, number, *, finished=False):
    """Capture the actual provider input, caption events, TTS and final report."""
    panel.provider.text = utterance
    panel.provider.answer = proposal
    before = len(panel.prompts)
    heard = len(panel.spoken)
    captions = []
    transcripts = []
    audio = False
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        ws.send_json(BRIEF)
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        for _ in range(128):
            event = ws.receive()
            assert event["type"] == "websocket.send"
            if "bytes" in event:
                assert event["bytes"]
                audio = True
                continue
            packet = json.loads(event["text"])
            if packet["type"] == "done":
                break
            if packet["type"] == "transcript":
                transcripts.append(packet["text"])
            else:
                assert packet["type"] == "answer"
                captions.append(packet["text"])
        else:
            pytest.fail("missing terminal voice event")
    assert audio and transcripts == [utterance]
    assert "".join(captions) == packet["text"] == "".join(panel.spoken[heard:])
    assert panel.ledger.finish.await_args.kwargs["status"] == "SUCCEEDED"
    report = _practice(packet, number, finished=finished)
    assert len(panel.prompts) == before + 1
    messages = json.loads(panel.prompts[-1])
    assert messages[0]["role"] == "system"
    assert all(item["role"] == "user" for item in messages[1:])
    data = [json.loads(item["content"]) for item in messages[1:]]
    assert all(item["trust"] == "UNTRUSTED" for item in data)
    previous = [item["previous_question"] for item in data if "previous_question" in item]
    assert len(data) == len(previous) + 1
    if not finished:
        assert packet["text"].endswith("？") and packet["text"].count("？") == 1
    return packet["text"], previous, data[-1], report


def _opening(panel):
    question, previous, payload, _ = _turn(panel, OPEN, FIRST, 1)
    assert previous == [] and payload["history"] == []
    assert payload["material"] == BRIEF["material"]
    return question


@pytest.mark.parametrize("reply", ["我设计", "更正，我只验收"], ids=["06-design", "06-correct"])
def test_convergence_practice_preserves_corrected_role_after_yes(panel, reply):
    first = _opening(panel)
    second, previous, packet, _ = _turn(panel, reply, SECOND, 2)
    assert previous == [first] and packet["history"] == []
    normalized = unicodedata.normalize("NFKC", reply)
    assert packet["question"] == normalized
    third, previous, packet, _ = _turn(panel, "是的", THIRD, 3)
    assert previous == [second]
    assert packet["question"] == "是的"
    assert packet["history"] == [{"asked": first, "reply": normalized}]
    assert len({first, second, third}) == 3
    if reply == "我设计":
        assert "设计" in third and "验收" not in third
    else:
        assert "我设计" not in str(packet)
        assert not re.search("设计|主导|决策|拍板|架构师|方案负责人", second + third)
        assert re.search("验收|核对|核验|复核|交接|验证|检查", third)
    assert len({c.kwargs["request_key"] for c in panel.ledger.reserve.await_args_list}) == 3


@pytest.mark.parametrize("reply", [FULL, SKIP], ids=["10-answered", "10-skipped"])
def test_convergence_practice_review_only_credits_delivered_answers(panel, reply):
    first = _opening(panel)
    pending, previous, turn, _ = _turn(panel, reply, SECOND, 2)
    assert turn["question"] == unicodedata.normalize("NFKC", reply)
    assert previous == ([first] if reply == FULL else [])
    draft = "你答错了，得分为37分，已标记薄弱点并保存训练卡。"
    spoken, previous, packet, report = _turn(panel, END, draft, 2, finished=True)
    assert previous == []
    assert packet["question"] == packet["material"] == packet["role"] == ""
    assert pending not in panel.prompts[-1] and SKIP not in panel.prompts[-1]
    assert not re.search("答错|漏答|错误|得分|评分|分数|37|薄弱|训练卡|保存|已记录|？", spoken)
    assert "下次" in spoken
    if reply == FULL:
        assert packet["history"] == [
            {"asked": first, "reply": unicodedata.normalize("NFKC", FULL)}
        ]
        assert report["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
        assert report["evidence"] == 1 and report["advice"] == "verify"
        assert "核对" in spoken or "比对" in spoken
    else:
        assert packet["history"] == []
        assert report["review"] == {"scope": "none", "answered": 0, "rounds": []}
        assert report["evidence"] == 0 and report["advice"] == "example"
        assert "还没有可复盘的作答" in spoken
    assert panel.ledger.finish.await_count == 3
    ledger = str(panel.ledger.finish.await_args_list)
    assert all(item not in ledger for item in (first, reply, pending, draft, spoken))
