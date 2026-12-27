"""One real in-process panel, local speech doubles, synthetic materials."""

import pytest

from packages.core.project_material import parse_material, select_evidence
from packages.voice import practice
from packages.voice.brief import validate_brief
from packages.voice.contracts import VoiceError
from packages.voice.practice_turn import PracticeTurn
from tests.support.voice_sources import signed_done
from tests.unit.test_coach_repository_evidence import ALL, CODE, REVIEW, TAIL, TRIO
from tests.unit.test_voice_interview_transport import END, EVENT, _practice
from tests.unit.test_voice_interview_transport import lab as lab
from tests.unit.test_voice_interview_transport import panel as panel


@pytest.mark.parametrize("material", [ALL, TRIO, REVIEW])
def test_voice_uses_abstract_conditions_then_drops_rejected_work(panel, material):
    frame = dict(EVENT, style="project", material=material)
    expected = select_evidence(parse_material(material))
    first = signed_done(panel, frame, answer=TAIL)
    assert first["text"] == expected.check.premise + TAIL
    assert _practice(first, 1)["evidence"] == 0
    assert panel.ledger.finish.await_args.kwargs["metrics"]["expert_called"]
    second = signed_done(
        panel,
        frame,
        text="更正，我没参与缓存实现，我只负责复核监控告警。",
        answer="你主导的缓存过期代码如何检查告警？",
    )
    assert "告警" in second["text"] and "缓存" not in second["text"]
    final = signed_done(panel, frame, text=END, answer="你编写了缓存过期代码。")
    assert "缓存" not in final["text"]
    assert _practice(final, 2, finished=True)["review"] == {
        "scope": "latest",
        "answered": 1,
        "rounds": [1],
    }
    exposed = str(panel.spoken) + str(panel.prompts) + str(panel.ledger.finish.await_args_list)
    assert all(term not in exposed for term in ("Canary", "【", "S8", "S7", "S4", "你主导"))


def test_unassigned_rule_uses_technical_comparison_until_spoken_correction(panel):
    material = (
        "【S3】待确认：代码：当flux_limit小于七时关闭分流。"
        "【S8】待确认：提交：判断条件从小于等于七改为小于七。"
    )
    frame = dict(EVENT, style="project", material=material)
    draft = "怎样用边界输入验证调整后的判断是否正确？"
    first = signed_done(panel, frame, answer=draft)["text"]
    assert first.endswith(draft) and "从小于等于七改为小于七" in first
    assert "分工尚未核实" in first and "关闭分流" in first
    assert "关闭分流" in str(panel.prompts)
    second = signed_done(
        panel, frame, text="更正，我没参与分流实现，我只负责监控告警。", answer="如何核实分流逻辑？"
    )["text"]
    assert "告警" in second and "分流" not in second
    assert all(
        t not in str(panel.spoken) + str(panel.prompts) for t in ("【", "S3", "S8", "flux_limit")
    )


def test_spoken_check_uses_later_observation_even_when_the_draft_only_checks_the_reply(panel):
    material = "【S7】待确认：SyntheticCanary 投递消息后等消费者处理完，独立核对库存。"
    frame = dict(EVENT, style="project", material=material)
    first = signed_done(panel, frame, answer="怎样通过响应内容判断结果？")
    answer = first["text"]
    assert "分工尚未核实" in answer and "库存变化" in answer
    assert answer.index("消息消费结束") < answer.index("库存变化")
    assert "响应内容" not in answer and answer.count("？") == 1
    for term in ("SyntheticCanary", "【", "S7"):
        assert term not in str(panel.spoken) + str(panel.prompts)


def test_changing_the_review_requires_new_consent_before_any_generation():
    state = practice.PracticeState(validate_brief(dict(EVENT, style="project", material=ALL)))
    with pytest.raises(VoiceError, match="protocol"):
        PracticeTurn(prior=state).consent(
            validate_brief(dict(EVENT, style="project", material=CODE))
        )


def test_spoken_duplicate_check_never_invents_an_upgrade(panel):
    material = "【S6】待确认：两次提交相同的预约请求，等后台处理结束，核对名册是否仅有一条。"
    frame = dict(EVENT, style="project", material=material)
    answer = signed_done(panel, frame, answer="怎样用清单中是否恰好有一条对应记录区分新旧版本？")
    assert "重复到达" in answer["text"] and "分工尚未核实" in answer["text"]
    assert "清单中是否恰好有一条对应记录" in answer["text"]
    assert answer["text"].count("？") == 1
    assert all(t not in str(panel.spoken) for t in ("新旧", "版本", "S6", "预约"))


@pytest.mark.parametrize("prefix", ["", "测试："])
def test_spoken_batch_probe_keeps_eligibility_and_the_independent_destination(panel, prefix):
    material = (
        f"【S9】待确认：{prefix}BatchCanary 批量上传四项，第三项格式错误，接口返回受理。"
        "等异步处理完毕后另查清单，确认仅包含第一、第二和第四项。"
    )
    frame = dict(EVENT, style="project", material=material)
    answer = signed_done(panel, frame, answer="怎样通过返回结果判断成功？")["text"]
    assert "分工尚未核实" in answer and "保留其余各项" in answer
    assert answer.index("格式有误") < answer.index("后台任务结束") < answer.index("清单")
    assert answer.count("？") == 1 and ("测试预期" in answer) == bool(prefix)
    for text in ("S9", "BatchCanary", "第三项", "返回结果", "版本"):
        assert text not in str(panel.spoken) + str(panel.prompts)
