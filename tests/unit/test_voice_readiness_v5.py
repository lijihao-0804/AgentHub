"""Only anonymous transport preparation may overlap an authorized recognition."""

import asyncio

import pytest

from apps.api import voice_service
from packages.voice import policy
from packages.voice.contracts import Usage, VoiceError


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "unavailable", "cancel", "revoked", "denied"])
async def test_anonymous_dial_lives_with_recognition(monkeypatch, outcome):
    entered, settled, blocked, stop = (asyncio.Event() for _ in range(4))

    async def verify(ws, grant):
        assert not entered.is_set()
        if outcome == "denied":
            stop.set()

    class Adapter:
        async def prewarm(self, *, paired):
            assert paired is True
            entered.set()
            try:
                if outcome == "unavailable":
                    raise OSError
                await blocked.wait()
            finally:
                settled.set()

        async def recognize(self, frames, usage):
            await asyncio.wait_for(entered.wait(), 2)
            if outcome == "cancel":
                await blocked.wait()
            if outcome == "revoked":
                stop.set()
            return "解释一下背压。"

    monkeypatch.setattr(voice_service, "recheck_voice", verify)
    provider = voice_service.AuthorizedProvider(Adapter(), None, None, stop)
    task = asyncio.create_task(provider.recognize(None, Usage()))
    if outcome == "cancel":
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome in ("denied", "revoked"):
        with pytest.raises(VoiceError, match="revoked"):
            await task
    else:
        assert await task == "解释一下背压。"
    assert entered.is_set() == settled.is_set() == (outcome != "denied")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("只要所有分区分别有序，就能保证合并后全局有序吗？", True),
        ("如果样本全合格，能断定下一批一定合格吗？", True),
        ("假设两边显示金额相同，能否据此推出所有明细都一致？", True),
        ("什么条件下这条结论成立，反过来也成立吗？", True),
        ("分别介绍三种队列以及它们的用途。", False),
        ("什么叫必要条件和充分条件？", False),
        ("只要提示，如果检查都通过就能保证没有问题吗？", False),
        ("已知两个版本，告诉我有什么区别。", False),
    ],
)
def test_reasoning_on_interacting_premises(text, expected):
    assert policy.needs_reasoning(text) is expected
