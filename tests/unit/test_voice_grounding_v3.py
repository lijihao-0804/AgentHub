"""Development regressions for evidence specificity and explicit fact checks."""

import pytest

from apps.api.routes.voice import interview_evidence
from packages.voice import policy


@pytest.mark.parametrize(
    ("question", "required", "excludes"),
    [
        ("门店左连接销售记录，接着筛当天数据，怎么办？", "interview.join", "db.join"),
        ("左外联接明细要保留没有匹配的行", "interview.join", "db.join"),
        ("账务需要小数，如何存储？", "interview.money", "interview.join"),
        ("传感器的浮点误差能消掉吗？", "interview.binary_float", "interview.money"),
    ],
)
def test_specific_evidence_replaces_generic_on_the_same_topic(question, required, excludes):
    hits = interview_evidence(policy.normalize(question))
    assert required in {hit["id"] for hit in hits}
    assert all(hit["id"] != excludes for hit in hits)
    assert len(hits) <= 2


@pytest.mark.parametrize(
    "question",
    ["出现积水，能断言管道破裂吗？", "这个读数足以证明温度异常吗？", "能据此推断样品合格吗？"],
)
def test_explicit_inference_needs_no_second_model_for_routing(question):
    assert policy.intent(question) == "tech"
    assert policy.interview_mode(question) == "answer"
