"""An expert can draft the first check without receiving a labelled brief."""

import pytest

from packages.core.project_material import select_evidence
from packages.voice.brief import validate_brief
from tests.unit.test_coach_project_checks import BODY, TAIL
from tests.unit.test_voice_interview_transport import END, EVENT, _done, _practice
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel

FRAME = dict(EVENT, style="project", material=BODY)


@pytest.mark.parametrize("op", [">= 3", "< 5", "== 0", "<= limit"])
def test_signed_style_comparisons_reach_the_expert_as_public_concepts_only(panel, op):
    frame = dict(FRAME, material=BODY.replace(">= 3", op))
    selected = select_evidence(validate_brief(frame).sources)
    first = _done(panel, frame, answer=TAIL)
    assert first["text"] == selected.check.premise + TAIL
    assert _practice(first, 1)["evidence"] == 0
    assert panel.ledger.finish.await_args.kwargs["metrics"]["expert_called"]
    assert len(panel.prompts) == 1 and selected.check.premise in panel.prompts[0]
    assert "异常类型" in panel.prompts[0]
    exposed = str(panel.prompts) + str(panel.spoken) + str(panel.ledger.finish.await_args)
    for term in ("【", "S7", "stopRetry", "retry_limit", "attempts", "assertRaises", "未参与"):
        assert term not in exposed


def test_partial_draft_is_never_spoken_and_correction_excludes_old_sources(panel):
    first = _done(panel, FRAME, answer=TAIL + "【S1】你主导了实现。")
    assert first["text"] == select_evidence(validate_brief(FRAME).sources).question()
    assert panel.spoken == [first["text"]]
    second = _done(
        panel,
        FRAME,
        text="更正，我没有参与重试实现，我只核对告警是否漏报。",
        answer="你实现的重试，如何验证告警？",
    )
    assert "告警" in second["text"] and "重试" not in second["text"]
    final = _done(panel, FRAME, text=END, answer="你主导了重试实现。")
    assert _practice(final, 2, finished=True)["review"] == {
        "scope": "latest",
        "answered": 1,
        "rounds": [1],
    }
    for term in ("重试", "异常类型", "主导", "【", "编号"):
        assert term not in "".join(panel.spoken[1:])
