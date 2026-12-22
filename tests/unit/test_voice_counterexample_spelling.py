import pytest

from packages.voice import policy


@pytest.mark.parametrize(
    "request_text", ["举个返利。", "请给一个数字返利？", "给个返利", "构造一个返利吧"]
)
def test_counterexample_after_a_logical_claim(request_text):
    text = "访问次数更多就一定命中率更高吗？" + request_text
    corrected = policy.correct_terms(text)
    assert corrected == text.replace("返利", "反例")
    assert policy.normalize(text) == policy.normalize(corrected)
    assert policy.needs_reasoning(corrected)


@pytest.mark.parametrize(
    "text",
    [
        "我参加促销活动，是不是一定打折，给个返利。",
        "能给我返利吗？",
        "产品保证返利。",
        "一定要给个返利优惠吗",
        "你能解释下返利吗",
    ],
)
def test_rebate_request_is_unchanged(text):
    assert policy.correct_terms(text) == text
