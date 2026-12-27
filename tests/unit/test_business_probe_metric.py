"""Content-free online scoring, with independent synthetic contrasts and socket receipts."""

from time import time
from unittest.mock import Mock

import pytest

from apps.api.routes import voice
from packages.evaluation.online.voice import project_check
from tests.unit.test_convergence_voice_grant import TOKEN, _proof
from tests.unit.test_voice_business_isolation import CHANGE, CODE
from tests.unit.test_voice_interview_transport import EVENT, PCM, READY, _request, until
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel

START = "开始面试。"
LIMIT = "代码：大于25才入选，等待至少12分钟。"
EDGE = "针对大于25和至少12分钟，怎样用等于阈值的输入验证边界？"
CONTRAST = "提交：新增分类检查，初审和复审使用不同记录。"
COMPARE = "怎样比较复审和初审的记录，并核对是否遗漏？"


def _signed_done(panel, event, *, text, answer):
    panel.provider.text, panel.provider.answer = text, answer
    spoken = len(panel.spoken)
    # _request allocates a fresh request key even on the same interview panel.
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        grant = panel.authorize.return_value
        now = int(time())
        proof = _proof(grant, event, issued=now, expires=now + 60, scope_digest="ab" * 32)
        ws.send_json(event | {"proof": proof})
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": 77})
        done = until(ws, "done")
    assert done["text"] and "".join(panel.spoken[spoken:]) == done["text"]
    assert panel.ledger.finish.await_args.kwargs["status"] == "SUCCEEDED"
    assert panel.ledger.reserve.await_args.kwargs["request_key"] == grant.request_key
    return done


@pytest.mark.parametrize("first,other", [(CODE, CHANGE), (CHANGE, CODE)], ids=["code", "change"])
def test_only_the_authorized_opening_focus_reaches_the_grade(panel, first, other, monkeypatch):
    monkeypatch.setenv("AGENTHUB_VOICE_SOURCE_KEY", TOKEN)
    monkeypatch.delenv("AGENTHUB_VOICE_REQUIRE_SOURCE_PROOF", raising=False)
    grade = Mock(wraps=project_check)
    monkeypatch.setattr(voice, "project_check", grade)
    event = dict(EVENT, style="project", material=f"【S8】待确认：{first}【S2】待确认：{other}")
    answer = _signed_done(panel, event, text=START, answer="怎样验证？")["text"]
    metrics = panel.ledger.finish.await_args.kwargs["metrics"]
    assert grade.call_args.kwargs["opening_fact"] == first
    assert metrics["project_probe_pass"] is True
    assert project_check(START, answer) == {"project_probe_pass": False}
    assert project_check(START, answer, opening_fact=other) == {"project_probe_pass": False}
    assert not any(value in str(metrics) for value in (first, other, answer, START, "【S8】"))
    _signed_done(panel, event, text="更正，我只参与验收。", answer="怎样验证？")
    assert grade.call_count == 2 and grade.call_args.kwargs["opening_fact"] is None


@pytest.mark.parametrize(
    "source,answer,expected",
    [
        (LIMIT, EDGE, True),
        (CONTRAST, COMPARE, True),
        (LIMIT, EDGE.replace("大于", "小于"), False),
        (LIMIT, EDGE.replace("至少", "超过"), False),
        (LIMIT, EDGE.replace("12分钟", "12秒"), False),
        (LIMIT, EDGE.replace("12分钟", "15分钟"), False),
        (LIMIT, EDGE.replace("输入", "支付接口输入"), False),
        (LIMIT, EDGE.replace("和至少12分钟", ""), False),
        (LIMIT, EDGE.replace("怎样", "你主导上线后怎样"), False),
        (CONTRAST, COMPARE.replace("复审", "终审"), False),
        (CONTRAST, COMPARE.replace("记录", "凭证"), False),
        (CONTRAST.replace("不同", "相同"), COMPARE, False),
        (CONTRAST, COMPARE.replace("并核对是否遗漏", "并核对是否已经上线"), False),
        (CONTRAST, COMPARE.replace("并核对是否", "怎样核对是否"), False),
        (CONTRAST, COMPARE.replace("并核对是否", "另外核对是否"), False),
        (CONTRAST, COMPARE + "你负责什么？", False),
        (CONTRAST, "如何验证？", False),
    ],
)
def test_opening_grade_is_independent_of_the_planner(source, answer, expected):
    assert project_check(START, answer, opening_fact=source) == {"project_probe_pass": expected}
