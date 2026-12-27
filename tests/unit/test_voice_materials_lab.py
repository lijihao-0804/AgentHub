"""Run the loopback scenario against ASGI in-process without opening a listener."""

from uuid import uuid4

from apps.api.coach_grant import verify_learning
from apps.api.coach_input import CoachTurn
from apps.api.routes import voice
from tests.unit.test_voice_interview_transport import EVENT, _request
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_transport import until
from tests.voice_collab_fake import (
    _BRIEF,
    _MATERIAL_TURNS,
    LocalQuestions,
    PracticeProvider,
    _project_request,
)


def test_local_site_request_and_three_deliveries(panel, monkeypatch):
    key = "synthetic-project-site-" + uuid4().hex
    monkeypatch.setenv("AGENTHUB_COACH_LEARNING_KEY", key)
    # This offline scenario exercises the explicitly selected unsigned relay.
    monkeypatch.setenv("AGENTHUB_VOICE_REQUIRE_SOURCE_PROOF", "0")
    subject, conversation = panel.grant.access.subject_id, panel.grant.conversation_id
    body = CoachTurn.model_validate(_project_request(key, str(subject), str(conversation)))
    facts = verify_learning(
        body.learning_context,
        subject_id=subject,
        conversation_id=conversation,
        client_token=body.client_token,
        problem_id=None,
    )
    assert facts == {"project": {"material": _BRIEF}}
    questions = LocalQuestions(scenario="materials")
    monkeypatch.setattr(voice, "questions", lambda app: questions)
    provider = PracticeProvider()
    monkeypatch.setattr(panel.provider, "recognize", provider.recognize)
    monkeypatch.setattr(panel.provider, "generate", provider.generate)
    frame = dict(EVENT, style="project", material=_BRIEF)
    delivered = []
    for index, (text, _) in enumerate(_MATERIAL_TURNS):
        with _request(panel) as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json(frame)
            for _ in range(2):
                ws.send_bytes(b"\x08\x00" * (800 + index * 100))
            ws.send_json({"type": "commit"})
            assert until(ws, "transcript")["text"] == text
            until(ws, "pcm")
            delivered.append(until(ws, "done"))
    assert [item["practice"]["round"] for item in delivered] == [1, 2, 2]
    assert "重投测试" in delivered[0]["text"]
    assert "告警" in delivered[1]["text"] and "重投" not in delivered[1]["text"]
    assert delivered[2]["practice"]["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert not any(marker in str(delivered) for marker in ("示例甲", "S7", "S2", "缓存预热"))
    assert panel.spoken == [item["text"] for item in delivered]
