"""Single-use AgentHub voice turn. IF supplies an authorized media stream and a sink."""

import asyncio
import base64
import json
import re
from contextlib import suppress
from time import perf_counter

from .policy import (
    ASR,
    DIRECT,
    HYBRID,
    OMNI,
    TOOL,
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

    async def omni(self, source):
        use_tool = self.arm == "B"
        prompt = HYBRID if use_tool else DIRECT
        admit(prompt, *([json.dumps(TOOL, ensure_ascii=False)] if use_tool else []))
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
        if use_tool:
            config["tools"] = [TOOL]
        async with self.adapter.realtime(OMNI, config) as ws:
            self.ws = ws
            await self.ingest(source, ws)
            await send(ws, "response.create")
            call = None
            while True:
                evt = await receive(ws)
                kind = evt["type"]
                if kind == "response.audio.delta":
                    await self.emit(evt)
                elif kind == "response.audio_transcript.delta":
                    self.result["said"] += evt["delta"]
                elif kind == "conversation.item.input_audio_transcription.completed":
                    self.heard(evt)
                elif kind == "response.function_call_arguments.done":
                    if not use_tool or call or self.result["draft"] or evt.get("name") != "expert":
                        raise ProviderError("forbidden_tool")
                    call = evt
                    self.mark("call")
                elif kind == "response.done":
                    response = evt["response"]
                    self.result["usage"].append(response.get("usage"))
                    if response.get("status") not in (None, "completed"):
                        raise ProviderError("incomplete")
                    if not call:
                        self.result["route"] = "expert" if self.result["draft"] else "direct"
                        break
                    question = json.loads(call["arguments"])
                    if set(question) != {"question"} or not isinstance(question["question"], str):
                        raise ProviderError("tool_schema")
                    self.result["tool_question"] = question["question"]
                    self.result["pre_tool_bytes"] = self.out
                    async for _ in self.expert(question["question"], False):
                        pass
                    output = json.dumps({"answer": self.result["draft"]}, ensure_ascii=False)
                    admit(
                        prompt, json.dumps(TOOL, ensure_ascii=False), question["question"], output
                    )
                    await send(
                        ws,
                        "conversation.item.create",
                        item={
                            "type": "function_call_output",
                            "call_id": call["call_id"],
                            "output": output,
                        },
                    )
                    call = None
                    await send(ws, "response.create")

    async def pipeline(self, source):
        asr_config = {
            "input_audio_format": "pcm",
            "sample_rate": 16000,
            "input_audio_transcription": {"language": "zh"},
            "turn_detection": None,
        }
        tts_config = {
            "mode": "commit",
            "voice": VOICE,
            "language_type": "Chinese",
            "response_format": "pcm",
            "sample_rate": 24000,
        }
        async with (
            self.adapter.realtime(ASR, asr_config) as mic,
            self.adapter.realtime(TTS, tts_config) as speaker,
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
            kind = intent(heard)
            self.result["intent"] = kind
            self.result["route"] = "expert" if kind == "tech" else "direct"

            async def speak(text):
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

            if kind == "tech":
                # Fetch the rest of the answer while the lead sentence is synthesized.
                lead = None
                buf = ""
                try:
                    async for part in self.expert(heard, True):
                        buf += part
                        if lead is None and re.search(r"^.{11,}[。！？；，]", buf):
                            lead = asyncio.create_task(speak(buf))
                            buf = ""
                    if lead:
                        await lead
                    if buf.strip():
                        await speak(buf)
                finally:
                    if lead and not lead.done():
                        lead.cancel()
                        with suppress(asyncio.CancelledError):
                            await lead
            else:
                await speak(simple_answer(heard, kind))
            await send(speaker, "session.finish")

    async def interrupt(self, task):
        if self.ws is not None and self.arm != "C":
            with suppress(Exception):
                async with asyncio.timeout(0.15):
                    await send(self.ws, "response.cancel")
                    self.result["cancel_sent"] = True
        # TTS has no response.cancel contract. Close it and any upstream stream.
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
