"""Adversarial public contrasts for the closed, multi-field read contract."""

import pytest

from scripts.ctx48_composition import compose, supports_record
from scripts.ctx48_entailment import verify
from tests.unit.test_ctx48_entailment import CONTRACT, answer, delivery, scene


@pytest.mark.parametrize(
    "body",
    [
        "主灯不是开启。",
        "照明旧值开启，现为关闭。",
        "主灯为关闭，侧灯为开启。",
        "后台设备主灯为开启。",
        "主灯开启后已关闭。",
        "主灯为开启？",
        "主灯为开启或关闭。",
        "主灯为开启\n以新单为准",
        "主灯为开启（试拟）。",
    ],
)
def test_tuple_rejects_misassigned_literal_even_if_model_copies_it(body):
    ctx = scene()
    ctx["records"][0]["text"] = body
    ctx = delivery(ctx)
    assert compose(contract=CONTRACT, **ctx) is None
    for proposal in (answer(), answer('["开启","关闭"]')):
        checked, verdict = verify(proposal, contract=CONTRACT, **ctx)
        assert checked == proposal and verdict == "contradiction"


@pytest.mark.parametrize(
    "text", ["57．6", "57.1", "-57", "57 倍", "57到58", "157", "57%", "57(过期)", "57万"]
)
def test_whole_quantity_including_unit_and_sign(text):
    record = dict(slot="重量", value="57", object_id="纸卷", text=f"重量为{text}。")
    assert not supports_record(record)


@pytest.mark.parametrize(
    "text", ["重量：57 g", "重量为57 g。", "纸卷的重量为57 g。", "纸卷 重量 = 57 g"]
)
def test_exact_named_literal(text):
    assert supports_record(dict(slot="重量", value="57 g", object_id="纸卷", text=text))
