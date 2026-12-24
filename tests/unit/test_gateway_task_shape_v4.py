"""Effort follows the requested operation rather than incidental syntax."""

import pytest

from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.effort import choose_effort


@pytest.mark.parametrize(
    "question, expected",
    [
        ("请原样输出 -12、8、1.5", "off"),
        ("请输出 1、2、3 的所有可能排列，要求证明没有重复。", "high"),
        ("一句话解释证明文件的用途", "off"),
        ("列出排查步骤和观测顺序", "low"),
        ("列出排查时所有可能的事件顺序，并判断谁最晚发生。", "high"),
        ("r 在 s 之前，t 在 r 之后，谁最早？", "high"),
        ("u+v=10, u-v=2, v=?", "high"),
        ("请严格推导等式的含义。", "high"),
        ("本月提到，服务的 RTO 是三小时。这里的 RTO 是指什么？", "off"),
        ("工单要求 RTO 低于 1 小时。RTO 指什么？请计算 3 次中断的总时间并给出反例。", "high"),
    ],
)
def test_current_operation_controls_auto_depth(question, expected):
    request = ModelRequest((ModelMessage("user", question),))
    assert choose_effort(request) == expected
