"""Single-use AgentHub voice turn. IF supplies an authorized media stream and a sink."""

import asyncio
import base64
import re
from contextlib import suppress
from time import perf_counter

from .policy import (
    ASR,
    CLASSIFY,
    DIRECT,
    HYBRID,
    OMNI,
    TTS,
    VOICE,
    admit,
    expert_context,
    intent,
    simple_answer,
)
from .provider import ProviderError, receive, send


class Turn:
    def __init__(self, adapter, arm, lookup):
        self.adapter = adapter
        self.lookup = lookup
        self.arm = arm
        self.ws = None
        self.out = 0
        self.started = False
        self.result = {"arm": arm, "usage": [], "cards": [], "draft": "", "said": "", "events": {}}

    def mark(self, key):
        self.result["events"].setdefault(key, round((perf_counter() - self.end) * 1000, 1))

    async def run(self, source, sink):
        if self.started or self.arm not in ("A", "B", "C"):
            raise ValueError("turn admission")
        self.started = True
        self.end = perf_counter()
        self.sink = sink
        try:
            async with asyncio.timeout(62):
                if self.arm == "C":
                    await self.pipeline(source)
                else:
                    await self.omni(source)
            if self.out == 0:
                raise ProviderError("silent")
            self.result["status"] = "ok"
        except asyncio.CancelledError:
            self.result["status"] = "interrupted"
            raise
        except ProviderError as e:
            self.result["status"] = "provider_" + str(e.code)
        except Exception as e:
            self.result["status"] = type(e).__name__
        finally:
            self.ws = None
        return self.result

    async def ingest(self, source, ws):
        n = 0
        async for chunk in source():
            n += len(chunk)
            if len(chunk) > 1280 or len(chunk) % 2 or n > 32000 * 16:
                raise ValueError("audio bound")
            await send(ws, "input_audio_buffer.append", audio=base64.b64encode(chunk).decode())
        if n < 3200:
            raise ValueError("empty")
        self.end = perf_counter()
        self.result["input_s"] = n / 32000
        await send(ws, "input_audio_buffer.commit")

    async def emit(self, event):
        data = base64.b64decode(event["delta"], validate=True)
        self.out += len(data)
        if self.out > 48000 * 40:
            raise ProviderError("duration_limit")
        self.mark("audio")
        await self.sink(data)

    async def expert(self, text, with_cards):
        self.mark("expert_start")
        ctx = expert_context(text, self.lookup, self.result, with_cards)
        async for part in self.adapter.expert(ctx, self.result):
            self.mark("expert_first")
            self.result["draft"] += part
            yield part
        self.mark("expert_end")

    def heard(self, event):
        self.mark("asr")
        self.result["heard"] = event.get("transcript", "")[:300]
        if event.get("usage"):
            self.result["asr_usage"] = event["usage"]

    async def route_hybrid(self, ws):
        # Do not let the speech model decide whether to bypass the specialist.
        async with asyncio.timeout(9):
            while True:
                event = await receive(ws)
                if event["type"] == "conversation.item.input_audio_transcription.completed":
                    self.heard(event)
                    break
                if event["type"].endswith("failed"):
                    raise ProviderError("missing_asr")
        text = self.result["heard"]
        kind = await self.classify(text)
        if kind == "tech":
            async for _ in self.expert(text, False):
                pass
            script = "口播稿：" + self.result["draft"]
            self.result["route"] = "expert"
        else:
            self.result["route"] = "direct"
            script = "口播稿：" + simple_answer(text, kind)
        self.result["script"] = script.removeprefix("口播稿：")
        admit(HYBRID, text, script)
        await send(
            ws,
            "conversation.item.create",
            item={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": script}],
            },
        )

    async def classify(self, text):
        kind = intent(text)
        if kind == "ambiguous":
            admit(CLASSIFY, text)
            messages = [dict(role="system", content=CLASSIFY), dict(role="user", content=text)]
            receipt = {}
            parts = [token async for token in self.adapter.expert(messages, receipt, max_tokens=4)]
            self.result["classifier_usage"] = receipt["expert_usage"]
            kind = {"1": "tech", "2": "control", "3": "social"}.get("".join(parts).strip())
            if not kind:
                raise ProviderError("invalid_intent")
        self.result["intent"] = kind
        return kind

    async def omni(self, source):
        prompt = HYBRID if self.arm == "B" else DIRECT
        admit(prompt)
        config = dict(
            modalities=["text", "audio"],
            voice=VOICE,
            instructions=prompt,
            audio={
                "input": {"format": {"type": "pcm", "sample_rate": 16000}},
                "output": {"format": {"type": "pcm", "sample_rate": 24000}},
            },
            input_audio_transcription={"model": ASR},
            turn_detection=None,
        )
        async with self.adapter.realtime(OMNI, config) as ws:
            self.ws = ws
            await self.ingest(source, ws)
            if self.arm == "B":
                await self.route_hybrid(ws)
            else:
                self.result["route"] = "direct"
            pending = []
            await send(ws, "response.create")
            while True:
                evt = await receive(ws)
                kind = evt["type"]
                if kind == "response.audio.delta":
                    if self.arm == "B":
                        pending.append(base64.b64decode(evt["delta"], validate=True))
                        if sum(map(len, pending)) > 48000 * 40:
                            raise ProviderError("duration_limit")
                    else:
                        await self.emit(evt)
                elif kind == "response.audio_transcript.delta":
                    self.result["said"] += evt["delta"]
                elif kind == "conversation.item.input_audio_transcription.completed":
                    self.heard(evt)
                elif kind == "response.function_call_arguments.done":
                    raise ProviderError("forbidden_tool")
                elif kind == "response.done":
                    response = evt["response"]
                    self.result["usage"].append(response.get("usage"))
                    if response.get("status") not in (None, "completed"):
                        raise ProviderError("incomplete")
                    break

        if self.arm == "B":
            await self.verify_playback(pending)

    async def verify_playback(self, pending):
        # Before releasing even the first PCM frame, compare the entire proposed
        # transcript with the approved text. Never substitute mid-speech.
        expected = self.result["script"]
        if self.result["said"] == expected and pending:
            self.result["playback"] = "verified_omni"
            for block in pending:
                self.out += len(block)
                self.mark("audio")
                await self.sink(block)
            return
        self.result["playback"] = "tts_replaced"
        self.result["candidate"] = self.result["said"]
        self.result["said"] = ""
        async with self.adapter.realtime(TTS, self.tts_config()) as speaker:
            self.ws = speaker
            await self.speak(speaker, expected)
            await send(speaker, "session.finish")

    @staticmethod
    def tts_config():
        return {
            "mode": "commit",
            "voice": VOICE,
            "language_type": "Chinese",
            "response_format": "pcm",
            "sample_rate": 24000,
        }

    async def speak(self, speaker, text):
        admit(text)
        self.result["said"] += text
        await send(speaker, "input_text_buffer.append", text=text)
        await send(speaker, "input_text_buffer.commit")
        while True:
            event = await receive(speaker)
            if event["type"] == "response.audio.delta":
                await self.emit(event)
            if event["type"] == "response.done":
                self.result["usage"].append(event["response"].get("usage"))
                if event["response"].get("status") not in (None, "completed"):
                    raise ProviderError("tts")
                break

    async def pipeline(self, source):
        asr_config = {
            "input_audio_format": "pcm",
            "sample_rate": 16000,
            "input_audio_transcription": {"language": "zh"},
            "turn_detection": None,
        }
        async with (
            self.adapter.realtime(ASR, asr_config) as mic,
            self.adapter.realtime(TTS, self.tts_config()) as speaker,
        ):
            self.ws = speaker
            await self.ingest(source, mic)
            while True:
                event = await receive(mic)
                if event["type"] == "conversation.item.input_audio_transcription.completed":
                    self.heard(event)
                    break
                if event["type"].endswith("failed"):
                    raise ProviderError("asr")
            await send(mic, "session.finish")
            heard = self.result["heard"]
            kind = await self.classify(heard)
            self.result["route"] = "expert" if kind == "tech" else "direct"

            if kind == "tech":
                # Fetch the rest of the answer while the lead sentence is synthesized.
                lead = None
                buf = ""
                try:
                    async for part in self.expert(heard, True):
                        buf += part
                        if lead is None and re.search(r"^.{11,}[。！？；，]", buf):
                            lead = asyncio.create_task(self.speak(speaker, buf))
                            buf = ""
                    if lead:
                        await lead
                    if buf.strip():
                        await self.speak(speaker, buf)
                finally:
                    if lead and not lead.done():
                        lead.cancel()
                        with suppress(asyncio.CancelledError):
                            await lead
            else:
                await self.speak(speaker, simple_answer(heard, kind))
            await send(speaker, "session.finish")

    async def interrupt(self, task):
        if self.ws is not None and self.arm != "C" and not self.result.get("playback"):
            with suppress(Exception):
                async with asyncio.timeout(0.15):
                    await send(self.ws, "response.cancel")
                    self.result["cancel_sent"] = True
        # TTS has no response.cancel contract. Close it and any upstream stream.
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
