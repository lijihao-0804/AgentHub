"""Synthetic transcript pairs only. No audio, provider or evaluation data."""

from dataclasses import FrozenInstanceError, fields

import pytest

from packages.voice.ambiguity import Ambiguity, assess


@pytest.mark.parametrize("ending", ["七。", "7?", "７？", " 七 呢？"])
def test_question_like_scalar_needs_verification(ending: str) -> None:
    result = assess("先加入四个，再取出两个，此时剩下" + ending)
    assert result.risk and result.force_reasoning
    assert result.reason == "question_number"
    assert "验算" in result.guidance


@pytest.mark.parametrize(
    "text",
    [
        "十四减去八等于七",
        "请问余数是7？",
        "写入3，删除2，返回七。",
        "先移动两个，再翻转，结果为７？",
        "先 PUSH 9，然后 pop，返回七。",
    ],
)
def test_possible_question_word(text: str) -> None:
    assert assess(text).reason == "question_number"


@pytest.mark.parametrize(
    "text",
    [
        "先写入甲，再移除乙，此时还剩几个？",
        "先插入 A 再删除 B，返回什么",
        "依次执行两次交换，最终状态呢？",
        "连续弹出两次，结果是不是七？",
        "先加入一组再取出一组，实测结果是7。",
    ],
)
def test_trace_is_not_itself_asr_noise(text: str) -> None:
    result = assess(text)
    assert not result.risk and result.force_reasoning


@pytest.mark.parametrize(
    "text",
    [
        "",
        "什么是回滚？",
        "先讲概念，再说有什么区别。",
        "先解释什么是事务，然后解释什么是隔离级别。",
        "请问初始值是七。",
        "请问项目的上限是7？",
        "先用新方案，然后解释删除有什么影响？",
        "请问是不是7？",
        "请问编号是17？",
        "请问耗时是7毫秒？",
        "请问值为负七？",
        "请问比例为0.7？",
        "请问比例为七成？",
        "请问值不是7？",
        "请问值不等于7？",
        "请问没有七？",
        "插入和删除有什么不同？",
        "删除操作是什么意思？",
        "先讲插入，再解释删除是什么意思？",
        "请问是七还是八？",
        "我们项目实测延迟降到了七毫秒，不是七秒。",
        "不是并发而是并行，两者有什么区别？",
        "最后一个值是七。",
        "HTTP 407 是什么？",
        "Java 17 默认使用什么？",
        "县城的交通调度系统出现延迟。",
        "巴西语言中的外来词",
        "爪哇岛的火山",
        "这段代码能够编译吗？",
        "怎样处理不对称的数据？",
    ],
)
def test_no_promotion(text: str) -> None:
    assert assess(text) == Ambiguity(False, "none", "", False)


@pytest.mark.parametrize(
    "text",
    [
        "西语言里指针的大小固定吗？",
        "派森的解释器是怎么工作的",
        "事物的隔离级别指什么？",
        "什么是进城调度",
    ],
)
def test_contextual_conflicts_only_ask_for_review(text: str) -> None:
    result = assess(text)
    assert result.risk and result.reason == "term_conflict"
    assert not result.force_reasoning
    assert "替换" in result.guidance


@pytest.mark.parametrize(
    "text",
    [
        "延迟是五秒，不对，是五毫秒。",
        "这个项目我负责设计，口误，我只参与了评审。",
        "不会阻塞，更正一下，是可能阻塞。",
        "我说反了，不是成功。",
        "阈值是十不对是十二。",
    ],
)
def test_repair_never_selects_a_replacement(text: str) -> None:
    result = assess(text)
    assert result.risk and result.reason == "self_repair"
    assert not result.force_reasoning
    assert all(word in result.guidance for word in ("数字", "单位", "否定", "项目事实"))


def test_overlapping_hints_are_fixed_and_private() -> None:
    prompt = "{}，说错了，派森的切片先删除再加入，结果是七？"
    result = assess(prompt.format("sample-A-1738"))
    assert result == assess(prompt.format("sample-B-4629"))
    assert result.risk and result.force_reasoning
    assert result.reason == "self_repair"
    assert all(word in result.guidance for word in ("同音", "疑问", "改口", "逐步"))
    assert len(result.guidance) <= 80
    assert [f.name for f in fields(result)] == ["risk", "reason", "guidance", "force_reasoning"]
    with pytest.raises(FrozenInstanceError):
        result.reason = "other"  # type: ignore[misc]
