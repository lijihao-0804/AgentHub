"""Project questions through the real voice socket, practice state and runtime."""

import json

from apps.api.coach_revocation import revoke_subscribers
from tests.unit.test_voice_interview_transport import (
    ERROR,
    OPEN,
    PCM,
    READY,
    _request,
    panel,
)
from tests.unit.test_voice_transport import lab

__all__ = ["lab", "panel"]

_PROJECT = {
    "type": "interview",
    "consent": True,
    "style": "project",
    "role": "质量检验员",
    "material": "青岚样品室，负责来料抽检，复核批次标签和抽样记录。",
}
_GENERIC = "你在这个项目中具体负责什么？"


def _start(ws, brief):
    assert ws.receive_json() == READY
    ws.send_json(brief)
    ws.send_bytes(PCM)
    ws.send_json({"type": "commit"})


def _ask(panel, number, utterance, draft, brief=_PROJECT):
    panel.provider.text = utterance
    panel.provider.answer = draft
    spoken, calls = len(panel.spoken), len(panel.prompts)
    captions = []
    audio = bytearray()
    with _request(panel) as ws:
        _start(ws, brief)
        assert ws.receive_json()["type"] == "transcript"
        for _ in range(32):
            packet = ws.receive()
            if "bytes" in packet:
                if not audio:
                    ws.send_json({"type": "playback", "first_sound_ms": 80})
                audio.extend(packet["bytes"])
                continue
            event = json.loads(packet["text"])
            if event["type"] == "done":
                break
            assert event["type"] == "answer", event
            captions.append(event["text"])
        else:
            raise AssertionError("missing project final")

    final = event["text"]
    assert final and final.count("？") + final.count("?") == 1
    assert event["practice"]["round"] == number and not event["practice"]["finished"]
    # Compare the actual synthesis input and the bytes delivered by the fake
    # speaker. Checking done alone would miss a tentative draft spoken first.
    assert "".join(captions) == "".join(panel.spoken[spoken:]) == final
    assert audio == PCM * (len(panel.spoken) - spoken)
    assert len(panel.prompts) == calls + 1
    assert panel.ledger.finish.await_args.kwargs["status"] == "SUCCEEDED"
    users = [
        json.loads(item["content"])
        for item in json.loads(panel.prompts[-1])
        if item["role"] == "user"
    ]
    return final, users


def test_safe_single_probe_reaches_audio_without_a_second_generation(panel):
    draft = "你怎么判断样本的代表性？"
    final, _ = _ask(panel, 1, OPEN, draft)
    assert final == draft


def test_three_turns_use_delivered_questions_not_provider_drafts(panel):
    first, _ = _ask(panel, 1, OPEN, _GENERIC + "第二个问题也要回答吗？")
    assert first != _GENERIC and "第二个问题" not in first
    assert any(word in first for word in ("抽检", "抽样", "样本", "取样", "核对", "复核", "记录"))

    second, prompt = _ask(panel, 2, "我按批次抽样，用蓝色标记区分复测样本。", first)
    assert second != first
    assert [p["previous_question"] for p in prompt if "previous_question" in p] == [first]
    third, prompt = _ask(panel, 3, "我把复测结果逐项和留样记录比对。", "你怎么核验复测结果？")
    assert third not in (first, second)
    assert [p["previous_question"] for p in prompt if "previous_question" in p] == [second]
    assert any(pair["asked"] == first for pair in prompt[-1]["history"])
    assert "蓝色标记" in str(prompt[-1]["history"])
    assert _GENERIC not in str(prompt)
    assert len({c.kwargs["request_key"] for c in panel.ledger.reserve.await_args_list}) == 3
    assert panel.ledger.finish.await_count == 3
    receipts = str(panel.ledger.finish.await_args_list)
    assert not any(s in receipts for s in ("青岚样品室", "蓝色标记", first, second, third))


def test_revoked_panel_cannot_seed_new_consent_even_with_same_identifiers(panel):
    first, _ = _ask(panel, 1, OPEN, _GENERIC)
    second, _ = _ask(panel, 2, "我负责逐箱检查银色封签。", "封签破损时如何处理？")

    # Trigger the actual in-process revocation hook on the ASGI event loop.
    # Synthetic readmission deliberately reuses even the old thread identifier.
    def readmit(ws, conversation_id):
        revoke_subscribers(ws, panel.grant.thread_id)
        return panel.authorize.return_value

    panel.authorize.side_effect = readmit
    fresh = dict(_PROJECT, role="展馆讲解员", material="云帆展厅，负责规划讲解路线和观众分流。")
    final, prompt = _ask(panel, 1, OPEN, _GENERIC, fresh)
    assert not prompt[-1]["history"] and not any("previous_question" in p for p in prompt)
    assert "云帆展厅" in prompt[-1]["material"]
    # A generic question can recur independently. Only the prompt proves
    # whether an old question was supplied to this generation.
    assert first not in str(prompt) and second not in str(prompt)
    for marker in ("青岚样品室", "银色封签"):
        assert marker not in str(prompt) and marker not in final


def test_disclosing_draft_cannot_be_repaired_into_an_accepted_question(panel):
    panel.provider.text = OPEN
    panel.provider.answer = _PROJECT["material"] + _GENERIC
    with _request(panel) as ws:
        _start(ws, _PROJECT)
        assert ws.receive_json()["type"] == "transcript"
        # No answer frame or binary audio may precede the failure.
        assert ws.receive_json() == ERROR
    assert not panel.spoken
    assert panel.ledger.finish.await_args.kwargs["status"] == "FAILED"
    assert "青岚样品室" not in str(panel.ledger.finish.await_args)
    _, prompt = _ask(panel, 1, OPEN, "来料抽检时如何选择样本？")
    assert not prompt[-1]["history"] and not any("previous_question" in p for p in prompt)
