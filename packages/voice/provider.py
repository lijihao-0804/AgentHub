"""Beijing voice transport. Only the HTTP pool and TLS settings outlive a turn."""

import asyncio
import base64
import json
import logging
import re
import ssl
import unicodedata
import uuid
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from time import monotonic as _clock
from typing import Literal

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .contracts import (
    ASR,
    EXPERT,
    FOREGROUND,
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_SPEECH_CHARS,
    TTS,
    VOICE,
    Speak,
    Usage,
    VoiceError,
)
from .profile import MAX_GENERATION_TOKENS, MAX_PROMPT_BYTES

# Frame-level debug logging can include both Authorization and speech.
_SILENT = logging.Logger("voice.transport", level=logging.CRITICAL + 1)
_SILENT.disabled = True
_TTS_PROGRESS_SECONDS = 12
# Only unambiguous prose separators. ASCII punctuation can be code or math.
_PROSE_PAUSES = "。，、！？；：…“”‘’「」『』"
# A long-idle TCP socket may still look locally open. Do not carry it
# across a long answer or a break between recordings.
_KEEPALIVE_SECONDS = 9


class _GenerationPool(httpx.AsyncBaseTransport):
    """Lazy, direct HTTP transport. Never populate the client's shared cookie jar."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._transport: httpx.AsyncHTTPTransport | None = None
        self._closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        async with self._lock:
            if self._closed:
                raise VoiceError("voice_closed")
            if self._transport is None:
                # HTTPX loads its CA bundle synchronously. Keep its TLS policy
                # separate from the websocket context (including ALPN).
                tls = await asyncio.to_thread(httpx.create_ssl_context, trust_env=False)
                self._transport = httpx.AsyncHTTPTransport(
                    verify=tls,
                    trust_env=False,
                    retries=0,
                    limits=httpx.Limits(
                        max_connections=32,
                        max_keepalive_connections=16,
                        keepalive_expiry=_KEEPALIVE_SECONDS,
                    ),
                )
        response = await self._transport.handle_async_request(request)
        response.headers.pop("set-cookie", None)
        return response

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            if self._transport is not None:
                await self._transport.aclose()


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


def _response_id(event: dict) -> str | None:
    # Qwen uses response.id on created/done and response_id on deltas.
    # Validate both when present, before emitting PCM or charging a receipt.
    response = event.get("response", {})
    if not isinstance(response, dict):
        raise VoiceError("voice_response")
    rid = event.get("response_id", response.get("id"))
    if "response_id" in event or "id" in response or event["type"].startswith("response."):
        if not isinstance(rid, str) or not rid.strip() or response.get("id", rid) != rid:
            raise VoiceError("voice_response")
    return rid


async def _close(ws, usage: Usage) -> None:
    with _boundary(usage, "voice_close"):
        try:
            # Allow the websocket's own close timeout (at most 1s) to fire first.
            async with asyncio.timeout(1.25):
                await ws.close()
        except TimeoutError:
            transport = getattr(ws, "transport", None)
            if transport is not None:
                transport.abort()
            raise


async def _join_close(task: asyncio.Task[None], usage: Usage) -> None:
    # A second cancel must not interrupt cleanup either. Observe any close
    # failure even when the caller's cancellation takes precedence.
    joined = asyncio.gather(task, return_exceptions=True)
    cancelled = None
    while not joined.done():
        try:
            await asyncio.shield(joined)
        except asyncio.CancelledError as exc:
            usage.complete = False
            cancelled = exc
    if cancelled is not None:
        raise cancelled
    task.result()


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


async def _truncated_receipt(lines: AsyncIterator[bytes], model: str) -> dict:
    """Read only the next usage frame on the same POST. Never resume output."""
    try:
        async with asyncio.timeout(0.5):
            for _ in range(16):
                line = await anext(lines, None)
                if line is None:
                    break
                if not line.strip() or line.startswith(b":"):
                    continue
                if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                    break
                event = json.loads(line[5:])
                if (
                    isinstance(event, dict)
                    and event.get("model") == model
                    and "error" not in event
                    and event.get("choices") == []
                    and isinstance(event.get("usage"), dict)
                ):
                    return event
                break
    except (TimeoutError, httpx.HTTPError, ValueError):
        pass
    raise VoiceError("voice_incomplete")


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
        self._tls: ssl.SSLContext | None = None
        self._tls_lock = asyncio.Lock()
        self._asr_closes: dict[int, asyncio.Task[None] | None] = {}
        self._warm_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            transport=_GenerationPool(),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(12, connect=5),
        )

    async def prewarm(self, *, paired: bool = False) -> bool:
        """Anonymous connections only. No model request, billing or user context."""
        if self._http.is_closed or self._warm_lock.locked():
            return False

        async def dial():
            try:
                async with asyncio.timeout(3):
                    request = httpx.Request("HEAD", f"https://{self._host}/")
                    response = await self._http.send(request)
                    return (
                        not response.is_redirect
                        and "close" not in response.headers.get("connection", "").lower()
                    )
            except (httpx.HTTPError, OSError, RuntimeError, VoiceError):
                return False

        async with self._warm_lock:
            if not paired:
                return await dial()
            # HTTP/1.1 cannot multiplex the concurrent foreground and expert
            # streams. A single warm connection leaves one cold on the first turn.
            return any(await asyncio.gather(dial(), dial()))

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _tls_context(self) -> ssl.SSLContext:
        # The first concurrent ASR/TTS pair loads the system trust store once,
        # off the event loop. Each dial still performs a separate TLS handshake.
        async with self._tls_lock:
            if self._tls is None:
                self._tls = await asyncio.to_thread(ssl.create_default_context)
            return self._tls

    @asynccontextmanager
    async def _speaker_scope(self, usage: Usage):
        # run_turn opens the speaker concurrently with recognition. Both paths
        # hold the same live per-turn Usage, whose counters are not a unique key.
        key = id(usage)
        if key in self._asr_closes:
            raise VoiceError("voice_speaker_unavailable")
        self._asr_closes[key] = None
        try:
            yield
        finally:
            task = self._asr_closes.pop(key)
            if task is not None:
                await _join_close(task, usage)

    @asynccontextmanager
    async def _session(self, model, config, usage):
        with _boundary(usage, "voice_connect"):
            if self._http.is_closed:
                raise VoiceError("voice_closed")
            ws = await _Direct(
                f"wss://{self._host}/api-ws/v1/realtime?model={model}",
                additional_headers=self._headers,
                proxy=None,
                ssl=await self._tls_context(),
                compression=None,
                logger=_SILENT,
                open_timeout=6,
                close_timeout=0.08 if model == ASR else 1,
                max_size=1 << 20,
            )
        finished = False
        try:
            with _boundary(usage, "voice_handshake"):
                async with asyncio.timeout(6):
                    # Overlap the static config with the server greeting. An
                    # immediately failed greeting still prevents any write.
                    greeting = asyncio.create_task(_receive(ws))
                    try:
                        await asyncio.sleep(0)
                        if greeting.done() and greeting.result()["type"] != "session.created":
                            raise VoiceError("voice_session")
                        await _send(ws, "session.update", session=config)
                        if (await greeting)["type"] != "session.created":
                            raise VoiceError("voice_session")
                    finally:
                        if not greeting.done():
                            greeting.cancel()
                        await asyncio.gather(greeting, return_exceptions=True)
                    if (await _receive(ws))["type"] != "session.updated":
                        raise VoiceError("voice_session")
            yield ws
            finished = True
        finally:
            # Only overlap the close handshake after final + receipt processing
            # and a successful session.finish. Standalone calls and failures
            # still close inline. No websocket is ever handed to another turn.
            key = id(usage)
            if (
                finished
                and model == ASR
                and key in self._asr_closes
                and self._asr_closes[key] is None
            ):
                task = asyncio.create_task(_close(ws, usage))
                self._asr_closes[key] = task
                # Start closing now and surface synchronous close failures here.
                await asyncio.sleep(0)
                if task.done() and self._asr_closes.get(key) is task:
                    self._asr_closes[key] = None
                    task.result()
            else:
                await _join_close(asyncio.create_task(_close(ws, usage)), usage)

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
                            # Retain the receipt even if the upload is cancelled
                            # while draining the already dispatched commit.
                            usage.asr_seconds += _count(event.get("usage"), "duration", usage)
                            return event

                tasks = [asyncio.create_task(upload()), asyncio.create_task(listen())]
                try:
                    _, final = await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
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
        async with self._speaker_scope(usage), self._session(TTS, config, usage) as ws:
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
                    or (chars + len(text) > MAX_SPEECH_CHARS)
                    or not any(
                        c not in _PROSE_PAUSES
                        and not c.isspace()
                        and unicodedata.category(c) not in ("Cf", "Cc")
                        for c in text
                    )
                ):
                    raise VoiceError("voice_text")
                ready = False
                chars += len(text)
                with _boundary(usage, "voice_tts"):
                    await _send(ws, "input_text_buffer.append", text=text)
                    if closed:
                        raise VoiceError("voice_speaker_unavailable")
                    deadline = _clock() + _TTS_PROGRESS_SECONDS
                    await _send(ws, "input_text_buffer.commit")
                    current = None
                    committed = audio_done = audible = False
                    before = total
                    for _ in range(4096):
                        if closed:
                            raise VoiceError("voice_speaker_unavailable")
                        # A control message or silent block is not first sound.
                        # Keep the deadline across recv calls, never across a
                        # downstream yield of audible PCM (backpressure).
                        remaining = deadline - _clock()
                        try:
                            if remaining <= 0:
                                raise TimeoutError
                            event = await _receive(ws, remaining)
                        except TimeoutError:
                            # No event IDs, text or provider messages in a durable receipt.
                            wait = (
                                "receipt"
                                if audio_done
                                else "more_audio"
                                if audible
                                else "first_audio"
                                if current
                                else "committed"
                                if committed
                                else "response"
                            )
                            raise VoiceError("voice_tts_timeout", tts_wait=wait) from None
                        if closed:
                            raise VoiceError("voice_speaker_unavailable")
                        kind = event["type"]
                        if kind == "input_text_buffer.committed":
                            # Acknowledgement is neither audio progress nor a usage receipt.
                            committed = True
                        if kind == "session.finished":
                            raise VoiceError("voice_tts_incomplete")
                        rid = _response_id(event)
                        if rid:
                            if rid in seen or current not in (None, rid):
                                raise VoiceError("voice_response")
                            current = rid
                        if kind == "response.audio.delta":
                            if audio_done:
                                raise VoiceError("voice_response")
                            pcm = base64.b64decode(event["delta"], validate=True)
                            total += len(pcm)
                            if not pcm or len(pcm) % 2 or total > MAX_OUTPUT_BYTES:
                                raise VoiceError("voice_output_limit")
                            yield pcm
                            if pcm.count(0) != len(pcm):
                                audible = True
                                deadline = _clock() + _TTS_PROGRESS_SECONDS
                        elif kind == "response.audio.done":
                            audio_done = True
                        elif kind == "response.done":
                            response = event.get("response", {})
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
        purpose: Literal["classifier", "expert", "reasoning", "foreground"],
        max_tokens: int,
        usage: Usage,
    ) -> AsyncIterator[str]:
        if (
            type(purpose) is not str
            or purpose not in ("classifier", "expert", "reasoning", "foreground")
            or type(max_tokens) is not int
            or not 1 <= max_tokens <= MAX_GENERATION_TOKENS
            or (purpose == "reasoning" and max_tokens != 2048)
            or (purpose == "foreground" and max_tokens != 80)
        ):
            raise VoiceError("voice_generation")
        foreground = purpose == "foreground"
        if (
            type(messages) is not list
            or len(messages) > 64
            or any(
                type(m) is not dict
                or m.keys() != {"role", "content"}
                or m["role"] not in ("system", "user", "assistant")
                or type(m["content"]) is not str
                for m in messages
            )
            or len(json.dumps(messages, ensure_ascii=False).encode()) > MAX_PROMPT_BYTES
        ):
            raise VoiceError("voice_generation")
        model = FOREGROUND if foreground else EXPERT
        payload = dict(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            enable_thinking=purpose == "reasoning",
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
                stopped = billed = has_text = False
                lines = _lines(response)
                async for line in lines:
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        if not stopped or not has_text:
                            raise VoiceError("voice_incomplete")
                        if not billed:
                            usage.complete = False
                        # [DONE] ends SSE, not HTTP framing. Let httpcore see
                        # EndOfMessage before closing, or it discards the socket.
                        # A slow/malformed tail must not undo a terminal receipt.
                        try:
                            async with asyncio.timeout(0.05):
                                for _ in range(8):
                                    tail = await anext(lines, None)
                                    if tail is None or tail.strip():
                                        break
                        except (TimeoutError, httpx.HTTPError, VoiceError):
                            pass
                        return
                    event = json.loads(data)
                    if event.get("model") != model or "error" in event:
                        raise VoiceError("voice_model")
                    choices = event.get("choices")
                    truncated = (
                        isinstance(choices, list)
                        and len(choices) == 1
                        and choices[0].get("finish_reason") == "length"
                    )
                    if truncated:
                        usage.complete = False
                        if stopped or billed:
                            raise VoiceError("voice_incomplete")
                        if event.get("usage") is None:
                            event = await _truncated_receipt(lines, model)
                    if event.get("usage") is not None:
                        if billed:
                            raise VoiceError("voice_receipt")
                        billed = True
                        incoming = _count(event["usage"], "prompt_tokens", usage)
                        outgoing = _count(event["usage"], "completion_tokens", usage)
                        # A partial stream counter is observable but cannot settle
                        # the turn. Some providers attach usage to the stop delta.
                        inline_stop = (
                            isinstance(choices, list)
                            and len(choices) == 1
                            and choices[0].get("finish_reason") == "stop"
                        )
                        if not (inline_stop or (stopped and choices == [])):
                            usage.complete = False
                        if isinstance(event["usage"], dict) and "total_tokens" in event["usage"]:
                            if _count(event["usage"], "total_tokens", usage) != incoming + outgoing:
                                usage.complete = False
                        valid_counts = incoming > 0 and 1 <= outgoing <= max_tokens
                        if foreground:
                            usage.foreground_in += incoming
                            usage.foreground_out += outgoing
                            details = event["usage"].get("completion_tokens_details")
                            if isinstance(details, dict) and "reasoning_tokens" in details:
                                if _count(details, "reasoning_tokens", usage):
                                    raise VoiceError("voice_model")
                            if not valid_counts:
                                usage.complete = False
                        elif purpose != "classifier":
                            usage.expert_in += incoming
                            usage.expert_out += outgoing
                            details = event["usage"].get("completion_tokens_details")
                            if isinstance(details, dict) and "reasoning_tokens" in details:
                                n = details["reasoning_tokens"]
                                if type(n) is not int or not 0 <= n <= outgoing:
                                    raise VoiceError("voice_receipt")
                                usage.reasoning_tokens += n
                        else:
                            usage.classifier_in += incoming
                            usage.classifier_out += outgoing
                        if not foreground and not valid_counts:
                            usage.complete = False
                            raise VoiceError("voice_receipt")
                    if truncated:
                        raise VoiceError("voice_incomplete")
                    if not event.get("choices"):
                        continue
                    (choice,) = event["choices"]
                    if stopped or choice.get("finish_reason") not in (None, "stop"):
                        raise VoiceError("voice_incomplete")
                    stopped = choice.get("finish_reason") == "stop"
                    delta = choice["delta"]
                    if foreground and any(
                        delta.get(k) for k in ("reasoning_content", "tool_calls", "function_call")
                    ):
                        raise VoiceError("voice_content")
                    text = delta.get("content")
                    if text:
                        if not isinstance(text, str):
                            raise VoiceError("voice_content")
                        length += len(text)
                        if length > MAX_SPEECH_CHARS:
                            raise VoiceError("voice_text")
                        has_text = has_text or bool(text.strip())
                        yield text
                raise VoiceError("voice_incomplete")
            finally:
                await response.aclose()
