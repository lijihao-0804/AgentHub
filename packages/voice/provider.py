"""Beijing voice transport. Only the stateless HTTP pool outlives a turn."""

import asyncio
import base64
import json
import logging
import re
import uuid
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from typing import Literal

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .contracts import (
    ASR,
    EXPERT,
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_SPEECH_CHARS,
    TTS,
    VOICE,
    Speak,
    Usage,
    VoiceError,
)

# Frame-level debug logging can include both Authorization and speech.
_SILENT = logging.Logger("voice.transport", level=logging.CRITICAL + 1)
_SILENT.disabled = True


class _Direct(connect):
    # websockets follows redirects even with proxy=None.
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


@contextmanager
def _boundary(usage: Usage, code: str):
    try:
        yield
    except VoiceError:
        usage.complete = False
        raise
    except (TimeoutError, httpx.TimeoutException):
        usage.complete = False
        raise VoiceError(f"{code}_timeout") from None
    except ConnectionClosed:
        usage.complete = False
        raise VoiceError(f"{code}_disconnected") from None
    except Exception:
        usage.complete = False
        raise VoiceError(code) from None
    except BaseException:
        usage.complete = False
        raise


def _count(receipt, key: str, usage: Usage) -> int:
    value = receipt.get(key) if isinstance(receipt, dict) else None
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        usage.complete = False
        return 0
    return value


async def _send(ws, kind, **data):
    event = dict(type=kind, event_id="evt_" + uuid.uuid4().hex, **data)
    async with asyncio.timeout(5):
        await ws.send(json.dumps(event, ensure_ascii=False))


async def _receive(ws, timeout=12):
    async with asyncio.timeout(timeout):
        event = json.loads(await ws.recv())
    if event["type"] == "error" or event["type"].endswith(".failed"):
        raise VoiceError("voice_upstream")
    return event


async def _lines(response: httpx.Response) -> AsyncIterator[bytes]:
    # Bound even an unterminated SSE line. Decode only complete data records.
    pending = b""
    remaining = 1 << 20
    async for chunk in response.aiter_bytes():
        remaining -= len(chunk)
        if remaining < 0:
            raise VoiceError("voice_stream_limit")
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            yield line
    if pending:
        yield pending


class AliyunVoiceProvider:
    def __init__(self, host: str, api_key: str):
        if not isinstance(host, str) or not re.fullmatch(
            r"ws-[a-z0-9]{1,60}\.cn-beijing\.maas\.aliyuncs\.com", host
        ):
            raise VoiceError("voice_host")
        if not isinstance(api_key, str) or not re.fullmatch(r"[!-~]{1,4096}", api_key):
            raise VoiceError("voice_credential")
        self._host = host
        self._headers = {"Authorization": "Bearer " + api_key}
        self._http = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(12, connect=5),
            limits=httpx.Limits(
                max_connections=32, max_keepalive_connections=16, keepalive_expiry=30
            ),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    @asynccontextmanager
    async def _session(self, model, config, usage):
        with _boundary(usage, "voice_connect"):
            if self._http.is_closed:
                raise VoiceError("voice_closed")
            ws = await _Direct(
                f"wss://{self._host}/api-ws/v1/realtime?model={model}",
                additional_headers=self._headers,
                proxy=None,
                compression=None,
                logger=_SILENT,
                open_timeout=6,
                # ASR teardown is on the critical path from final transcript to routing.
                close_timeout=0.08 if model == ASR else 1,
                max_size=1 << 20,
            )
        try:
            with _boundary(usage, "voice_handshake"):
                async with asyncio.timeout(6):
                    if (await _receive(ws))["type"] != "session.created":
                        raise VoiceError("voice_session")
                    await _send(ws, "session.update", session=config)
                    if (await _receive(ws))["type"] != "session.updated":
                        raise VoiceError("voice_session")
            yield ws
        finally:
            # Never reuse a stateful connection, including on barge-in.
            with _boundary(usage, "voice_close"):
                await ws.close()

    async def recognize(self, frames: AsyncIterable[bytes], usage: Usage) -> str:
        config = dict(
            input_audio_format="pcm",
            sample_rate=16000,
            input_audio_transcription={"language": "zh"},
            turn_detection=None,
        )
        with _boundary(usage, "voice_asr"):
            async with self._session(ASR, config, usage) as ws, asyncio.timeout(45):
                committed = False

                async def upload():
                    nonlocal committed
                    total = 0
                    async for frame in frames:
                        if not isinstance(frame, bytes) or not frame or len(frame) % 2:
                            raise VoiceError("voice_pcm")
                        total += len(frame)
                        if total > MAX_INPUT_BYTES:
                            raise VoiceError("voice_input_limit")
                        await _send(
                            ws,
                            "input_audio_buffer.append",
                            audio=base64.b64encode(frame).decode("ascii"),
                        )
                    if not total:
                        raise VoiceError("voice_empty")
                    committed = True
                    await _send(ws, "input_audio_buffer.commit")

                async def listen():
                    while True:
                        # Manual commit may produce no partials for the entire recording.
                        event = await _receive(ws, 45)
                        if event["type"] == "conversation.item.input_audio_transcription.completed":
                            if not committed:
                                raise VoiceError("voice_early_final")
                            return event

                tasks = [asyncio.create_task(upload()), asyncio.create_task(listen())]
                try:
                    _, final = await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                usage.asr_seconds += _count(final.get("usage"), "duration", usage)
                text = final["transcript"]
                if not isinstance(text, str) or not text.strip():
                    raise VoiceError("voice_transcript")
                await _send(ws, "session.finish")
                return text.strip()

    @asynccontextmanager
    async def speaker(self, usage: Usage) -> AsyncIterator[Speak]:
        config = dict(
            mode="commit",
            voice=VOICE,
            language_type="Chinese",
            response_format="pcm",
            sample_rate=24000,
        )
        async with self._session(TTS, config, usage) as ws:
            closed = False
            ready = True
            total = chars = 0
            seen = set()

            async def speak(text: str) -> AsyncIterator[bytes]:
                nonlocal ready, total, chars
                if closed or not ready:
                    raise VoiceError("voice_speaker_unavailable")
                if (
                    not isinstance(text, str)
                    or not text.strip()
                    or (chars + len(text) > MAX_SPEECH_CHARS)
                ):
                    raise VoiceError("voice_text")
                ready = False
                chars += len(text)
                with _boundary(usage, "voice_tts"):
                    await _send(ws, "input_text_buffer.append", text=text)
                    await _send(ws, "input_text_buffer.commit")
                    current = None
                    before = total
                    for _ in range(4096):
                        if closed:
                            raise VoiceError("voice_speaker_unavailable")
                        event = await _receive(ws)
                        if closed:
                            raise VoiceError("voice_speaker_unavailable")
                        kind = event["type"]
                        response = event.get("response", {})
                        rid = event.get("response_id") or response.get("id")
                        if rid:
                            if rid in seen or current not in (None, rid):
                                raise VoiceError("voice_response")
                            current = rid
                        if kind == "response.audio.delta":
                            pcm = base64.b64decode(event["delta"], validate=True)
                            total += len(pcm)
                            if not pcm or len(pcm) % 2 or total > MAX_OUTPUT_BYTES:
                                raise VoiceError("voice_output_limit")
                            yield pcm
                        elif kind == "response.done":
                            characters = _count(response.get("usage"), "characters", usage)
                            if not characters:
                                usage.complete = False
                            usage.tts_characters += characters
                            if response.get("status") != "completed" or total == before:
                                raise VoiceError("voice_tts_incomplete")
                            if current:
                                seen.add(current)
                            ready = True
                            return
                    raise VoiceError("voice_event_limit")

            try:
                yield speak
                if ready:
                    with _boundary(usage, "voice_tts"):
                        await _send(ws, "session.finish")
            finally:
                closed = True
                if not ready:
                    usage.complete = False
                ready = False

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        purpose: Literal["classifier", "expert"],
        max_tokens: int,
        usage: Usage,
    ) -> AsyncIterator[str]:
        if purpose not in ("classifier", "expert") or type(max_tokens) is not int or max_tokens < 1:
            raise VoiceError("voice_generation")
        payload = dict(
            model=EXPERT,
            messages=messages,
            max_tokens=max_tokens,
            enable_thinking=False,
            stream=True,
            stream_options={"include_usage": True},
            temperature=0.1,
        )
        with _boundary(usage, "voice_generate"):
            # Direct Request avoids sending cookies from another turn.
            request = httpx.Request(
                "POST",
                f"https://{self._host}/compatible-mode/v1/chat/completions",
                headers=self._headers,
                json=payload,
            )
            response = await self._http.send(request, stream=True)
            try:
                if response.status_code != 200:
                    raise VoiceError("voice_http")
                length = 0
                stopped = billed = False
                async for line in _lines(response):
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        if not stopped or not length:
                            raise VoiceError("voice_incomplete")
                        if not billed:
                            usage.complete = False
                        return
                    event = json.loads(data)
                    if event.get("model") != EXPERT or "error" in event:
                        raise VoiceError("voice_model")
                    if event.get("usage") is not None:
                        if billed:
                            raise VoiceError("voice_receipt")
                        billed = True
                        incoming = _count(event["usage"], "prompt_tokens", usage)
                        outgoing = _count(event["usage"], "completion_tokens", usage)
                        if purpose == "expert":
                            usage.expert_in += incoming
                            usage.expert_out += outgoing
                        else:
                            usage.classifier_in += incoming
                            usage.classifier_out += outgoing
                    if not event.get("choices"):
                        continue
                    (choice,) = event["choices"]
                    if stopped or choice.get("finish_reason") not in (None, "stop"):
                        raise VoiceError("voice_incomplete")
                    stopped = choice.get("finish_reason") == "stop"
                    text = choice["delta"].get("content")
                    if text:
                        if not isinstance(text, str):
                            raise VoiceError("voice_content")
                        length += len(text)
                        if length > MAX_SPEECH_CHARS:
                            raise VoiceError("voice_text")
                        yield text
                raise VoiceError("voice_incomplete")
            finally:
                await response.aclose()
