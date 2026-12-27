"""The only place in AgentHub that speaks MCP.

Everything the MCP Python SDK exposes — the transport, the handshake, the
session, ``tools/list`` and its cursor — is confined to this module. Callers
receive normalized dataclasses and stable failure codes, so the service, the
API layer and the tests never import an SDK type and never have to reason
about protocol versions.

Three properties are enforced here rather than left to callers:

* the bearer token exists only for the duration of one outbound call, and
  appears in no long-lived object, log line or exception;
* every remote interaction is bounded in time, in tool count and in bytes;
* a remote failure is reported as a code from :data:`FAILURE_CODES`, never as
  an exception message, a URL, a response body or a remote stack trace.
"""

from __future__ import annotations

import hashlib
import inspect
import ipaddress
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from time import perf_counter
from typing import Any, Literal
from uuid import UUID

import anyio
import httpcore2
import httpx2
from jsonschema import Draft202012Validator, SchemaError
from jsonschema import ValidationError as JsonSchemaValidationError
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolRequest, CallToolRequestParams, CallToolResult, Implementation, Tool
from referencing import Registry
from referencing.exceptions import Unresolvable

from packages.core.config.settings import Settings
from packages.core.execution_context.dispatch import (
    DispatchFence,
    check_dispatch,
    current_dispatch_fence,
)
from packages.mcp.auth import ALLOWED_HEADERS, SignedContext, auth_header_name, valid_oauth_token
from packages.mcp.local_access import local_demo_headers
from packages.mcp.managed_stdio import ManagedSessions
from packages.mcp.models import McpAuthType
from packages.mcp.pool import McpSessionPool, SessionKey
from packages.mcp.responses import (
    ArtifactSink,
    ProgressCallback,
    ProgressRelay,
    decode_attachment,
)
from packages.mcp.security import (
    McpTargetError,
    Resolver,
    authorize_endpoint,
    authorize_peer_address,
    parse_endpoint_url,
)
from packages.observability.instrumentation import mcp_span

logger = logging.getLogger(__name__)

CLIENT_NAME = "agenthub"
CLIENT_VERSION = "0.1.0"

# Fixed allowance for JSON-RPC, content block wrappers and SSE framing.
# Never added to the normalized payload limit enforced by _decide.
_CALL_FRAMING_BYTES = 16 * 1024

MCP_DNS_FAILED = "MCP_DNS_FAILED"
MCP_TARGET_FORBIDDEN = "MCP_TARGET_FORBIDDEN"
MCP_CONNECT_FAILED = "MCP_CONNECT_FAILED"
MCP_CONNECT_TIMEOUT = "MCP_CONNECT_TIMEOUT"
MCP_AUTH_FAILED = "MCP_AUTH_FAILED"
MCP_PROTOCOL_ERROR = "MCP_PROTOCOL_ERROR"
MCP_SERVER_UNAVAILABLE = "MCP_SERVER_UNAVAILABLE"
MCP_DISCOVERY_LIMIT_EXCEEDED = "MCP_DISCOVERY_LIMIT_EXCEEDED"
MCP_DISCOVERY_PAYLOAD_TOO_LARGE = "MCP_DISCOVERY_PAYLOAD_TOO_LARGE"
MCP_TOOL_SCHEMA_TOO_LARGE = "MCP_TOOL_SCHEMA_TOO_LARGE"
MCP_DISCOVERY_INVALID = "MCP_DISCOVERY_INVALID"
MCP_TOOL_CALL_FAILED = "MCP_TOOL_CALL_FAILED"
MCP_TOOL_RESULT_TOO_LARGE = "MCP_TOOL_RESULT_TOO_LARGE"
MCP_TOOL_RESULT_UNSUPPORTED = "MCP_TOOL_RESULT_UNSUPPORTED"
MCP_TOOL_OUTPUT_INVALID = "MCP_TOOL_OUTPUT_INVALID"
# Our own side stopped waiting — a shutdown, a cancelled task — while a request
# was already with the server. Distinct from the server being unavailable,
# because nothing here says the server failed to act.
MCP_CALL_ABANDONED = "MCP_CALL_ABANDONED"

FAILURE_CODES = frozenset(
    {
        MCP_CALL_ABANDONED,
        MCP_DNS_FAILED,
        MCP_TARGET_FORBIDDEN,
        MCP_CONNECT_FAILED,
        MCP_CONNECT_TIMEOUT,
        MCP_AUTH_FAILED,
        MCP_PROTOCOL_ERROR,
        MCP_SERVER_UNAVAILABLE,
        MCP_DISCOVERY_LIMIT_EXCEEDED,
        MCP_DISCOVERY_PAYLOAD_TOO_LARGE,
        MCP_TOOL_SCHEMA_TOO_LARGE,
        MCP_DISCOVERY_INVALID,
        MCP_TOOL_CALL_FAILED,
        MCP_TOOL_RESULT_TOO_LARGE,
        MCP_TOOL_RESULT_UNSUPPORTED,
        MCP_TOOL_OUTPUT_INVALID,
    }
)

# Remote annotations are carried verbatim for a human to look at. They are
# hints from a server AgentHub does not control, so nothing downstream may turn
# them into an Effect, a risk level or an approval policy; that decision is
# governance's, made against the catalog, not against the server's own opinion
# of itself.
ANNOTATION_HINTS = ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint")


class McpRemoteError(Exception):
    """A remote interaction failed. Carries a stable code and nothing else."""

    def __init__(self, failure_code: str) -> None:
        super().__init__(failure_code)
        self.failure_code = failure_code


@dataclass(frozen=True)
class McpConnectionTarget:
    """The subset of a stored connection an outbound call needs."""

    connection_id: UUID
    endpoint_url: str
    auth_type: McpAuthType
    workspace_id: UUID | None = None
    auth_header: str | None = None
    signed_context: Mapping[str, str] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class NormalizedMcpServerInfo:
    protocol_version: str | None = None
    server_name: str | None = None
    server_version: str | None = None


@dataclass(frozen=True)
class NormalizedMcpTool:
    name: str
    title: str | None
    description: str | None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    remote_annotations: dict[str, bool] | None


@dataclass(frozen=True)
class NormalizedMcpFailure:
    failure_code: str


@dataclass(frozen=True)
class McpTestOutcome:
    status: Literal["healthy", "unavailable"]
    latency_ms: int
    server: NormalizedMcpServerInfo | None = None
    failure: NormalizedMcpFailure | None = None


@dataclass(frozen=True)
class McpDiscoveryOutcome:
    tools: tuple[NormalizedMcpTool, ...]
    server: NormalizedMcpServerInfo | None = None


class DispatchState(StrEnum):
    """How much is known about whether the remote was actually asked to act.

    This is the whole basis of the WRITE safety story. A request that provably
    never left this process can be failed outright, because nothing happened.
    Once the bytes have been handed to the transport, a silence afterwards is
    not evidence of anything: the server may well have done the work and lost
    the answer on the way back. That case is never reported as a failure.
    """

    NOT_DISPATCHED = "NOT_DISPATCHED"
    MAYBE_DISPATCHED = "MAYBE_DISPATCHED"
    DEFINITE_RESPONSE = "DEFINITE_RESPONSE"


class McpCallStatus(StrEnum):
    OK = "OK"
    TOOL_ERROR = "TOOL_ERROR"
    FAILED = "FAILED"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class McpCallOutcome:
    """The only shape a tool call leaves this module in.

    ``TOOL_ERROR`` and ``FAILED`` are both definite: the first is the server
    saying the tool failed, the second is AgentHub knowing the call never went
    out. ``INDETERMINATE`` is the honest answer to everything else.
    """

    status: McpCallStatus
    dispatch: DispatchState
    data: dict[str, Any] | None = None
    failure_code: str | None = None
    transient_http: bool = False


@dataclass
class _Observation:
    """What the transport saw, so the error mapper does not have to guess.

    The SDK turns a non-2xx response into a JSON-RPC error whose message no
    longer mentions the status, which is the right thing for the protocol but
    loses the one bit needed to tell "your token was rejected" from "the server
    is broken". The transport records that bit here; nothing else about the
    response is kept.
    """

    blocked_code: str | None = None
    last_http_status: int | None = None
    in_call_phase: bool = False
    dispatch_fence: DispatchFence | None = field(default=None, repr=False)
    call_dispatched: bool = False
    context_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    authorization: str | None = field(default=None, repr=False)
    credential_header: str = "Authorization"
    idempotency_key: str | None = field(default=None, repr=False)
    response_max_bytes: int | None = None
    call_response_max_bytes: int | None = None
    response_limit_failure_code: str = MCP_DISCOVERY_PAYLOAD_TOO_LARGE
    call_response_limit_failure_code: str = MCP_TOOL_RESULT_TOO_LARGE

    async def authorize_call(self) -> None:
        # The SDK may send from a pooled writer task after a wait. The borrower's
        # own context (including its Run owner) must authorize this physical call.
        fence = self.dispatch_fence
        if not self.in_call_phase or self.call_dispatched:
            raise McpRemoteError(MCP_CALL_ABANDONED)
        if fence is not None and fence.consume is not None:
            # Admission can predate a pool wait. Recheck the original borrower's
            # authority before spending its single durable write permission.
            if (
                not await fence.allowed()
                or not self.in_call_phase
                or fence is not self.dispatch_fence
                or self.call_dispatched
            ):
                raise McpRemoteError(MCP_CALL_ABANDONED)
        if fence is not None and not await fence.take():
            raise McpRemoteError(MCP_CALL_ABANDONED)
        if not self.in_call_phase or fence is not self.dispatch_fence:
            raise McpRemoteError(MCP_CALL_ABANDONED)
        self.mark_dispatched()

    def mark_dispatched(self) -> None:
        """Record that a request is about to be handed to the network.

        Called from the guard immediately before the inner transport takes the
        request, which is the last moment at which "nothing has happened yet"
        is still true. Only dispatches during the ``tools/call`` round count:
        the handshake's own requests say nothing about whether the tool ran.
        """

        if self.in_call_phase:
            # HTTP/stdio writers may run in a pooled owner task with an empty
            # context. Recheck the borrower's deadline after transport waits.
            if self.dispatch_fence is not None and not self.dispatch_fence.live():
                raise McpRemoteError(MCP_CALL_ABANDONED)
            self.call_dispatched = True


class _BoundedResponseStream(httpx2.AsyncByteStream):
    """Count response bytes before the MCP SDK can parse them."""

    def __init__(
        self,
        stream: httpx2.AsyncByteStream,
        *,
        max_bytes: int,
        failure_code: str,
        observation: _Observation,
    ) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._failure_code = failure_code
        self._observation = observation
        self._received = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            self._received += len(chunk)
            if self._received > self._max_bytes:
                # SSE handling can translate a stream exception into a generic RPC error.
                self._observation.blocked_code = self._failure_code
                try:
                    await self.aclose()
                finally:
                    raise McpRemoteError(self._failure_code)
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


ClientFactory = Callable[
    ["McpConnectionTarget", str | None, _Observation],
    AbstractAsyncContextManager[Client],
]


class GuardedAsyncTransport(httpx2.AsyncBaseTransport):
    """Re-applies the target policy to every request the SDK actually sends.

    The pre-flight check authorizes the configured endpoint. This guard covers
    what happens afterwards: any URL the transport derives from it must still
    be http/https, and the address the connection landed on must still be one
    AgentHub is allowed to reach. Production binds every request, including
    SDK redirects and session maintenance, to the configured endpoint URL.
    """

    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        *,
        allow_private_targets: bool,
        observation: _Observation,
        fixed_endpoint: httpx2.URL | None = None,
    ) -> None:
        self._inner = inner
        self._allow_private_targets = allow_private_targets
        self._observation = observation
        self._fixed_endpoint = fixed_endpoint

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        # The SDK can try to resume a broken SSE stream by event ID. A
        # policy violation is terminal for this session.
        if self._observation.blocked_code is not None:
            raise McpRemoteError(self._observation.blocked_code)
        if self._fixed_endpoint is not None and request.url != self._fixed_endpoint:
            self._observation.blocked_code = MCP_TARGET_FORBIDDEN
            raise McpRemoteError(MCP_TARGET_FORBIDDEN)
        peer_authorizer = getattr(self._inner, "authorize_request_peer", None)
        try:
            parse_endpoint_url(str(request.url))
        except McpTargetError:
            self._observation.blocked_code = MCP_TARGET_FORBIDDEN
            raise McpRemoteError(MCP_TARGET_FORBIDDEN) from None
        if not callable(peer_authorizer):
            # A response is too late: the inner transport has already written
            # the request and its credential. Only a transport that pins an
            # authorized address before returning its socket may sit behind
            # this guard.
            self._observation.blocked_code = MCP_TARGET_FORBIDDEN
            raise McpRemoteError(MCP_TARGET_FORBIDDEN)
        # The SDK posts buffered JSON. Its schema refresh and session traffic
        # can overlap call_tool, but only tools/call can execute the action.
        is_call = False
        if request.method == "POST":
            message = json.loads(request.content) if request.content else {}
            is_call = message.get("method") == "tools/call"
        # A pooled writer can outlive its borrower while checking the peer.
        # Never attach the next borrower's key or spend its write claim.
        borrower = self._observation.dispatch_fence
        if is_call and not self._observation.in_call_phase:
            raise McpRemoteError(MCP_CALL_ABANDONED)
        revalidate = getattr(self._inner, "revalidate", None)
        if callable(revalidate):
            await revalidate()
        if is_call and (
            not self._observation.in_call_phase or borrower is not self._observation.dispatch_fence
        ):
            raise McpRemoteError(MCP_CALL_ABANDONED)
        request.headers["Accept-Encoding"] = "identity"
        request.headers.pop("X-AgentHub-Idempotency-Key", None)
        credential_header = self._observation.credential_header
        if self._observation.authorization:
            request.headers[credential_header] = self._observation.authorization
        context_headers = self._observation.context_headers
        if isinstance(context_headers, SignedContext):
            context_headers = context_headers.fresh()
        for name, value in context_headers.items():
            if name.lower() in ALLOWED_HEADERS:
                request.headers[name] = value
        if is_call:
            if self._fixed_endpoint is not None and self._observation.call_dispatched:
                raise McpRemoteError(MCP_PROTOCOL_ERROR)
            if self._observation.idempotency_key is not None:
                request.headers["X-AgentHub-Idempotency-Key"] = self._observation.idempotency_key
        already_dispatched = self._observation.call_dispatched
        if is_call:
            await self._observation.authorize_call()
        try:
            response = await self._inner.handle_async_request(request)
        except McpRemoteError as exc:
            if is_call and exc.failure_code == MCP_TARGET_FORBIDDEN:
                # The pinned transport refused during connection setup before
                # handing any request bytes to the socket.
                self._observation.call_dispatched = already_dispatched
            raise
        finally:
            # An SSE response may retain its HTTP request across many leases.
            request.headers.pop("Authorization", None)
            request.headers.pop(credential_header, None)
            for name in ALLOWED_HEADERS:
                request.headers.pop(name, None)
            request.headers.pop("X-AgentHub-Idempotency-Key", None)
        if request.method == "POST":
            self._observation.last_http_status = response.status_code
        try:
            authorize_peer_address(
                peer_authorizer(), allow_private_targets=self._allow_private_targets
            )
        except McpTargetError as exc:
            self._observation.blocked_code = exc.failure_code
            await response.aclose()
            raise McpRemoteError(exc.failure_code) from None
        if not 200 <= response.status_code < 300:
            # SDK error parsing and redirect draining both read bodies. Keep
            # status and redirect metadata only, even for compressed errors.
            await response.aclose()
            headers = httpx2.Headers(response.headers)
            for name in ("content-type", "content-encoding", "content-length", "transfer-encoding"):
                headers.pop(name, None)
            return httpx2.Response(
                response.status_code, headers=headers, content=b"", request=request
            )

        response_limit = self._response_limit(is_call)
        if response_limit is not None:
            max_bytes, failure_code = response_limit
            # httpx2 decodes after transport iteration. Reject encodings here
            # so a small compressed chunk cannot expand beyond the budget.
            if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                self._observation.blocked_code = MCP_PROTOCOL_ERROR
                await response.aclose()
                raise McpRemoteError(MCP_PROTOCOL_ERROR)
            declared_length = response.headers.get("content-length")
            try:
                declared_length_value = (
                    int(declared_length) if declared_length is not None else None
                )
            except ValueError:
                declared_length_value = None
            if declared_length_value is not None and declared_length_value > max_bytes:
                self._observation.blocked_code = failure_code
                await response.aclose()
                raise McpRemoteError(failure_code)
            return httpx2.Response(
                status_code=response.status_code,
                headers=response.headers,
                stream=_BoundedResponseStream(
                    response.stream,
                    max_bytes=max_bytes,
                    failure_code=failure_code,
                    observation=self._observation,
                ),
                extensions=response.extensions,
                request=request,
            )
        return response

    def _response_limit(self, is_call: bool) -> tuple[int, str] | None:
        if is_call and self._observation.call_response_max_bytes is not None:
            return (
                self._observation.call_response_max_bytes,
                self._observation.call_response_limit_failure_code,
            )
        if self._observation.response_max_bytes is None:
            return None
        return (
            self._observation.response_max_bytes,
            self._observation.response_limit_failure_code,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


class _PinnedNetworkBackend(httpcore2.AsyncNetworkBackend):
    """Resolve, authorize and pin the socket address for every connection.

    ``httpcore2`` keeps the origin hostname as the TLS server name while this
    backend chooses the TCP peer. That separation is what lets AgentHub pin a
    numeric address without weakening hostname verification or SNI.
    """

    def __init__(
        self,
        endpoint: Any,
        *,
        observation: _Observation,
        allow_private_targets: bool,
        resolver: Resolver | None = None,
        delegate: httpcore2.AsyncNetworkBackend | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._allow_private_targets = allow_private_targets
        self._resolver = resolver
        self._delegate = delegate or httpcore2.AnyIOBackend()
        self._observation = observation
        self.last_peer: str | None = None
        self.pinned_address: str | None = None

    async def revalidate(self) -> None:
        """An existing keepalive socket bypasses connect_tcp on its next request."""
        if self.pinned_address is None:
            return
        try:
            addresses = await authorize_endpoint(
                self._endpoint,
                allow_private_targets=self._allow_private_targets,
                resolver=self._resolver,
            )
            if not any(_same_address(self.pinned_address, address) for address in addresses):
                raise McpTargetError(MCP_TARGET_FORBIDDEN)
        except McpTargetError:
            self._observation.blocked_code = MCP_TARGET_FORBIDDEN
            raise McpRemoteError(MCP_TARGET_FORBIDDEN) from None

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore2.AsyncNetworkStream:
        self.last_peer = None
        try:
            if host != self._endpoint.host or port != self._endpoint.port:
                raise McpTargetError(MCP_TARGET_FORBIDDEN)
            addresses = await authorize_endpoint(
                self._endpoint,
                allow_private_targets=self._allow_private_targets,
                resolver=self._resolver,
            )
            # The authorized DNS answer is frozen for this connection. No
            # second name lookup occurs between this decision and connect_tcp.
            pinned_address = self.pinned_address or addresses[0]
            if not any(_same_address(pinned_address, address) for address in addresses):
                raise McpTargetError(MCP_TARGET_FORBIDDEN)
            self.pinned_address = pinned_address
            stream = await self._delegate.connect_tcp(
                pinned_address,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
            peer_address = _stream_peer_address(stream)
            authorize_peer_address(
                peer_address,
                allow_private_targets=self._allow_private_targets,
            )
            if not _same_address(peer_address, pinned_address):
                raise McpRemoteError(MCP_TARGET_FORBIDDEN)
        except (McpTargetError, McpRemoteError) as exc:
            self._observation.blocked_code = (
                exc.failure_code if isinstance(exc, McpRemoteError) else MCP_TARGET_FORBIDDEN
            )
            if "stream" in locals():
                await stream.aclose()
            if isinstance(exc, McpTargetError):
                raise McpRemoteError(MCP_TARGET_FORBIDDEN) from None
            raise
        self.last_peer = pinned_address
        return stream

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore2.AsyncNetworkStream:
        del path, timeout, socket_options
        self._observation.blocked_code = MCP_TARGET_FORBIDDEN
        raise McpRemoteError(MCP_TARGET_FORBIDDEN)

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


def _stream_peer_address(stream: Any) -> str | None:
    try:
        info = stream.get_extra_info("server_addr")
    except Exception:  # pragma: no cover - backend-specific failure is untrusted
        return None
    if isinstance(info, tuple | list) and info:
        return str(info[0])
    if isinstance(info, str):
        return info
    return None


def _same_address(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return False
    try:
        return ipaddress.ip_address(left.split("%", 1)[0]) == ipaddress.ip_address(
            right.split("%", 1)[0]
        )
    except ValueError:
        return False


class _PinnedAsyncHTTPTransport(httpx2.AsyncBaseTransport):
    """httpx transport whose TCP peer is authorized before any bytes are sent."""

    def __init__(
        self,
        endpoint: Any,
        *,
        observation: _Observation,
        allow_private_targets: bool,
        resolver: Resolver | None = None,
        network_backend: httpcore2.AsyncNetworkBackend | None = None,
    ) -> None:
        self._credential_header = observation.credential_header.lower().encode("ascii")
        ssl_context = httpx2.create_ssl_context(verify=True, trust_env=False)
        self._network_backend = _PinnedNetworkBackend(
            endpoint,
            allow_private_targets=allow_private_targets,
            resolver=resolver,
            delegate=network_backend,
            observation=observation,
        )
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=ssl_context,
            # The server's GET event stream may coexist with an RPC POST.
            max_connections=2,
            max_keepalive_connections=2,
            keepalive_expiry=30,
            network_backend=self._network_backend,
        )
        self._last_peer: str | None = None

    def authorize_request_peer(self) -> str | None:
        """Expose the peer selected before this transport sent the last request."""

        return self._last_peer

    async def revalidate(self) -> None:
        await self._network_backend.revalidate()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        assert isinstance(request.stream, httpx2.AsyncByteStream)
        core_request = httpcore2.Request(
            method=request.method,
            url=httpcore2.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        self._last_peer = None
        try:
            response = await self._pool.handle_async_request(core_request)
        finally:
            # httpcore keeps the request with a live SSE stream until it closes.
            core_request.headers = [
                (name, value)
                for name, value in core_request.headers
                if name.lower() not in (b"authorization", b"x-agenthub-idempotency-key")
                and name.lower() != self._credential_header
                and not name.lower().startswith(b"x-agenthub-")
            ]
        # The parallel SSE connection may still be opening. Each successfully
        # connected stream has independently matched this session's single pin.
        self._last_peer = self._network_backend.pinned_address
        response_stream = response.stream
        return httpx2.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_HTTPXAsyncResponseStream(response_stream),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


class _HTTPXAsyncResponseStream(httpx2.AsyncByteStream):
    def __init__(self, stream: httpcore2.AsyncNetworkStream | Any) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


def _peer_address(response: httpx2.Response) -> str | None:
    stream = response.extensions.get("network_stream")
    if stream is None:
        return None
    return _stream_peer_address(stream)


@dataclass(frozen=True)
class McpClientAdapter:
    """Speaks MCP on behalf of a workspace connection.

    Reuse this adapter within one event loop and await aclose at shutdown.
    Only workspace-bound calls lease sessions. ``client_factory`` exists
    so tests can drive a real SDK session against an in-process server without
    a socket. Managed stdio uses an isolated one-shot session.
    """

    settings: Settings
    client_factory: ClientFactory | None = field(default=None)

    pool: McpSessionPool[Client, _Observation] = field(
        default_factory=McpSessionPool, compare=False, repr=False
    )
    managed: ManagedSessions = field(default_factory=ManagedSessions, compare=False, repr=False)

    async def aclose(self) -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(self.pool.aclose)
            await self.managed.aclose()

    async def test_connection(
        self, target: McpConnectionTarget, secret: str | None
    ) -> McpTestOutcome:
        """Connect, handshake, read the server's own description, disconnect.

        No tool is listed and none is executed. A remote that is unreachable or
        unhappy is a normal outcome of this call, not an error: it comes back
        as ``unavailable`` with a code.
        """

        started = perf_counter()
        observation = _Observation(response_max_bytes=self.settings.mcp_discovery_max_payload_bytes)
        try:
            with anyio.fail_after(self.settings.mcp_request_timeout_seconds):
                async with self._open(target, secret, observation) as client:
                    server = _server_info(client)
        except Exception as exc:  # noqa: BLE001 - every failure becomes a code
            failure = _failure_code(exc, observation)
            latency_ms = _elapsed_ms(started)
            logger.info(
                "mcp.test connection_id=%s status=unavailable failure_code=%s duration_ms=%s",
                target.connection_id,
                failure,
                latency_ms,
            )
            return McpTestOutcome(
                status="unavailable",
                latency_ms=latency_ms,
                failure=NormalizedMcpFailure(failure_code=failure),
            )
        latency_ms = _elapsed_ms(started)
        logger.info(
            "mcp.test connection_id=%s status=healthy duration_ms=%s",
            target.connection_id,
            latency_ms,
        )
        return McpTestOutcome(status="healthy", latency_ms=latency_ms, server=server)

    async def discover_tools(
        self, target: McpConnectionTarget, secret: str | None
    ) -> McpDiscoveryOutcome:
        """Connect, handshake, page through ``tools/list``, normalize, disconnect.

        Nothing is called and nothing is written. Unlike :meth:`test_connection`,
        a failure here raises: an empty tool list is a meaningful answer from a
        healthy server, so it must not be how a broken one looks.
        """

        started = perf_counter()
        observation = _Observation(response_max_bytes=self.settings.mcp_discovery_max_payload_bytes)
        try:
            with anyio.fail_after(self.settings.mcp_request_timeout_seconds):
                async with self._open(target, secret, observation) as client:
                    server = _server_info(client)
                    tools = await self._collect_tools(client)
        except McpRemoteError as exc:
            _log_discovery_failure(target, exc.failure_code, started)
            raise
        except Exception as exc:  # noqa: BLE001 - every failure becomes a code
            failure = _failure_code(exc, observation)
            _log_discovery_failure(target, failure, started)
            raise McpRemoteError(failure) from None
        logger.info(
            "mcp.discover connection_id=%s status=ok tool_count=%s duration_ms=%s",
            target.connection_id,
            len(tools),
            _elapsed_ms(started),
        )
        return McpDiscoveryOutcome(tools=tools, server=server)

    async def call_tool(
        self,
        target: McpConnectionTarget,
        secret: str | None,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        timeout_seconds: float,
        max_result_bytes: int,
        output_schema: Mapping[str, Any] | None = None,
        context_headers: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        progress_callback: ProgressCallback | None = None,
        artifact_sink: ArtifactSink | None = None,
    ) -> McpCallOutcome:
        """Dispatch one remote tool call once and normalize whatever comes back.

        The call is issued a single time. Nothing here retries — not on a
        timeout, not on a reset, not on a protocol error — because a retry of a
        request that may already have been carried out is how one approval
        becomes two side effects. AgentHub does not explicitly rediscover the
        remote catalog: the tool name and schemas were frozen at publish and are
        used as frozen. The MCP SDK may still issue a `tools/list` of its own to
        validate the result it received; that is the SDK's business and happens
        after the call, so it changes nothing about whether we dispatched.
        """

        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key)
        ):
            return McpCallOutcome(
                McpCallStatus.FAILED, DispatchState.NOT_DISPATCHED, failure_code=MCP_PROTOCOL_ERROR
            )
        headers = target.signed_context if target.signed_context is not None else context_headers
        observation = _Observation(
            idempotency_key=idempotency_key,
            context_headers=headers or self._demo_context(target),
            response_max_bytes=self.settings.mcp_discovery_max_payload_bytes,
            call_response_max_bytes=max_result_bytes + _CALL_FRAMING_BYTES,
        )
        try:
            with anyio.fail_after(timeout_seconds):
                async with self._call_session(target, secret, observation) as (client, observation):
                    call_tool = client.call_tool
                    args = dict(arguments)
                    options: dict[str, Any] = {}
                    relay = None
                    if progress_callback is not None:
                        # Probe only the signature. A TypeError from the call itself
                        # may follow a committed write and must never trigger a retry.
                        try:
                            inspect.signature(call_tool).bind(
                                tool_name, args, progress_callback=None
                            )
                        except (TypeError, ValueError):
                            pass  # Legacy or opaque callable: omit optional progress.
                        else:
                            relay = ProgressRelay(progress_callback)
                            options["progress_callback"] = relay
                    await check_dispatch()
                    observation.dispatch_fence = current_dispatch_fence()
                    observation.in_call_phase = True
                    try:
                        with mcp_span():
                            if isinstance(client, Client):
                                # Client.call_tool refreshes tools/list after dispatch
                                # and may replay InputRequired rounds. Send one typed
                                # RPC and validate only against the published schema.
                                result = await client.session.send_request(
                                    CallToolRequest(
                                        params=CallToolRequestParams(name=tool_name, arguments=args)
                                    ),
                                    CallToolResult,
                                    **options,
                                )
                                if relay is not None:
                                    # The dispatcher spawns progress callbacks independently.
                                    await anyio.lowlevel.checkpoint()
                            else:
                                result = await call_tool(tool_name, args, **options)
                    finally:
                        if relay is not None:
                            relay.remaining = 0
                        observation.in_call_phase = False
                        observation.dispatch_fence = None
                        observation.idempotency_key = None
                    return await self._decide(
                        result,
                        max_result_bytes=max_result_bytes,
                        output_schema=output_schema,
                        artifact_sink=artifact_sink,
                    )
        except Exception as exc:  # noqa: BLE001 - every failure becomes a code
            failure = _failure_code(exc, observation)
            dispatch = (
                DispatchState.MAYBE_DISPATCHED
                if observation.call_dispatched
                else DispatchState.NOT_DISPATCHED
            )
            logger.info(
                "mcp.call connection_id=%s status=failed failure_code=%s dispatch=%s",
                target.connection_id,
                failure,
                dispatch.value,
            )
            # Preserve the SDK-facing failure code. Only transport evidence
            # can distinguish an upstream outage from a malformed response.
            return McpCallOutcome(
                McpCallStatus.INDETERMINATE
                if observation.call_dispatched
                else McpCallStatus.FAILED,
                dispatch,
                failure_code=failure,
                transient_http=(
                    observation.blocked_code is None
                    and failure in (MCP_PROTOCOL_ERROR, MCP_SERVER_UNAVAILABLE)
                    and observation.last_http_status in (500, 502, 503, 504)
                ),
            )
        except BaseException as exc:
            # Reaching here means the failure was not an Exception at all, so
            # the clause above never saw it. Cancellation arrives this way, and
            # it would otherwise leave this method with no verdict — the caller
            # would be told nothing about a request that may already be running
            # on the far side. Only cancellation is answered here; a process
            # interrupt is re-raised exactly as it came.
            if not isinstance(exc, anyio.get_cancelled_exc_class()):
                raise
            if not observation.call_dispatched:
                # Nothing was handed over, so a cancellation is just a
                # cancellation and belongs to whoever asked for it.
                raise
            logger.info(
                "mcp.call connection_id=%s status=indeterminate failure_code=%s dispatch=%s",
                target.connection_id,
                MCP_CALL_ABANDONED,
                DispatchState.MAYBE_DISPATCHED.value,
            )
            return McpCallOutcome(
                McpCallStatus.INDETERMINATE,
                DispatchState.MAYBE_DISPATCHED,
                failure_code=MCP_CALL_ABANDONED,
            )

    async def _decide(
        self,
        result: Any,
        *,
        max_result_bytes: int,
        output_schema: Mapping[str, Any] | None,
        artifact_sink: ArtifactSink | None = None,
    ) -> McpCallOutcome:
        """Turn a definite server response into an outcome.

        A response that arrived but cannot be handed on — too large, a payload
        shape this version does not carry, or structured output that breaks the
        contract frozen at import — is deliberately not reported as a failure.
        The server answered, which means it may well have acted, and saying
        "failed" about work that was done is the one lie this layer must not
        tell. It is indeterminate instead, and a human is asked.
        """

        try:
            data = await _normalize_call_result(
                result,
                max_result_bytes=max_result_bytes,
                output_schema=output_schema,
                artifact_sink=artifact_sink,
            )
        except McpRemoteError as exc:
            return McpCallOutcome(
                McpCallStatus.INDETERMINATE,
                DispatchState.DEFINITE_RESPONSE,
                failure_code=exc.failure_code,
            )
        structured = data["structured_content"]
        is_error = getattr(result, "is_error", False)
        # Explicit uncertainty takes precedence over a missing error flag.
        # Older literature servers also used this catch-all after commit.
        if (
            isinstance(structured, Mapping)
            and structured.get("dispatch_state") == "UNKNOWN_OUTCOME"
        ) or (
            is_error and "The literature server failed to complete this call." in data["content"]
        ):
            return McpCallOutcome(
                McpCallStatus.INDETERMINATE,
                DispatchState.DEFINITE_RESPONSE,
                failure_code=MCP_TOOL_CALL_FAILED,
            )
        if is_error:
            return McpCallOutcome(
                McpCallStatus.TOOL_ERROR,
                DispatchState.DEFINITE_RESPONSE,
                data=data,
                failure_code=MCP_TOOL_CALL_FAILED,
            )
        return McpCallOutcome(McpCallStatus.OK, DispatchState.DEFINITE_RESPONSE, data=data)

    async def _collect_tools(self, client: Client) -> tuple[NormalizedMcpTool, ...]:
        max_tools = self.settings.mcp_discovery_max_tools
        max_payload = self.settings.mcp_discovery_max_payload_bytes
        max_schema = self.settings.mcp_discovery_max_schema_bytes

        normalized: list[NormalizedMcpTool] = []
        seen: set[str] = set()
        payload_bytes = 0
        cursor: str | None = None
        # Empty pages consume no tool budget. Bound cursor churn independently.
        cursors: set[bytes] = set()
        while True:
            result = await client.list_tools(cursor=cursor)
            for tool in result.tools:
                if len(normalized) >= max_tools:
                    raise McpRemoteError(MCP_DISCOVERY_LIMIT_EXCEEDED)
                entry, size = _normalize_tool(tool, max_schema_bytes=max_schema)
                if entry.name in seen:
                    # Two tools under one name cannot both be addressed later.
                    # Refusing the whole listing is the only answer that does
                    # not silently pick a winner on the operator's behalf.
                    raise McpRemoteError(MCP_DISCOVERY_INVALID)
                payload_bytes += size
                if payload_bytes > max_payload:
                    raise McpRemoteError(MCP_DISCOVERY_PAYLOAD_TOO_LARGE)
                seen.add(entry.name)
                normalized.append(entry)
            cursor = result.next_cursor
            if cursor is None:
                break
            digest = hashlib.sha256(cursor.encode()).digest()
            if digest in cursors:
                raise McpRemoteError(MCP_DISCOVERY_INVALID)
            if len(cursors) >= max_tools:
                raise McpRemoteError(MCP_DISCOVERY_LIMIT_EXCEEDED)
            cursors.add(digest)
        # Server order is preserved across pages. Discovery is a view of what
        # the server declared, in the order it declared it.
        return tuple(normalized)

    @asynccontextmanager
    async def _call_session(
        self, target: McpConnectionTarget, secret: str | None, observation: _Observation
    ) -> AsyncIterator[tuple[Client, _Observation]]:
        if target.workspace_id is None or target.endpoint_url.startswith("stdio:"):
            async with self._open(target, secret, observation) as client:
                yield client, observation
            return

        # Changing any security boundary retires the previous session, including
        # an A -> B -> A rotation. Never keep the token in HTTP client defaults.
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    target.endpoint_url,
                    target.auth_type.value,
                    target.auth_header,
                    secret,
                    self.settings.mcp_allow_private_targets,
                    observation.context_headers.pool_identity()
                    if isinstance(observation.context_headers, SignedContext)
                    else observation.context_headers,
                ],
                sort_keys=True,
            ).encode()
        ).digest()
        key = SessionKey(target.workspace_id, target.connection_id, fingerprint)
        self._set_auth(target, secret, observation)
        # Production obtains credentials from the active observation only.
        if target.signed_context is not None:
            target = replace(target, signed_context=None)
        manager_secret = secret if self.client_factory else None
        async with self.pool.lease(
            key, observation, lambda: self._open(target, manager_secret, observation)
        ) as (client, active):
            if active.blocked_code:
                raise McpRemoteError(active.blocked_code)
            active.last_http_status = None
            active.call_dispatched = False
            active.authorization = observation.authorization
            active.context_headers = observation.context_headers
            active.idempotency_key = observation.idempotency_key
            active.call_response_max_bytes = observation.call_response_max_bytes
            active.response_max_bytes = observation.response_max_bytes
            try:
                yield client, active
            finally:
                active.authorization = None
                active.context_headers = {}
                active.idempotency_key = None

    @staticmethod
    def _set_auth(
        target: McpConnectionTarget, secret: str | None, observation: _Observation
    ) -> None:
        try:
            observation.credential_header = auth_header_name(target.auth_type, target.auth_header)
        except ValueError:
            raise McpRemoteError(MCP_AUTH_FAILED) from None
        if target.auth_type is McpAuthType.NONE:
            return
        if not secret or not secret.isascii() or not secret.isprintable() or not secret.strip():
            raise McpRemoteError(MCP_AUTH_FAILED)
        if target.auth_type is McpAuthType.OAUTH2 and (
            not target.endpoint_url.lower().startswith("https://") or not valid_oauth_token(secret)
        ):
            raise McpRemoteError(MCP_AUTH_FAILED)
        # OAuth2 access tokens are provisioned and rotated by the operator.
        observation.authorization = (
            secret if target.auth_type is McpAuthType.CUSTOM_HEADER else f"Bearer {secret}"
        )

    def _demo_context(self, target: McpConnectionTarget) -> Mapping[str, str]:
        if (
            getattr(self.settings, "environment", None) in ("local", "test")
            and self.settings.mcp_allow_private_targets
            and target.auth_type is McpAuthType.NONE
        ):
            return local_demo_headers(
                target.endpoint_url, target.workspace_id or target.connection_id
            )
        return {}

    def _open(
        self, target: McpConnectionTarget, secret: str | None, observation: _Observation
    ) -> AbstractAsyncContextManager[Client]:
        if target.signed_context:
            observation.context_headers = target.signed_context
        elif not observation.context_headers:
            observation.context_headers = self._demo_context(target)
        if target.endpoint_url.startswith("stdio:"):
            return self.managed.open(
                target,
                secret,
                observation,
                self.settings.mcp_request_timeout_seconds,
                CLIENT_VERSION,
            )
        if observation.authorization is None:
            self._set_auth(target, secret, observation)
        factory = self.client_factory or self._default_client
        return factory(target, secret, observation)

    @asynccontextmanager
    async def _default_client(
        self, target: McpConnectionTarget, secret: str | None, observation: _Observation
    ) -> AsyncIterator[Client]:
        allow_private = self.settings.mcp_allow_private_targets
        endpoint = parse_endpoint_url(target.endpoint_url)
        try:
            await authorize_endpoint(endpoint, allow_private_targets=allow_private)
        except McpTargetError as exc:
            raise McpRemoteError(exc.failure_code) from None

        timeout = httpx2.Timeout(
            connect=self.settings.mcp_connect_timeout_seconds,
            read=self.settings.mcp_request_timeout_seconds,
            write=self.settings.mcp_request_timeout_seconds,
            pool=self.settings.mcp_connect_timeout_seconds,
        )
        safe_transport = _PinnedAsyncHTTPTransport(
            endpoint,
            observation=observation,
            allow_private_targets=allow_private,
        )
        transport = GuardedAsyncTransport(
            safe_transport,
            allow_private_targets=allow_private,
            observation=observation,
            fixed_endpoint=httpx2.URL(endpoint.url),
        )
        async with httpx2.AsyncClient(
            timeout=timeout,
            transport=transport,
            # The SDK follows a redirect only within the endpoint's origin and
            # does not consult this flag; it is set anyway so that anything
            # else reaching for this client inherits the same answer.
            follow_redirects=False,
        ) as http_client:
            async with Client(
                streamable_http_client(endpoint.url, http_client=http_client),
                read_timeout_seconds=self.settings.mcp_request_timeout_seconds,
                client_info=Implementation(name=CLIENT_NAME, version=CLIENT_VERSION),
                # Discovery must reflect the server as it is now, and a cache
                # keyed by endpoint would outlive the credential that read it.
                cache=None,
            ) as client:
                yield client


async def _normalize_call_result(
    result: Any,
    *,
    max_result_bytes: int,
    output_schema: Mapping[str, Any] | None,
    artifact_sink: ArtifactSink | None = None,
) -> dict[str, Any]:
    """Validate the entire response before handing any content to run storage."""

    texts: list[str] = []
    attachments = []
    descriptors = []
    remaining = max_result_bytes
    for index, block in enumerate(getattr(result, "content", None) or ()):
        if getattr(block, "type", None) == "text" and isinstance(getattr(block, "text", None), str):
            texts.append(block.text)
            continue
        if artifact_sink is None:
            raise McpRemoteError(MCP_TOOL_RESULT_UNSUPPORTED)
        try:
            if len(attachments) >= 16:
                raise OverflowError
            item = decode_attachment(block, remaining)
        except OverflowError:
            raise McpRemoteError(MCP_TOOL_RESULT_TOO_LARGE) from None
        except (TypeError, ValueError):
            raise McpRemoteError(MCP_TOOL_RESULT_UNSUPPORTED) from None
        remaining -= item.size
        attachments.append(item)
        descriptors.append(
            {
                "index": index,
                "type": item.kind,
                "mime_type": item.mime,
                "encoding": item.encoding,
                "size_bytes": item.size,
                "artifact_ref": "art-" + "0" * 32,
            }
        )
    structured = getattr(result, "structured_content", None)
    if structured is None and output_schema is not None and not getattr(result, "is_error", False):
        raise McpRemoteError(MCP_TOOL_OUTPUT_INVALID)
    if structured is not None:
        structured = _plain_json(structured)
        if output_schema is not None:
            # The schema frozen at import is the contract. A server that has
            # since changed its mind does not get to redefine it mid-run.
            try:
                Draft202012Validator(dict(output_schema), registry=Registry()).validate(structured)
            except (JsonSchemaValidationError, SchemaError, Unresolvable, RecursionError):
                raise McpRemoteError(MCP_TOOL_OUTPUT_INVALID) from None
    payload = {"content": texts, "structured_content": structured}
    if descriptors:
        payload["artifacts"] = descriptors
    if _json_size(payload) > remaining:
        # Not truncated: half a result presented as a whole one is worse than
        # no result, because nothing downstream can tell the difference.
        raise McpRemoteError(MCP_TOOL_RESULT_TOO_LARGE)
    if artifact_sink is not None:
        for descriptor, item in zip(descriptors, attachments, strict=True):
            try:
                ref = await artifact_sink(item.body)
                if not re.fullmatch(r"art-[0-9a-f]{32}", ref):
                    raise ValueError
            except Exception:  # noqa: BLE001 - never expose storage details or retry a write
                raise McpRemoteError(MCP_TOOL_RESULT_UNSUPPORTED) from None
            descriptor["artifact_ref"] = ref
    return payload


def _plain_json(value: Any) -> Any:
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, Mapping):
        return {str(key): _plain_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain_json(item) for item in value]
    raise McpRemoteError(MCP_TOOL_RESULT_UNSUPPORTED)


def _normalize_tool(tool: Tool, *, max_schema_bytes: int) -> tuple[NormalizedMcpTool, int]:
    schema = tool.input_schema
    if not isinstance(schema, dict):
        raise McpRemoteError(MCP_DISCOVERY_INVALID)
    if _json_size(schema) > max_schema_bytes:
        raise McpRemoteError(MCP_TOOL_SCHEMA_TOO_LARGE)
    output_schema = tool.output_schema if isinstance(tool.output_schema, dict) else None
    if output_schema is not None and _json_size(output_schema) > max_schema_bytes:
        raise McpRemoteError(MCP_TOOL_SCHEMA_TOO_LARGE)
    entry = NormalizedMcpTool(
        name=tool.name,
        title=tool.title,
        description=tool.description,
        input_schema=schema,
        output_schema=output_schema,
        remote_annotations=_remote_annotations(tool),
    )
    return entry, _payload_size(entry)


def _payload_size(entry: NormalizedMcpTool) -> int:
    """Measure everything discovery would hand back for one tool.

    The per-schema bound is deliberately not what limits the listing: a server
    can stay under it on every schema and still answer with megabytes of
    descriptions or titles. What is counted here is the whole normalized
    entry — name, title, description, both schemas and the remote annotations —
    serialized exactly once, compactly and with sorted keys, so the number is
    the same for the same tool on every run.
    """

    return _json_size(
        {
            "name": entry.name,
            "title": entry.title,
            "description": entry.description,
            "input_schema": entry.input_schema,
            "output_schema": entry.output_schema,
            "remote_annotations": entry.remote_annotations,
        }
    )


def _remote_annotations(tool: Tool) -> dict[str, bool] | None:
    annotations = tool.annotations
    if annotations is None:
        return None
    hints = {
        name: value
        for name in ANNOTATION_HINTS
        if isinstance(value := getattr(annotations, name, None), bool)
    }
    return hints or None


def _json_size(value: Any) -> int:
    try:
        serialized = json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        raise McpRemoteError(MCP_DISCOVERY_INVALID) from None
    return len(serialized.encode("utf-8"))


def _server_info(client: Client) -> NormalizedMcpServerInfo:
    try:
        protocol_version = client.protocol_version
    except Exception:  # noqa: BLE001 - metadata is best effort, never fatal
        protocol_version = None
    info = client.server_info
    return NormalizedMcpServerInfo(
        protocol_version=protocol_version,
        server_name=info.name if info is not None else None,
        server_version=info.version if info is not None else None,
    )


def _elapsed_ms(started: float) -> int:
    return int((perf_counter() - started) * 1000)


def _log_discovery_failure(target: McpConnectionTarget, failure_code: str, started: float) -> None:
    logger.info(
        "mcp.discover connection_id=%s status=failed failure_code=%s duration_ms=%s",
        target.connection_id,
        failure_code,
        _elapsed_ms(started),
    )


def _iter_causes(exc: BaseException) -> Iterator[BaseException]:
    """Flatten an exception into everything it is standing in for.

    anyio runs the transport in a task group, so a connect failure arrives
    wrapped in an ExceptionGroup with the real cause several links down. The
    mapper has to see all of it to classify honestly.
    """

    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)


def _failure_code(exc: BaseException, observation: _Observation) -> str:
    """Classify a failure into one stable code, revealing nothing about it."""

    if observation.blocked_code is not None:
        return observation.blocked_code
    causes = list(_iter_causes(exc))
    for cause in causes:
        if isinstance(cause, McpRemoteError):
            return cause.failure_code
        if isinstance(cause, McpTargetError):
            return cause.failure_code
    if observation.last_http_status in (401, 403):
        return MCP_AUTH_FAILED
    for cause in causes:
        if isinstance(
            cause,
            httpx2.ConnectTimeout
            | httpx2.PoolTimeout
            | httpcore2.ConnectTimeout
            | httpcore2.PoolTimeout,
        ):
            return MCP_CONNECT_TIMEOUT
    for cause in causes:
        if isinstance(cause, httpx2.ConnectError | httpx2.ProxyError | httpcore2.ConnectError):
            return MCP_CONNECT_FAILED
    for cause in causes:
        if isinstance(cause, MCPError | httpx2.ProtocolError):
            return MCP_PROTOCOL_ERROR
    for cause in causes:
        if isinstance(cause, httpx2.TimeoutException | TimeoutError):
            return MCP_SERVER_UNAVAILABLE
    return MCP_SERVER_UNAVAILABLE


__all__ = [
    "FAILURE_CODES",
    "MCP_AUTH_FAILED",
    "MCP_CALL_ABANDONED",
    "MCP_CONNECT_FAILED",
    "MCP_CONNECT_TIMEOUT",
    "MCP_DISCOVERY_INVALID",
    "MCP_DISCOVERY_LIMIT_EXCEEDED",
    "MCP_DISCOVERY_PAYLOAD_TOO_LARGE",
    "MCP_DNS_FAILED",
    "MCP_PROTOCOL_ERROR",
    "MCP_SERVER_UNAVAILABLE",
    "MCP_TARGET_FORBIDDEN",
    "MCP_TOOL_CALL_FAILED",
    "MCP_TOOL_OUTPUT_INVALID",
    "MCP_TOOL_RESULT_TOO_LARGE",
    "MCP_TOOL_RESULT_UNSUPPORTED",
    "MCP_TOOL_SCHEMA_TOO_LARGE",
    "DispatchState",
    "GuardedAsyncTransport",
    "McpCallOutcome",
    "McpCallStatus",
    "McpClientAdapter",
    "McpConnectionTarget",
    "McpDiscoveryOutcome",
    "McpRemoteError",
    "McpSessionPool",
    "McpTestOutcome",
    "NormalizedMcpFailure",
    "NormalizedMcpServerInfo",
    "NormalizedMcpTool",
]
