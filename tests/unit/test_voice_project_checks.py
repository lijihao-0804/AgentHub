"""An expert can draft the first check without receiving a labelled brief."""

import pytest

from packages.core.project_material import select_evidence
from packages.voice import practice
from packages.voice.brief import validate_brief
from tests.support.voice_sources import signed_done
from tests.unit.test_coach_project_checks import BODY, TAIL
from tests.unit.test_voice_interview_transport import END, EVENT, _practice
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_review_v3 import deliver

FRAME = dict(EVENT, style="project", material=BODY)


@pytest.mark.parametrize(
    ("spoken", "wanted", "absent"),
    [
        ("更正，我只负责核对缓存过期，没有参与实现。", "过期边界", "淘汰"),
        ("更正，我没做过期逻辑，我只做缓存淘汰的回归测试。", "访问顺序", "到期"),
        ("我只验证时钟回拨后的读数，并不负责算法设计。", "回拨", "缓存"),
        ("更正，缓存跟我无关，我只负责告警复核。", "告警", "缓存"),
    ],
)
def test_spoken_verification_stays_specific_after_withdrawing_the_whole_brief(
    spoken, wanted, absent
):
    state = practice.PracticeState(validate_brief(FRAME))
    opened, _ = deliver(state, "开始面试。", TAIL)
    corrected, question = deliver(opened, spoken, "验证时，你会依据哪条标准把结果退回核实？")
    assert not corrected.use_material and wanted in question
    assert not any(term in question for term in (absent, "重试", "异常类型", "你实现", "编号"))


def test_expiry_clamp_uses_the_expert_without_exposing_clock_values_or_operands(panel):
    material = (
        "【S4】本人：负责缓存回归验证，未参与底层算法实现。"
        "【S1】团队：当cursor不是head且expires小于prior.expires时，expires设为prior.expires。"
        "【S8】团队：clock设为34，cache写入，clock设为16，断言列表等于cache.expire()。"
    )
    event = dict(FRAME, material=material)
    tail = "怎样用时钟回拨后清理出的条目验证边界行为？"
    opened = signed_done(panel, event, answer=tail)
    assert opened["text"] == "验证缓存过期时，如果去掉到期时间的下限，" + tail
    assert panel.ledger.finish.await_args.kwargs["metrics"]["expert_called"]
    assert "时钟回拨" in panel.prompts[0]
    for term in ("cursor", "prior", "expire", "clock", "cache", "【", "未参与", "34", "16"):
        assert term not in panel.spoken[0] + panel.prompts[0]


@pytest.mark.parametrize("op", [">= 3", "< 5", "== 0", "<= limit"])
def test_signed_style_comparisons_reach_the_expert_as_public_concepts_only(panel, op):
    frame = dict(FRAME, material=BODY.replace(">= 3", op))
    selected = select_evidence(validate_brief(frame).sources)
    first = signed_done(panel, frame, answer=TAIL)
    assert first["text"] == selected.check.premise + TAIL
    assert _practice(first, 1)["evidence"] == 0
    assert panel.ledger.finish.await_args.kwargs["metrics"]["expert_called"]
    assert len(panel.prompts) == 1 and selected.check.premise in panel.prompts[0]
    assert "异常类型" in panel.prompts[0]
    exposed = str(panel.prompts) + str(panel.spoken) + str(panel.ledger.finish.await_args)
    for term in ("【", "S7", "stopRetry", "retry_limit", "attempts", "assertRaises", "未参与"):
        assert term not in exposed


def test_partial_draft_is_never_spoken_and_correction_excludes_old_sources(panel):
    first = signed_done(panel, FRAME, answer=TAIL + "【S1】你主导了实现。")
    assert first["text"] == select_evidence(validate_brief(FRAME).sources).question()
    assert panel.spoken == [first["text"]]
    second = signed_done(
        panel,
        FRAME,
        text="更正，我没有参与重试实现，我只核对告警是否漏报。",
        answer="你实现的重试，如何验证告警？",
    )
    assert "告警" in second["text"] and "重试" not in second["text"]
    final = signed_done(panel, FRAME, text=END, answer="你主导了重试实现。")
    assert _practice(final, 2, finished=True)["review"] == {
        "scope": "latest",
        "answered": 1,
        "rounds": [1],
    }
    for term in ("重试", "异常类型", "主导", "【", "编号"):
        assert term not in "".join(panel.spoken[1:])
