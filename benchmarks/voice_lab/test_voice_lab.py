"""No network, no holdout prompts and no billed calls."""

import asyncio
import json
from contextlib import asynccontextmanager
from time import perf_counter
from types import SimpleNamespace

import pytest

from . import run
from .audit import cost
from .policy import admit, expert_context, intent
from .provider import Beijing
from .runtime import Turn
from .score import load_judgments


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("你吃饭了吗？", "social"),
        ("能不能给我一点提示呀？", "control"),
        ("给个提示吧。", "control"),
        ("最近一切顺利吗？", "ambiguous"),
        ("给我提示一下线程死锁的原理", "tech"),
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


def test_costs_use_independent_output_modalities():
    omni = {
        "arm": "B",
        "input_s": 1.5,
        "usage": [
            {
                "input_tokens_details": {"text_tokens": 100, "audio_tokens": 10},
                "output_tokens_details": {"text_tokens": 20, "audio_tokens": 30},
            }
        ],
        "expert_usage": {"prompt_tokens": 50, "completion_tokens": 12},
    }
    assert cost(omni) == pytest.approx((330 + 270 + 400 + 3210 + 100 + 96) / 1e6 + 0.00066)
    tts = {
        "arm": "C",
        "asr_usage": {"duration": 2},
        "usage": [{"characters": 10}, {"characters": 90}],
    }
    assert cost(tts) == pytest.approx(0.01066)


def test_anonymous_grades_are_bijective():
    grade = {"tag": "blind", "intent": "tech", "ok": True}
    mapping = {"blind": ["test", "spoken"]}
    assert load_judgments(mapping, [grade])["test", "spoken"]["ok"]
    for malformed in ([], [grade, grade], [{**grade, "ok": "false"}], [{**grade, "tag": "other"}]):
        with pytest.raises(ValueError):
            load_judgments(mapping, malformed)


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
    assert len(sent) == 1
    if expert:
        assert sent[0]["item"]["content"][0]["text"] == "口播稿：专家答复"


@pytest.mark.parametrize("match", [False, True])
def test_no_unverified_samples_escape(match):
    delivered = []

    @asynccontextmanager
    async def session(model, config):
        async def send(msg):
            assert json.loads(msg)["type"] == "session.finish"

        yield SimpleNamespace(send=send)

    async def sink(pcm):
        delivered.append(pcm)

    async def replacement(ws, text):
        assert not delivered
        assert text == "必要条件"
        await sink(b"replacement")

    turn = Turn(SimpleNamespace(realtime=session), "B", None)
    turn.sink = sink
    turn.speak = replacement
    turn.end = perf_counter()
    turn.result.update(script="必要条件", said="必要条件" if match else "充分条件")
    asyncio.run(turn.verify_playback([b"candidate"]))
    assert delivered == ([b"candidate"] if match else [b"replacement"])


def test_ambiguous_intent_is_separate_from_specialist():
    async def classify(messages, result, *, max_tokens):
        assert max_tokens == 4
        result["expert_usage"] = {"prompt_tokens": 3, "completion_tokens": 1}
        yield "3"

    turn = Turn(SimpleNamespace(expert=classify), "C", None)
    assert asyncio.run(turn.classify("近来一切顺利吗")) == "social"
    assert "classifier_usage" in turn.result
    assert "expert_usage" not in turn.result
