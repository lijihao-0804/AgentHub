"""Per-attempt guarded HTTP clients for the two supported SDK paths.

The socket uses an authorized numeric address; httpcore retains the original
origin for Host, TLS SNI and certificate verification. No provider request can
select a proxy, follow a redirect or open a socket outside this boundary.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import Context
from dataclasses import dataclass
from typing import Any

import httpcore
import httpx

from packages.core.execution_context.dispatch import check_dispatch
from packages.model_gateway.egress import (
    TARGET_FORBIDDEN,
    ProviderEgressError,
    ProviderEgressPolicy,
    ProviderEndpoint,
    _default_resolver,
    effective_provider_base_url,
    parse_provider_endpoint,
)


def _peer_address(stream: httpcore.AsyncNetworkStream) -> str | None:
    try:
        peer = stream.get_extra_info("server_addr")
    except Exception:
        return None
    if isinstance(peer, tuple | list) and peer:
        return str(peer[0])
    return peer if isinstance(peer, str) else None


class _PinnedProviderBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, endpoint, policy, delegate=None):
        self.endpoint = endpoint
        self.authorization = None
        self.policy = policy
        self.delegate = delegate or httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if host != self.endpoint.host or port != self.endpoint.port:
            raise ProviderEgressError(TARGET_FORBIDDEN)
        async with asyncio.timeout(timeout):
            authorization = self.authorization or await self.policy.authorize(self.endpoint)
            for index, address in enumerate(authorization.addresses):
                try:
                    stream = await self.delegate.connect_tcp(
                        address,
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout):
                    if index + 1 == len(authorization.addresses):
                        raise
                    # No HTTP request bytes have reached a provider. Trying
                    # another already-authorized TCP address is not a model retry.
                    continue
                try:
                    peer = authorization.authorize_peer(_peer_address(stream))
                    if peer != address:
                        raise ProviderEgressError(TARGET_FORBIDDEN)
                except BaseException:
                    await stream.aclose()
                    raise
                return stream
        raise ProviderEgressError(TARGET_FORBIDDEN)

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise ProviderEgressError(TARGET_FORBIDDEN)

    async def sleep(self, seconds):
        await self.delegate.sleep(seconds)


_MAX_CONNECTIONS = 64
_MAX_PER_SCOPE = 8
_TTL_SECONDS = 60.0
_IDLE_SECONDS = 20.0


@dataclass(eq=False)
class _Slot:
    scope: tuple
    busy: bool = True
    pool: httpcore.AsyncConnectionPool | None = None
    addresses: frozenset[str] = frozenset()
    expires: float = 0
    idle_until: float = 0
    timer: asyncio.TimerHandle | None = None
    backend: _PinnedProviderBackend | None = None

    def cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    async def close(self):
        self.cancel_timer()
        self.backend = None
        pool, self.pool = self.pool, None
        if pool is not None:
            await pool.aclose()


class _Registry:
    """Loop-local HTTP/1.1 slots. A lease covers DNS through response close."""

    def __init__(self):
        self.slots: list[_Slot] = []
        self.available = asyncio.Event()
        self.closed = False
        self.closing: set[asyncio.Task] = set()

    def expire(self, slot):
        self.slots.remove(slot)
        self.available.set()
        task = asyncio.create_task(slot.close())
        self.closing.add(task)
        task.add_done_callback(self.closing.discard)

    async def reserve(self, scope):
        while not self.closed:
            matching = [slot for slot in self.slots if slot.scope == scope]
            for slot in reversed(matching):
                if not slot.busy:
                    slot.busy = True
                    return slot
            if len(matching) < _MAX_PER_SCOPE:
                if len(self.slots) < _MAX_CONNECTIONS:
                    slot = _Slot(scope)
                    self.slots.append(slot)
                    return slot
                for slot in self.slots:  # least recently released first
                    if not slot.busy:
                        slot.busy = True
                        slot.scope = scope
                        slot.expires = 0
                        return slot
            self.available.clear()
            await self.available.wait()
        raise httpcore.PoolTimeout()

    @asynccontextmanager
    async def lease(self, scope, endpoint, policy, delegate, timeouts):
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(timeouts.get("pool")):
                slot = await self.reserve(scope)
                slot.cancel_timer()
        except TimeoutError:
            raise httpcore.PoolTimeout() from None
        try:
            # Resolve after waiting for capacity, even for an already warm socket.
            async with asyncio.timeout(timeouts.get("connect")):
                auth = await policy.authorize(endpoint)
            if auth.endpoint != endpoint:
                raise ProviderEgressError(TARGET_FORBIDDEN)
            addresses = frozenset(auth.addresses)
            if slot.addresses != addresses or loop.time() >= min(slot.expires, slot.idle_until):
                await slot.close()
            if slot.pool is None:
                slot.backend = _PinnedProviderBackend(endpoint, policy, delegate)
                slot.pool = httpcore.AsyncConnectionPool(
                    ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
                    max_connections=1,
                    max_keepalive_connections=1,
                    keepalive_expiry=_IDLE_SECONDS,
                    network_backend=slot.backend,
                )
                slot.addresses = addresses
                slot.expires = loop.time() + _TTL_SECONDS
            # An idle socket can disappear between checkout and send.
            # Reconnect only with the current request's authorization.
            assert slot.backend is not None
            slot.backend.authorization = auth
            yield slot.pool
        finally:
            self.slots.remove(slot)
            self.available.set()
            if self.closed or loop.time() >= slot.expires:
                await slot.close()
            else:
                slot.busy = False
                slot.idle_until = loop.time() + _IDLE_SECONDS
                self.slots.append(slot)
                # Do not retain request context (credentials, traces) in a timer.
                slot.timer = loop.call_at(
                    min(slot.expires, slot.idle_until), self.expire, slot, context=Context()
                )

    async def aclose(self):
        self.closed = True
        self.available.set()
        idle = [slot for slot in self.slots if not slot.busy]
        self.slots = [slot for slot in self.slots if slot.busy]
        for slot in idle:
            slot.cancel_timer()
        await asyncio.gather(*self.closing, *(slot.close() for slot in idle))


_REGISTRY_ATTR = "_agenthub_provider_http_pools"


def _registry():
    loop = asyncio.get_running_loop()
    registry = getattr(loop, _REGISTRY_ATTR, None)
    if registry is None:
        registry = _Registry()
        setattr(loop, _REGISTRY_ATTR, registry)
    return registry


async def close_provider_http_pools() -> None:
    """Call on each serving loop after draining requests, before loop shutdown."""
    loop = asyncio.get_running_loop()
    registry = getattr(loop, _REGISTRY_ATTR, None)
    if registry is not None:
        delattr(loop, _REGISTRY_ATTR)
        await registry.aclose()


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream, stack, active):
        self.stream = stream
        self.stack = stack
        self.active = active
        active.add(self)

    async def __aiter__(self):
        async for chunk in self.stream:
            yield chunk

    async def aclose(self):
        if self in self.active:
            self.active.remove(self)
            await self.stack.aclose()


class GuardedProviderTransport(httpx.AsyncBaseTransport):
    """Keep SDK state attempt-local. Only production transports share sockets."""

    def __init__(self, endpoint, policy, *, network_backend=None, provider=None):
        self.endpoint = endpoint
        self.policy = policy
        self.delegate = network_backend
        self.provider = provider
        self.private = _Registry() if provider is None or network_backend is not None else None
        self.single_dispatch = False
        self.dispatched = False
        self.active: set[_ResponseStream] = set()
        self.blocked_failure_code: str | None = None

    async def handle_async_request(self, request):
        stack = AsyncExitStack()
        try:
            target = parse_provider_endpoint(str(request.url))
            base = self.endpoint.url
            if (
                (target.url != base and not target.url.startswith(base + "/"))
                or request.headers.get("host", "").lower() != request.url.netloc.decode().lower()
                or "sni_hostname" in request.extensions
            ):
                raise ProviderEgressError(TARGET_FORBIDDEN)
            # Default policies are recreated with adapters. Custom resolvers
            # stay isolated by policy identity, even with identical CIDRs.
            policy = self.policy
            custom = (
                type(policy) is not ProviderEgressPolicy
                or policy._resolver is not _default_resolver
            )
            scope = (
                self.provider,
                self.endpoint,
                policy.private_cidrs,
                id(policy) if custom else None,
            )
            registry = self.private or _registry()
            pool = await stack.enter_async_context(
                registry.lease(
                    scope,
                    self.endpoint,
                    policy,
                    self.delegate,
                    request.extensions.get("timeout", {}),
                )
            )
            await check_dispatch()
            # The gateway reserves one physical send per SDK attempt. A library
            # retry must never spend that reservation twice, even concurrently.
            if self.single_dispatch and self.dispatched:
                raise ProviderEgressError(TARGET_FORBIDDEN)
            self.dispatched = True
            response = await pool.handle_async_request(
                httpcore.Request(
                    method=request.method,
                    url=httpcore.URL(
                        scheme=request.url.raw_scheme,
                        host=request.url.raw_host,
                        port=request.url.port,
                        target=request.url.raw_path,
                    ),
                    headers=request.headers.raw,
                    content=request.stream,
                    extensions=request.extensions,
                )
            )
            stack.push_async_callback(response.aclose)
            if 300 <= response.status < 400:
                raise ProviderEgressError(TARGET_FORBIDDEN)
            return httpx.Response(
                response.status,
                headers=response.headers,
                stream=_ResponseStream(response.stream, stack, self.active),
                extensions=response.extensions,
            )
        except BaseException as error:
            if isinstance(error, ProviderEgressError):
                self.blocked_failure_code = error.failure_code
            await stack.aclose()
            raise

    async def aclose(self):
        for stream in tuple(self.active):
            await stream.aclose()
        if self.private is not None:
            await self.private.aclose()


TransportFactory = Callable[[ProviderEndpoint, ProviderEgressPolicy], GuardedProviderTransport]


@dataclass(frozen=True)
class GuardedSDKClient:
    client: Any
    transport: GuardedProviderTransport
    base_url: str


@asynccontextmanager
async def guarded_sdk_client(
    provider: str,
    base_url: str | None,
    secret: str,
    timeout: float,
    *,
    policy: ProviderEgressPolicy,
    transport_factory: TransportFactory | None = None,
    response_hook: Callable[[httpx.Response], Awaitable[None]] | None = None,
    streaming: bool = False,
) -> AsyncIterator[GuardedSDKClient]:
    endpoint = parse_provider_endpoint(effective_provider_base_url(provider, base_url))
    transport = (
        transport_factory(endpoint, policy)
        if transport_factory is not None
        else GuardedProviderTransport(
            endpoint, policy, provider=provider.strip().lower().replace("_", "-")
        )
    )
    transport.single_dispatch = True
    async with httpx.AsyncClient(
        transport=transport,
        # A gzip encoder can withhold the entire first SSE event until a
        # later flush. Keep HTTPX decoding enabled if the server ignores this.
        headers={"Accept-Encoding": "identity"} if streaming else None,
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        event_hooks={"response": [response_hook]} if response_hook else None,
    ) as http_client:
        if provider.strip().lower().replace("_", "-") == "deepseek":
            from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

            class GuardedHTTPHandler(AsyncHTTPHandler):
                # Do not call the base constructor: it creates an unguarded
                # proxy-aware client before a caller can replace it.
                def __init__(self):
                    self.timeout = timeout
                    self.event_hooks = None
                    self.ssl_verify = True
                    self.shared_session = None
                    self._owns_client = False
                    self._client = http_client
                    self.client_alias = "agenthub-guarded-provider"

                def create_client(self, *args, **kwargs):
                    if http_client.is_closed:
                        raise ProviderEgressError(TARGET_FORBIDDEN)
                    return http_client

            sdk = GuardedHTTPHandler()
        else:
            from openai import AsyncOpenAI

            sdk = AsyncOpenAI(
                api_key=secret,
                base_url=endpoint.url,
                max_retries=0,
                timeout=timeout,
                http_client=http_client,
            )
        yield GuardedSDKClient(sdk, transport, endpoint.url)
