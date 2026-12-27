"""P2 voice boundaries with synthetic replies and an in-process ASGI panel."""

import re

import pytest

from packages.core.project_material import probe, select_evidence
from packages.voice import practice
from packages.voice.brief import validate_brief
from tests.support.voice_sources import signed_done
from tests.unit.test_voice_interview_transport import END, EVENT, OPEN, _done, _practice
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_review_v3 import deliver

# Keep 编号 out of both facts so verbatim-echo screening cannot mask a request to read it.
TEAM = "【S1】团队：消息重投采用业务键去重。"
PAIR = dict(EVENT, style="project", material=TEAM + "【S2】本人：负责消息重投的去重回归测试。")
BRIEF = validate_brief(PAIR)


@pytest.mark.parametrize(
    ("reply", "draft"),
    [
        ("消息重投的实现跟我无关，我做的是告警复核。", "重投时怎样复核告警？"),
        ("我做的是告警复核，消息重投和我没关系。", "如何核对重投？"),
        ("那是别的项目，我只负责监控告警。", "另一个项目的告警怎么复核？"),
        ("重投是别的项目的，我做的是告警复核。", "重投时怎样复核告警？"),
    ],
)
def test_denied_task_cannot_anchor_a_draft_or_review(reply, draft):
    opened, _ = deliver(practice.PracticeState(BRIEF), OPEN, "")
    state, question = deliver(opened, reply, draft)
    assert not state.use_material and "告警" in question
    _, review = deliver(state, END, "重投和告警都做得很好。")
    assert not re.search("重投|去重|另一个项目", question + review)


def test_no_spoken_label_request_then_same_thread_reconsents_to_one_fact(panel):
    opening = signed_done(panel, PAIR)["text"]
    assert opening == select_evidence(BRIEF.sources).question() != probe(BRIEF.sources[0])
    second = signed_done(
        panel,
        PAIR,
        text="那是别的项目，我只负责监控告警。",
        answer="请先念一下编号，再说明告警如何复核？",
    )
    assert "告警" in second["text"]
    final = signed_done(panel, PAIR, text=END, answer="先把编号念一遍，再说告警。")
    assert _practice(final, 2, finished=True)["review"]["rounds"] == [1]
    assert not re.search(r"编号|S\d|重投", "".join(panel.spoken[1:]))

    panel.prompts.clear()
    plain = "业务编号用来识别同一笔请求。"
    ordinary = _done(panel, None, text="什么是业务编号？", answer=plain)
    assert "practice" not in ordinary and ordinary["text"] == plain
    single = dict(PAIR, material=TEAM)
    fresh = signed_done(panel, single)
    assert _practice(fresh, 1)["evidence"] == 0 and fresh["text"] == probe(BRIEF.sources[0])
    follow = signed_done(panel, single, text="团队处理消息重投。", answer="【S2】请读出编号。")
    assert follow["text"] == probe(BRIEF.sources[0], variant=1)
    for stale in (opening, "告警", "回归测试", "S2"):
        assert stale not in str(panel.prompts) + follow["text"]
