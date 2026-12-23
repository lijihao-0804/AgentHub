"""Exercise prose and renderer selection before reservation on an actual Coach request."""

import pytest

from tests.unit.test_coach_depth_v6 import _submit
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]


@pytest.mark.parametrize(
    "text, immediate",
    [
        ("Java 里接口默认方法和抽象方法有什么区别？", True),
        ("PostgreSQL 中 count 和 sum 分别做什么？", True),
        ("Python 的迭代器与生成器有什么区别？", True),
        ("消息队列里确认与提交有什么区别？", True),
        ("为什么 SQL 请求超时，详细分析慢查询的可能原因。", False),
        ("数据库有三个副本，两个同时宕机，写操作能否继续？请详细推演并说明条件。", False),
        ("请逐条分析网络抖动后能否自动恢复连接，区分题设与推论。", False),
        ("部署期间两个服务的连接池耗尽，如何诊断？请逐一给出验证依据。", False),
    ],
)
@pytest.mark.asyncio
async def test_only_plain_explanations_can_skip_optional_planning(route, text, immediate):
    s = await _submit(route, text)
    assert s["prefer_immediate_text"] is immediate
    assert not s["presentation_choices"] and s["redact_interactive"]
    task = s["model_task"]
    assert task.count(text) == 1 and "附带断言" in task
    assert "逐字核对固定文字" in task and "答完即止" in task
    instructions, marker, reference = task.partition("\n以下为核对资料")
    facts, control, suffix = reference.partition("\n本轮仅用正文作答")
    assert len(instructions + control + suffix) - len(text) <= 220
    assert len(marker + facts) <= 240
    if "慢查询" in text:
        assert "实际耗时" in facts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "解释 Python 中两个对象的区别，并用表格展示差异。",
        "解释数据库的索引，画出前后两步的动画。",
        "解释 Java 并发的原理，再画个时序图。",
        "HTTP 的状态变化怎么回事？解释一下并给个可交互示例。",
        "用交互组件说明数据库查询结果。",
        "请逐条分析这次请求链路，并附上可播放的时序图。",
    ],
)
async def test_keep_requested_visuals(route, text):
    s = await _submit(route, text)
    assert not s["prefer_immediate_text"] and s["presentation_choices"]


@pytest.mark.asyncio
async def test_page_context_does_not_use_standalone_prose_route(route):
    s = await _submit(
        route, "Java 里接口默认方法和抽象方法有什么区别？", page_context={"problem_id": 146}
    )
    assert not s["prefer_immediate_text"] and "附带断言" not in s["model_task"]
