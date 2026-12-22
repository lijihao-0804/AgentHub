"""No network, no holdout prompts and no billed calls."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from . import run
from .policy import admit, expert_context, intent
from .provider import Beijing
from .runtime import Turn


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("你好呀！", "social"),
        ("谢谢你", "social"),
        ("先停一下", "control"),
        ("等一下，请换一个问题。", "control"),
        ("下一道题", "control"),
        ("你好，请解释一下网络分层", "tech"),
        ("继续解释索引的原理。", "tech"),
        ("停顿时间为什么变长了", "tech"),
        ("二叉树层序遍历", "tech"),
    ],
)
def test_classification(phrase, expected):
    assert intent(phrase) == expected


def test_public_evidence_only_in_c():
    def lookup(text):
        return [dict(id=str(i), fact=text) for i in range(3)]

    result = {}
    expert_context("问", lambda x: pytest.fail("unexpected lookup"), result, False)
    assert result["cards"] == []
    data = expert_context("问", lookup, result, True)
    assert len(json.loads(data[1]["content"])["evidence"]) == 2
    assert result["cards"] == ["0", "1"]
    with pytest.raises(ValueError):
        admit("x" * 1801)


def test_reservations_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "OUT", tmp_path)
    monkeypatch.setattr(run, "MAX_SLOTS", 2)
    run.reserve(2)
    with pytest.raises(RuntimeError):
        run.reserve(1)
    assert len(list((tmp_path / "slots").iterdir())) == 2


def test_endpoint_and_lease():
    for host, key in (
        ("ws-x.cn-beijing.maas.aliyuncs.com", "longterm"),
        ("ws-x.cn-beijing.maas.aliyuncs.com.invalid", "st-abc"),
    ):
        with pytest.raises(ValueError):
            Beijing(host, key)


def test_interrupt_and_reuse():
    async def check():
        sent = []

        async def write(msg):
            sent.append(json.loads(msg)["type"])

        turn = Turn(None, "B", None)

        async def wait(source):
            turn.ws = SimpleNamespace(send=write)
            await asyncio.sleep(2)

        turn.omni = wait
        job = asyncio.create_task(turn.run(None, None))
        await asyncio.sleep(0)
        await turn.interrupt(job)
        assert sent == ["response.cancel"]
        assert turn.ws is None
        assert turn.result["status"] == "interrupted"
        with pytest.raises(ValueError):
            await turn.run(None, None)

    asyncio.run(check())


def test_stream_limits():
    async def feed():
        yield bytes(1282)

    with pytest.raises(ValueError):
        asyncio.run(Turn(None, "C", None).ingest(feed, None))


@pytest.mark.parametrize(
    ("question", "expert"),
    [
        ("你好呀，我们随便聊聊吧", False),
        ("暂停一下", False),
        ("介绍一下层序遍历", True),
        ("聊聊网络协议的原理", True),
    ],
)
def test_server_route_before_speech(question, expert):
    from time import perf_counter

    sent = []

    async def recv():
        return json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": question,
            }
        )

    async def write(raw):
        sent.append(json.loads(raw))

    async def complete(messages, result):
        yield "专家答复"

    turn = Turn(SimpleNamespace(expert=complete), "B", None)
    turn.end = perf_counter()
    asyncio.run(turn.route_hybrid(SimpleNamespace(recv=recv, send=write)))
    assert turn.result["route"] == ("expert" if expert else "direct")
    assert len(sent) == int(expert)
    if expert:
        assert sent[0]["item"]["content"][0]["text"] == "口播稿：专家答复"
