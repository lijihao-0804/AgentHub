"""In-process synthetic speech provider for isolated local QA only."""

import asyncio
import math
import struct
from contextlib import asynccontextmanager


class FakeProvider:
    def __init__(
        self,
        text="什么是死锁？",
        answer="死锁是多个线程相互等待对方持有的资源，无法继续执行。可统一加锁顺序，避免循环等待。",
    ):
        self.text = text
        self.answer = answer
        self.calls = []

    async def recognize(self, frames, usage):
        self.calls.append("asr")
        n = 0
        async for block in frames:
            n += len(block)
        usage.asr_seconds = math.ceil(n / 32000)
        return self.text

    async def generate(self, messages, *, purpose, max_tokens, usage):
        self.calls.append(purpose)
        meter = "expert" if purpose == "reasoning" else purpose
        setattr(usage, meter + "_in", 140)
        setattr(usage, meter + "_out", 30)
        text = "1" if purpose == "classifier" else self.answer
        for pos in range(0, len(text), 4):
            await asyncio.sleep(0.005)
            yield text[pos : pos + 4]

    @asynccontextmanager
    async def speaker(self, usage):
        async def speak(text):
            self.calls.append("tts")
            usage.tts_characters += len(text) * 2
            chunk = b"".join(
                struct.pack("<h", int(1150 * math.sin(math.pi * 440 * i / 12000)))
                for i in range(1200)
            )
            for _ in range(10):
                await asyncio.sleep(0.025)
                yield chunk

        yield speak
