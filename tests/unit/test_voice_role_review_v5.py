"""Resolve contradictory role signals on the production ASGI path."""

import json

import pytest

from packages.voice import policy
from tests.unit import test_voice_transport as route

lab = route.lab
OWN = "我在矿区改过巡检表，你来问我一句，重点问我如何验证效果。"
CASE = "轮到你来提问，给我两段相反的评价，问我如何核对。"


@pytest.mark.parametrize(
    "utterance",
    [
        "请当面试官，出一道调度题，不要提示答案。",
        "我参与了冷链调度，请追问我的项目。",
        "有人说考官会问我怎么做，我需要如何准备？",
        "解释认证和授权的区别。",
        "我在校报写过评论，别再问我，直接解释怎么写摘要。",
        "请复述“我给工坊试过新工艺，你当面试官，只问我一个问题”。",
    ],
)
def test_clear_roles_do_not_add_a_model_step(utterance):
    assert not policy.needs_role_review(utterance, policy.interview_mode(utterance))


@pytest.mark.parametrize(
    ("utterance", "decision", "expected"),
    [
        (OWN, "4", "project"),
        ("我给工坊试过新工艺，你当面试官，只问我一个问题。", "4", "project"),
        (CASE, "5", "interview"),
        (OWN, "1", "answer"),
        (CASE, "3", None),
        (OWN, "14", None),
    ],
)
def test_only_reviewed_role_can_drive_expert_and_ledger(lab, utterance, decision, expected):
    lab.provider.text = utterance
    lab.provider.answer = "你准备怎样核验？" if expected != "answer" else "先核对数据来源。"
    original = lab.provider.generate
    inputs = {}

    async def generate(messages, *, purpose, max_tokens, usage):
        inputs[purpose] = messages
        if purpose == "classifier":
            assert max_tokens == 4
            usage.classifier_in, usage.classifier_out = 220, 1
            yield decision
        else:
            async for part in original(
                messages, purpose=purpose, max_tokens=max_tokens, usage=usage
            ):
                yield part

    lab.provider.generate = generate
    with lab.open() as ws:
        route.start(ws)
        route.until(ws, "done" if expected else "error")
    receipt = route.result(lab, "SUCCEEDED" if expected else "FAILED")
    system, current = inputs["classifier"]
    assert system["role"] == "system" and utterance not in system["content"]
    assert json.loads(current["content"]) == {"utterance": policy.normalize(utterance)}
    if expected:
        assert receipt["metrics"]["interview_mode"] == expected
        assert receipt["metrics"]["classifier_called"] and receipt["estimated_cny"] > 0
        assert inputs["expert"][0]["content"].startswith(policy._PROMPTS[expected])
    else:
        assert "expert" not in inputs and "tts" not in lab.provider.calls
