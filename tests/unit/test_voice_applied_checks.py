"""Domain-independent checks on the actual model and speech dispatch path."""

import pytest

from packages.voice import policy
from packages.voice.ledger import safe_metrics
from tests.unit.test_voice_generalization_v2 import turn


@pytest.mark.parametrize(
    "question",
    [
        "有人说只要快照完整，库存数据就必定准确，这个推论可靠吗？",
        "如果排除掉损坏的设备，其余就全都满足校准条件吗？",
        "在两份抽检里各有三件和四件合格，其中一件重复，总共合格多少件？",
        "厂房长九米宽八米，通道占掉两米宽，剩下多宽？",
        "领队、文员和仓管同时签到，只有文员和领队领取了护具，哪些人还没领？",
        "计费每半小时向上取整，乘车一个小时又五分钟，按几个时段计？",
        "装置甲同时收到启动与停止，其中停止优先，甲没有复位，还能启动吗？",
    ],
)
@pytest.mark.asyncio
async def test_applied_constraints_reach_expert_before_speech(question):
    p = await turn(question, reply="需要核对所有约束。")
    assert p.stats.reasoning_requested
    assert "逆向检查" in p.inputs["reasoning"][0]["content"]


@pytest.mark.parametrize(
    "question",
    [
        "请简述 HTTP 301 和 302 的区别。",
        "安卓十三和十四分别介绍一下。",
        "解释两个常用测试方法。",
        "只给线索，先买两份，再买三份，还剩多少？",
        "数字一和零在二进制里表示什么？",
    ],
)
def test_version_names_lookups_and_hints_keep_fast_path(question):
    assert not policy.needs_reasoning(question)


def test_receipt_is_scoped_to_failure_stage():
    token = {"failure_stage": "tts", "failure_code": "timeout", "tts_wait": "committed"}
    assert safe_metrics(token) == token
    assert "tts_wait" not in safe_metrics({**token, "failure_stage": "asr"})


@pytest.mark.asyncio
async def test_repeated_stop_is_not_a_new_synthesis_request():
    p = await turn("请解释进程和线程的关系。", reply="线程是进程内的执行单元。……")
    assert p.spoken == ["线程是进程内的执行单元。"]
    assert p.stats.script_matched and p.stats.tts_started == 1
