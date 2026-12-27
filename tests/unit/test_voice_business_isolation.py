"""Synthetic consented repository turns over the in-process voice socket."""

from time import time

import pytest

from packages.voice.brief import guard_reply, validate_brief
from packages.voice.contracts import VoiceError
from tests.unit.test_convergence_voice_grant import TOKEN, _proof
from tests.unit.test_voice_interview_transport import EVENT, PCM, READY, _request
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_transport import until

CODE = (
    "代码：输出端对音频帧计算均方根。超过150/32768才视为有声，距上一次有声帧至少180毫秒才报告起声。"
)
CHANGE = "提交：这次变更新增了恢复播报事件，首次起声和恢复播报用不同信号。未验证线上听感。"


@pytest.fixture(autouse=True)
def _site_signer(monkeypatch):
    monkeypatch.setenv("AGENTHUB_VOICE_REQUIRE_SOURCE_PROOF", "1")
    monkeypatch.setenv("AGENTHUB_VOICE_SOURCE_KEY", TOKEN)


def _signed_done(panel, event, *, text, answer):
    panel.provider.text, panel.provider.answer = text, answer
    spoken = len(panel.spoken)
    with _request(panel) as ws:
        assert ws.receive_json() == READY
        # Each socket gets its own request key. Sign the exact ordered frame
        # after admission, including the scenario's own labels and values.
        grant = panel.authorize.return_value
        issued = int(time())
        proof = _proof(grant, event, issued=issued, expires=issued + 60)
        ws.send_json(event | {"proof": proof})
        ws.send_bytes(PCM)
        ws.send_json({"type": "commit"})
        until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": 77})
        done = until(ws, "done")
    assert done["text"] and "".join(panel.spoken[spoken:]) == done["text"]
    panel.ledger.finish.assert_awaited_once()
    receipt = panel.ledger.finish.await_args.kwargs
    assert receipt["status"] == "SUCCEEDED"
    assert receipt["metrics"]["usage_complete"] and receipt["estimated_cny"] > 0
    return done


@pytest.mark.parametrize("first,second", [(CODE, CHANGE), (CHANGE, CODE)], ids=["code", "commit"])
def test_spoken_repository_focus_follows_consent_order(panel, first, second):
    event = dict(EVENT, style="project", material=f"【S1】待确认：{first}【S2】待确认：{second}")
    brief = validate_brief(event)
    with pytest.raises(VoiceError, match="protocol"):
        guard_reply(brief, CHANGE[3:] + "如何验证？")
    done = _signed_done(panel, event, text="开始面试。", answer="怎样验证？")
    spoken = done["text"]
    practice = done["practice"]
    expected = ("risk", "boundary") if first == CODE else ("evidence", "verify")
    assert (practice["focus"], practice["advice"]) == expected
    assert panel.ledger.finish.await_args.kwargs["metrics"]["expert_called"]
    assert spoken.endswith("？") and spoken.count("？") == 1
    assert not any(term in spoken for term in ("【", "已上线", "你负责", "你实现"))
    if first == CODE:
        assert all(term in spoken for term in ("阈值", "等于", "180毫秒", "间隔"))
        assert "恢复" not in spoken
    else:
        assert all(term in spoken for term in ("首次", "恢复", "信号", "重复", "漏报"))
        assert "180" not in spoken


def test_spoken_interval_comes_only_from_current_focus(panel):
    changed = CODE.replace("180", "275")
    event = dict(EVENT, style="project", material=f"【S8】待确认：{changed}【S3】待确认：{CODE}")
    spoken = _signed_done(panel, event, text="开始面试。", answer="你主导了这个项目吗？")["text"]
    assert "275毫秒" in spoken and "180" not in spoken and "主导" not in spoken


@pytest.mark.parametrize(
    "change,left,right,field",
    [
        (
            "新增远端握手的处理流程，入站与出站分别校验，初连和重连使用不同标识",
            "初连",
            "重连",
            "标识",
        ),
        ("新增周期切换时的控制逻辑，短周期与长周期采用不同策略", "短周期", "长周期", "策略"),
        ("新增审计流水的分类核验机制，初审和复审用不同记录", "初审", "复审", "记录"),
    ],
    ids=["handshake", "period", "audit"],
)
def test_long_projected_contrasts_keep_their_own_focus(panel, change, left, right, field):
    event = dict(EVENT, style="project", material=f"【S9】待确认：提交：{change}。")
    spoken = _signed_done(panel, event, text="开始面试。", answer="你主导了这次发布吗？")["text"]
    assert all(term in spoken for term in (left, right, field))
    assert not any(term in spoken for term in (change, "主导", "发布", "分工", "起声"))
    assert spoken.endswith("？") and spoken.count("？") == 1


def test_rejected_audit_clause_is_not_mined_for_a_contrast(panel):
    event = dict(
        EVENT,
        style="project",
        material="【S9】待确认：提交：新增审计流水的分类核验机制，初审和复审用不同凭据。",
    )
    spoken = _signed_done(panel, event, text="开始面试。", answer="怎样验证？")["text"]
    assert all(term not in spoken for term in ("初审", "复审", "凭据"))
