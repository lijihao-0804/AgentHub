"""Local speech barriers only. No external model, audio or persistent store."""

import asyncio

import pytest

from packages.voice import foreground, policy
from tests.unit import test_voice_transport as route
from tests.unit.test_voice_duplex_v5 import Streams

lab = route.lab
QUESTION = "只要水位升高就一定有降雨吗？请举个反例。"
SHORT = "先看水位。"
BRIDGE = "先看水位，试找反例。"


@pytest.mark.parametrize(
    ("question", "line", "step"),
    [
        (QUESTION, SHORT, "试找反例"),
        ("库存先增加再减少，最后剩多少？", "先看看库存的变化。", "逐步推演"),
        ("如何计算加权平均成本？", "我们从成本说起。", "权重"),
        ("电量降幅有多大？", "先看电量。", "基准"),
        ("车速的分位数怎么算？", "先看车速。", "排序定位"),
        ("容量的上界怎么推导？", "先看容量。", "检查边界"),
        ("怎样证明两个集合等价？", "先看集合。", "双向推导"),
        ("抽到红球的概率呢？", "先看红球。", "明确事件"),
        ("水箱每分钟流入两升，多久装满？", "先看水箱。", "统一单位"),
        ("仅凭航速能推出里程吗？", "从航速说起。", "核对前提"),
    ],
)
def test_one_bounded_nonverdict_method(question, line, step):
    assert foreground.accept(question, line) == line
    spoken = foreground._handoff(question, line)
    assert step in spoken and 8 <= len(spoken) <= 12
    assert spoken.count("。") == 1 and "已" not in spoken.replace("已知前提", "")
    policy.admit_speech(spoken)


def test_no_borrowing_instructions_or_obsolete_cues():
    for q in ("『举个反例』，水位指什么？", "举个反例，改问水位的定义", "水位怎么量，不要举反例"):
        assert foreground._handoff(q, foreground.accept(q, SHORT)) == SHORT
    for injected in ("已验证", "实测", "测试通过", "已核实", "已确认"):
        assert not foreground.accept(injected + "吗？举个反例", f"先看{injected}。")
    assert not foreground.accept("水位，改问气温，请举个反例", SHORT)
    assert not foreground.accept(QUESTION, "先看水位，已验证。")
    assert not foreground.accept("我的密码是水位，举个反例", SHORT)


def test_pcm_before_both_receipts_and_single_metered_queue(lab):
    lab.provider.text = QUESTION
    release = asyncio.Event()
    billed = asyncio.Event()
    answer = "不一定。上游放水也会抬高水位。"

    async def generate(messages, *, purpose, max_tokens, usage):
        lab.provider.calls.append(purpose)
        if purpose == "foreground":
            assert max_tokens == 80
            for token in SHORT:
                yield token
            await release.wait()
            yield "我已核实。"
            usage.foreground_in, usage.foreground_out = 90, 9
            billed.set()
        else:
            assert purpose == "reasoning"
            async with asyncio.timeout(3):
                await billed.wait()
            yield "先看"
            yield " 水位。" + answer
            usage.expert_in, usage.expert_out = 150, 24

    lab.provider.generate = generate
    with lab.open() as ws:
        route.start(ws)
        assert route.until(ws, "answer")["text"] == BRIDGE
        route.until(ws, "pcm")
        assert not billed.is_set()
        ws.portal.call(release.set)
        assert route.until(ws, "done")["text"] == BRIDGE + answer
    metrics = route.result(lab, "SUCCEEDED")["metrics"]
    assert metrics["tts_characters"] == 2 * len(BRIDGE + answer)
    assert metrics["usage_complete"] and metrics["foreground_out"] == 9
    assert metrics["script_matched"] and metrics["foreground_used"]
    assert lab.provider.calls.count("foreground") == lab.provider.calls.count("reasoning") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", ["先看准点率。", "先看准点率，试找反例。", "先看准点率并不够。"])
async def test_drop_only_exact_complete_repeat(repeat):
    s = Streams()
    s.tokens = ["先看准点率。"]
    s.answer = [*repeat, "还要看延误时长。"]
    async with s.turn() as parts:
        s.speak.set()
        assert await anext(parts) == (True, "先看准点率，试找反例。")
        s.receipt.set()
        await s.closed.wait()
        s.reply.set()
        s.finish.set()
        rest = "".join([chunk async for intro, chunk in parts if not intro])
        assert rest == (repeat if "不够" in repeat else "") + "还要看延误时长。"


@pytest.mark.asyncio
async def test_short_candidate_never_queues_after_expert_or_on_close():
    for expert_first in (True, False):
        s = Streams()
        s.tokens = ["先看准点率。"]
        async with s.turn() as parts:
            if expert_first:
                s.reply.set()
            s.speak.set()
            assert await anext(parts) == (
                (False, "无法推出。") if expert_first else (True, "先看准点率，试找反例。")
            )
        assert s.closed.is_set() and s.expert_closed.is_set()
        assert not s.stats.usage.complete and len(s.calls) == 1


@pytest.mark.parametrize("term", ["数据包往返时间", "申请人平均年龄", "流量监测器读数"])
def test_keep_long_noun_intact_without_a_second_clause(term):
    question = f"{term}越大，表现就一定越好吗？请举一个反例。"
    line = f"先看{term}。"
    assert foreground.accept(question, line) == line
    assert foreground._handoff(question, line) == line
