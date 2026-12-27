"""Incremental, bounded SSE decoding. Only wire events establish completion."""

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from typing import Any

import httpx

from packages.model_gateway import timing
from packages.model_gateway.adapters.common.codec import _complete_tool_call, _stream_events
from packages.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    has_visible_content,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential

from .response import bad_response, decode_object, is_refusal, parse_choice, text
from .usage import estimate_cost, normalize_usage

MAX_EVENT_BYTES = 256 * 1024
MAX_STREAM_BYTES = 16 * 1024 * 1024
_TAIL_READ_SECONDS = 0.05
_TAIL_TOTAL_SECONDS = 0.1
_TAIL_BYTES = 8192
_TAIL_BLOCKS = 8
_NEWLINE = re.compile(rb"[\r\n]")


def interrupted() -> ModelGatewayError:
    return ModelGatewayError(ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED)


async def _finish_done(response: httpx.Response, blocks: AsyncIterator[bytes]) -> None:
    # SSE completion can precede HTTP EndOfMessage even with Content-Length.
    # Advance the SAME iterator to EOF without interpreting any more SSE data.
    task = asyncio.current_task()
    cancellations = task.cancelling() if task is not None else 0
    deadline = asyncio.get_running_loop().time() + _TAIL_TOTAL_SECONDS
    try:
        # httpcore can await socket shutdown inside a cancelled read. Bound
        # that unwind separately, sharing its deadline with explicit close.
        async with asyncio.timeout_at(deadline), asyncio.timeout(_TAIL_READ_SECONDS):
            # Ready blocks may never yield to a timer.
            remaining = _TAIL_BYTES
            for _ in range(_TAIL_BLOCKS):
                block = await anext(blocks, None)
                if block is None:
                    break
                remaining -= len(block)
                if remaining <= 0:
                    break
    except Exception:
        # A failed keep-alive opportunity must never retry a completed generation.
        pass
    finally:
        # HTTPX closes at EOF. Otherwise discard the unfinished connection.
        with suppress(Exception):
            async with asyncio.timeout_at(deadline):
                await response.aclose()
    # A socket close error can replace CancelledError during unwinding. Our
    # timeout scopes have removed only their own cancellations at this point.
    if task is not None and task.cancelling() > cancellations:
        raise asyncio.CancelledError


async def _events(blocks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    # Split bytes only on SSE delimiters, never on Unicode separators inside JSON.
    # Count comments, unknown fields and line breaks against the wire budget too.
    total = event_size = 0
    line = bytearray()
    data = bytearray()
    after_cr = False
    first_line = True
    async for block in blocks:
        total += len(block)
        if total > MAX_STREAM_BYTES:
            raise bad_response()
        offset = 0
        for match in _NEWLINE.finditer(block):
            end = match.start()
            if after_cr and end == offset and block[end] == 10:
                after_cr = False
                offset += 1
                continue
            after_cr = block[end] == 13
            event_size += end - offset + 1
            if event_size > MAX_EVENT_BYTES:
                raise bad_response()
            line.extend(block[offset:end])
            offset = end + 1
            if first_line:
                line = line.removeprefix(b"\xef\xbb\xbf")
                first_line = False
            try:
                line.decode("utf-8")
            except UnicodeError:
                raise bad_response() from None
            if not line:
                if data:
                    yield bytes(data[:-1])
                    data.clear()
                event_size = 0
            elif line == b"data" or line.startswith(b"data:"):
                data.extend(line[5:].removeprefix(b" "))
                data.append(10)
            elif line.startswith(b"event:") and line[6:].decode("utf-8").strip().lower() == "error":
                raise bad_response()
            line.clear()
        if offset < len(block):
            after_cr = False
            event_size += len(block) - offset
            if event_size > MAX_EVENT_BYTES:
                raise bad_response()
            line.extend(block[offset:])
    if line or data:
        raise interrupted()


async def stream_response(
    response: httpx.Response, profile: ModelProfile, credential: ProviderCredential
) -> AsyncIterator[ModelStreamEvent]:
    content: list[str] = []
    tools: dict[int, dict[str, Any]] = {}
    reason = usage = response_id = None
    non_success = None
    final_usage = done = saw_choice = False
    refused = False
    content_marked = False
    blocks = response.aiter_bytes()
    async with aclosing(blocks), aclosing(_events(blocks)) as events:
        async for data in events:
            if data.strip(b" \t") == b"[DONE]":
                done = True
                await _finish_done(response, blocks)
                break
            raw = decode_object(data)
            response_id = response_id or text(raw.get("id"))
            raw_usage = raw.get("usage")
            if raw_usage is not None:
                usage = normalize_usage(raw_usage)
                final_usage = False
            if raw.get("choices") == [] or ("choices" not in raw and raw_usage is not None):
                if raw_usage is not None:
                    final_usage = usage is not None
                continue
            delta, finish = parse_choice(raw, stream=True)
            saw_choice = True
            # A later finish reason must not undo a refusal in an earlier chunk.
            refused = refused or is_refusal(delta, finish)
            if refused and (tools or delta.get("tool_calls")):
                raise bad_response()
            if any(value for key, value in delta.items() if key != "role"):
                if raw_usage is None:
                    # Both inline and trailer usage cover only output seen so far.
                    usage = None
                final_usage = False
                reason = None
            if finish:
                reason = finish
                if finish in {"content_filter", "refusal"} or (
                    finish == "length" and non_success is None
                ):
                    non_success = finish
            events_for_delta = _stream_events(raw, content_parts=content, tool_parts=tools)
            if delta.get("reasoning_content"):
                timing.mark("first_reasoning_ms")
            for event in events_for_delta:
                if (
                    not content_marked
                    and event.message_delta is not None
                    and has_visible_content(event.message_delta)
                ):
                    timing.mark("first_content_ms")
                    content_marked = True
                yield event
    # A consumer may stop on USAGE or COMPLETED. Always release before either.
    if not done:
        await response.aclose()
    if not saw_choice or not (done or reason or final_usage):
        raise interrupted()
    if reason == "tool_calls" and not tools:
        raise bad_response()
    calls = tuple(_complete_tool_call(tools[index]) for index in sorted(tools))
    result = ModelResponse(
        content="".join(content),
        provider=credential.provider,
        model=profile.model,
        tool_calls=calls,
        # A later stop cannot turn truncation or refusal into success. Keep
        # this separate from the EOF evidence check after a subsequent delta.
        finish_reason=non_success or reason,
        usage=usage,
        cost_estimate=estimate_cost(profile, credential, usage) if usage is not None else None,
        provider_response_id=response_id,
    )
    if usage is not None:
        yield ModelStreamEvent(event_type=ModelStreamEventType.USAGE, usage=usage)
    yield ModelStreamEvent(event_type=ModelStreamEventType.COMPLETED, response=result)
