"""P1 project interviews with synthetic briefs and in-process speech only."""

import json
import re

import pytest

from apps.api.voice_interview import InterviewQuestions
from packages.core.project_material import probe, select_evidence
from packages.voice import practice
from packages.voice.brief import validate_brief
from packages.voice.contracts import VoiceError
from packages.voice.practice_turn import PracticeTurn
from tests.support.voice_sources import signed_done
from tests.unit.test_voice_interview import grant
from tests.unit.test_voice_interview_transport import EVENT, OPEN, _practice
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel
from tests.unit.test_voice_review_v3 import END, deliver, prompt

UNRELATED = "【S7】团队：消息重投采用业务编号去重。【S3】本人：负责缓存预热。"
PAIRED = UNRELATED + "【S2】本人：负责消息重投的去重回归测试。"
METRICS = "【S1】团队：订单接口压测 P99 为 120 毫秒。【S2】非本人：订单接口压测 P99 为 260 毫秒。"
DENIAL = "【S1】本人：负责缓存回填。【S2】待确认：未参与缓存回填，只负责验证。"
BAD = "【S2】你主导了缓存预热和消息重投，怎么实现的？"


def initial(material=PAIRED):
    brief = validate_brief(dict(EVENT, style="project", material=material))
    return practice.PracticeState(brief)


@pytest.mark.parametrize(
    ("material", "related"),
    [(PAIRED, "S2"), (METRICS, "S2"), (DENIAL, "S2"), (UNRELATED, None)],
)
def test_contract_opening_uses_only_selected_evidence_without_citations(material, related):
    state = initial(material)
    evidence = select_evidence(state.brief.sources)
    assert evidence.primary == state.brief.sources[0]
    assert (evidence.related.label if evidence.related else None) == related
    question = evidence.question()
    assert (question != probe(evidence.primary)) == bool(related)
    assert practice.plan(state, OPEN).local_question == question
    opened, spoken = deliver(state, OPEN, BAD)
    assert spoken == question and spoken.count("？") == 1
    assert not re.search(r"【|】|S\d|标号|你负责|你主导|120|260|缓存预热", spoken)
    assert not opened.answers and not opened.evidence
    packet = json.loads(prompt(opened, "我会先核对记录。")[-1]["content"])
    assert packet["material"] == ""
    assert all(s.fact not in spoken + str(packet) for s in state.brief.sources)


def test_reply_anchored_pair_uses_other_variant_then_tracks_newly_spoken_object_only():
    state, opening = deliver(initial(), OPEN, BAD)
    evidence = select_evidence(state.brief.sources)
    state, second = deliver(state, "团队按业务编号做消息重投去重。", BAD)
    assert second == evidence.question(variant=1) != opening
    assert "缓存" not in second and "S2" not in second and not state.evidence
    state, third = deliver(state, "我还做了缓存预热。", BAD)
    assert third == probe(state.brief.sources[1])
    assert not re.search("重投|去重|回归", third)


@pytest.mark.parametrize(
    ("material", "reply"),
    [
        (PAIRED, "请继续。"),
        (PAIRED, "我做了别的模块的回归测试。"),
        (PAIRED, "另一个项目也做了消息重投去重。"),
        (PAIRED.replace("消息重投", "甲项目消息重投"), "乙项目采用消息重投去重。"),
        (METRICS, "我在登录接口做过压测。"),
        (METRICS, "我们看的是订单接口的 P95。"),
    ],
)
def test_weak_or_unrelated_reply_cannot_pull_in_a_source(material, reply):
    state, _ = deliver(initial(material), OPEN, BAD)
    _, spoken = deliver(state, reply, BAD)
    evidence = select_evidence(state.brief.sources)
    for variant in (0, 1):
        assert spoken != evidence.question(variant=variant)
        assert all(spoken != probe(s, variant=variant) for s in state.brief.sources)
    assert not re.search(r"重投|去重|缓存|订单|120|260|S\d", spoken)


@pytest.mark.parametrize(
    "reply",
    [
        "我从未参与重投去重，只核对告警。",
        "更正，重投是另一个项目的，我只核对告警。",
    ],
)
def test_denial_overrides_both_sources_even_when_draft_shares_a_check_verb(reply):
    state, _ = deliver(initial(), OPEN, BAD)
    state, spoken = deliver(state, reply, "重投时怎样核对结果？")
    assert not state.use_material and "告警" in spoken and "重投" not in spoken
    state, spoken = deliver(state, "请继续。", BAD)
    assert not state.use_material and not re.search("重投|去重|缓存", spoken)


def test_synthetic_panel_spoken_correction_wins_and_only_one_answer_enters_review(panel):
    frame = dict(EVENT, style="project", material=PAIRED)
    first = signed_done(panel, frame, answer=BAD)
    assert first["text"] == select_evidence(initial().brief.sources).question()
    assert not panel.prompts and _practice(first, 1)["evidence"] == 0
    correction = "更正，我只负责核对监控告警是否漏报，重投方案是团队做的。"
    second = signed_done(panel, frame, text=correction, answer=BAD)
    assert _practice(second, 2)["evidence"] == 1
    assert "告警" in second["text"] and "重投" not in second["text"]
    final = signed_done(panel, frame, text=END, answer=BAD)
    assert _practice(final, 2, finished=True)["review"] == {
        "scope": "latest",
        "answered": 1,
        "rounds": [1],
    }
    assert panel.spoken == [d["text"] for d in (first, second, final)]
    exposed = str(panel.spoken) + str(panel.prompts) + str(panel.ledger.finish.await_args_list)
    assert not re.search(r"【|】|S[723]\b|缓存预热|你主导|负责消息重投", exposed)


@pytest.mark.asyncio
async def test_replacing_either_fact_needs_new_consent_and_late_finish_cannot_restore_it():
    slots, owner = InterviewQuestions(), grant()
    panel, _ = slots.begin(owner)
    state, opening = deliver(initial(), OPEN, BAD)
    slots.finish_practice(owner.thread_id, panel, state)
    replacement = initial(UNRELATED).brief
    with pytest.raises(VoiceError, match="protocol"):
        PracticeTurn(prior=panel.practice).consent(replacement)
    slots.discard(owner.thread_id)
    fresh, _ = slots.begin(owner)
    slots.finish_practice(owner.thread_id, panel, state)
    assert panel.practice is fresh.practice is None
    turn = PracticeTurn(prior=fresh.practice)
    turn.consent(replacement)
    assert (
        turn.complete(OPEN, BAD, practice.plan(turn.state, OPEN))
        == probe(replacement.sources[0])
        != opening
    )
    slots.close()


@pytest.mark.parametrize("material", ["", "我负责票据核对。"])
def test_no_labels_keeps_original_prompt_and_draft(material):
    state = initial(material)
    assert not practice.plan(state, OPEN).local_question
    assert json.loads(prompt(state, OPEN)[-1]["content"])["material"] == material
    question = "如果票据与原始记录冲突，如何核对？"
    assert deliver(state, OPEN, question)[1] == question
