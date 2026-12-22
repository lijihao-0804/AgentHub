"""Definitive speech, caption, and progress agree after a repeated question."""

from tests.unit.test_voice_interview_transport import _done, _practice
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_transport import lab as lab


def test_repeated_question_uses_new_angle_no_second_generation(panel):
    first = _done(panel, answer="请说明你负责哪部分？")
    second = _done(panel, text="我负责回执核验。", answer="请说明，你负责哪部分？")
    assert first["text"] != second["text"]
    assert "负责哪部分" not in second["text"]
    assert second["text"].endswith("？")
    _practice(second, 2)
    assert panel.provider.calls.count("expert") == 2


def test_asking_for_clarification_keeps_question_count(panel):
    _done(panel, answer="怎么复核乱序的回执？")
    second = _done(panel, text="回执是什么意思？", answer="这里指消息的接收结果。")
    assert second["text"] == "这里指消息的接收结果。"
    assert second["practice"]["round"] == 1
