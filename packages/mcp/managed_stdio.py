"""Opt-in, one-session managed MCP services.

The administrator installs a native host at the fixed path below, protecting it
and its parent directories against writes by the worker and tenants. The host
selects its preinstalled service by initialize.clientInfo.name (agenthub/name)
and must return the exact registered name in serverInfo. No process inputs come
from the tenant. Service selection never changes the executable or command line.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

import anyio
from anyio.abc import ByteReceiveStream, ByteSendStream, ObjectReceiveStream, ObjectSendStream
from mcp import Client
from mcp.shared.message import SessionMessage
from mcp_types import (
    Implementation,
    JSONRPCNotification,
    ProgressNotificationParams,
    jsonrpc_message_adapter,
)
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from packages.mcp.models import McpAuthType
from packages.mcp.security import McpTargetError

if TYPE_CHECKING:
    from mcp.client._transport import TransportStreams

    from packages.mcp.client import McpConnectionTarget, _Observation

_HOST = Path(
    r"C:\Program Files\AgentHub\managed-mcp.exe"
    if os.name == "nt"
    else "/opt/agenthub/libexec/managed-mcp"
)
_NAME = r"[a-z][a-z0-9-]{0,62}"
_FORBIDDEN = "MCP_TARGET_FORBIDDEN"


class _Pin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    name: str = Field(pattern=f"^{_NAME}$")
    workspace_id: UUID
    connection_id: UUID
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


_PINS = TypeAdapter(Annotated[list[_Pin], Field(max_length=256)])


def managed_pin(
    endpoint: str, workspace_id: UUID | None, connection_id: UUID | None = None
) -> _Pin:
    """Creation reserves the administrator's UUID. Every open rechecks all pins."""
    if os.environ.get("AGENTHUB_MCP_MANAGED_STDIO_ENABLED") != "1" or not re.fullmatch(
        "stdio://" + _NAME, endpoint
    ):
        raise McpTargetError(_FORBIDDEN)
    try:
        pins = _PINS.validate_json(os.environ.get("AGENTHUB_MCP_MANAGED_STDIO_PINS", "[]"))
    except ValueError:
        raise McpTargetError(_FORBIDDEN) from None
    matching = [
        p for p in pins if p.workspace_id == workspace_id and endpoint == "stdio://" + p.name
    ]
    if len(matching) != 1 or len({p.connection_id for p in pins}) != len(pins):
        raise McpTargetError(_FORBIDDEN)
    pin = matching[0]
    if connection_id is not None and pin.connection_id != connection_id:
        raise McpTargetError(_FORBIDDEN)
    return pin


def _verify_host(pin: _Pin) -> None:
    try:
        if _HOST.resolve(strict=True) != _HOST or not _HOST.is_file():
            raise McpTargetError(_FORBIDDEN)
        with _HOST.open("rb") as host:
            magic = host.read(4)
            if not magic.startswith(b"MZ" if os.name == "nt" else b"\x7fELF"):
                raise McpTargetError(_FORBIDDEN)
            host.seek(0)
            if hashlib.file_digest(host, "sha256").hexdigest() != pin.sha256:
                raise McpTargetError(_FORBIDDEN)
    except (OSError, RuntimeError):
        raise McpTargetError(_FORBIDDEN) from None


class _Reader(ObjectReceiveStream[SessionMessage]):
    """Bound aggregate bytes (including notifications) before parsing any frame."""

    def __init__(self, pipe: ByteReceiveStream, observation: _Observation):
        self.pipe = pipe
        self.obs = observation
        self.buffer = bytearray()
        self.used = {False: 0, True: 0}
        # Dispatch evidence survives the reply. The tool wire budget ends at
        # its matching response: the SDK may then issue a fresh tools/list.
        self.pending_call: str | int | None = None

    async def receive(self) -> SessionMessage:
        while True:
            line = await self._frame()
            try:
                msg = jsonrpc_message_adapter.validate_json(line, by_name=False)
                if isinstance(msg, JSONRPCNotification):
                    # No server log messages or free text enter the SDK notification handlers.
                    if msg.method != "notifications/progress":
                        continue
                    progress = ProgressNotificationParams.model_validate(msg.params)
                    msg = msg.model_copy(
                        update={
                            "params": progress.model_dump(
                                by_alias=True,
                                include={"progress_token", "progress", "total"},
                                exclude_none=True,
                            )
                        }
                    )
                elif (
                    self.pending_call is not None
                    and not hasattr(msg, "method")
                    and msg.id == self.pending_call
                ):
                    self.pending_call = None
                return SessionMessage(msg)
            except ValueError:
                self.obs.blocked_code = "MCP_PROTOCOL_ERROR"
                raise anyio.EndOfStream from None

    async def _frame(self) -> bytearray:
        if not self.buffer:
            self.buffer.extend(await self.pipe.receive(16384))
        end = self.buffer.find(b"\n")
        while end < 0:
            self._check(len(self.buffer))
            chunk = await self.pipe.receive(16384)
            end = chunk.find(b"\n")
            if end >= 0:
                end += len(self.buffer)
            self.buffer.extend(chunk)
        self._check(end + 1)
        self.used[self.pending_call is not None] += end + 1
        line = self.buffer[:end]
        del self.buffer[: end + 1]
        return line

    def _check(self, size: int) -> None:
        call = self.pending_call is not None
        limit = self.obs.call_response_max_bytes if call else self.obs.response_max_bytes
        if limit is None or self.used[call] + size > limit:
            self.obs.blocked_code = (
                self.obs.call_response_limit_failure_code
                if call
                else self.obs.response_limit_failure_code
            )
            raise anyio.EndOfStream

    async def aclose(self) -> None:
        await self.pipe.aclose()


class _Writer(ObjectSendStream[SessionMessage]):
    def __init__(self, pipe: ByteSendStream, observation: _Observation, reader: _Reader):
        self.reader = reader
        self.pipe = pipe
        self.obs = observation
        self.lock = anyio.Lock()

    async def send(self, item: SessionMessage) -> None:
        async with self.lock:
            data = item.message.model_dump_json(by_alias=True, exclude_unset=True).encode() + b"\n"
            if len(data) > (self.obs.response_max_bytes or 0):
                self.obs.blocked_code = "MCP_PROTOCOL_ERROR"
                raise anyio.BrokenResourceError
            if getattr(item.message, "method", None) == "tools/call":
                if not self.obs.in_call_phase or self.obs.call_dispatched or self.obs.blocked_code:
                    raise anyio.BrokenResourceError
                await self.obs.authorize_call()
                self.reader.pending_call = item.message.id
            await self.pipe.send(data)

    async def aclose(self) -> None:
        await self.pipe.aclose()


async def _process_step[T](operation: Coroutine[Any, Any, T]) -> tuple[T, bool]:
    """Finish ownership transfer even if an asyncio caller cancels directly.

    AnyIO shielding alone only protects against cancellation through its scopes.
    Defer a direct Task.cancel until the caller has a process handle to reap.
    """
    cancelled = False
    with anyio.CancelScope(shield=True):
        task = asyncio.create_task(operation)
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result(), cancelled


@asynccontextmanager
async def _pipes(pin: _Pin, observation: _Observation) -> AsyncIterator[TransportStreams]:
    # Use only the SDK's platform process-group/job lifecycle. Its standard
    # stdio transport merges ambient environment and buffers unbounded lines.
    from mcp.client.stdio import _create_platform_compatible_process, _stop_server_process

    await anyio.to_thread.run_sync(_verify_host, pin, abandon_on_cancel=True)
    with open(os.devnull, "w") as sink:
        process, cancelled = await _process_step(
            _create_platform_compatible_process(
                command=str(_HOST),
                args=[],
                env={},
                errlog=sink,
                cwd=_HOST.parent,
            )
        )
        try:
            if cancelled:
                raise asyncio.CancelledError
            if process.stdin is None or process.stdout is None:
                raise McpTargetError(_FORBIDDEN)
            reader = _Reader(process.stdout, observation)
            yield reader, _Writer(process.stdin, observation, reader)
        finally:
            _, cancelled = await _process_step(_stop_server_process(process))
            if cancelled:
                raise asyncio.CancelledError


class ManagedSessions:
    """Drain one-shot processes when a production adapter retires."""

    def __init__(self) -> None:
        self._closed = False
        self._active = 0
        self._empty = asyncio.Event()
        self._empty.set()

    async def aclose(self) -> None:
        self._closed = True
        await self._empty.wait()

    @asynccontextmanager
    async def open(
        self,
        target: McpConnectionTarget,
        secret: str | None,
        observation: _Observation,
        timeout: float,
        version: str,
    ) -> AsyncIterator[Client]:
        if self._closed:
            raise McpTargetError(_FORBIDDEN)
        self._active += 1
        self._empty.clear()
        try:
            async with _managed_client(target, secret, observation, timeout, version) as client:
                yield client
        finally:
            self._active -= 1
            if not self._active:
                self._empty.set()


@asynccontextmanager
async def _managed_client(
    target: McpConnectionTarget,
    secret: str | None,
    observation: _Observation,
    timeout: float,
    version: str,
) -> AsyncIterator[Client]:
    if (
        not target.workspace_id
        or not target.connection_id
        or target.auth_type is not McpAuthType.NONE
        or target.auth_header is not None
        or secret is not None
        or observation.authorization
        or observation.context_headers
        or target.signed_context
        or observation.idempotency_key
    ):
        raise McpTargetError(_FORBIDDEN)
    pin = managed_pin(target.endpoint_url, target.workspace_id, target.connection_id)
    async with Client(
        _pipes(pin, observation),
        client_info=Implementation(name="agenthub/" + pin.name, version=version),
        mode="legacy",
        read_timeout_seconds=timeout,
        cache=None,
    ) as client:
        if client.server_info is None or client.server_info.name != pin.name:
            raise McpTargetError(_FORBIDDEN)
        yield client
