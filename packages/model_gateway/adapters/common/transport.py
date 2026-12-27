"""Per-attempt guarded HTTP clients for the two supported SDK paths.

The socket uses an authorized numeric address; httpcore retains the original
origin for Host, TLS SNI and certificate verification. No provider request can
select a proxy, follow a redirect or open a socket outside this boundary.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import Context
from dataclasses import dataclass

import httpcore
import httpx

from packages.core.execution_context.dispatch import check_dispatch
from packages.model_gateway import timing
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
_PRECONNECT_TIMEOUT = 2.0
_PRECONNECT_INTERVAL = 20.0
_DEEPSEEK_ORIGIN = "https://api.deepseek.com"

# Phase ceilings, in seconds. The gateway owns the overall attempt deadline.
# A provider may reason silently before headers or between SSE events.
_POOL_WAIT_SECONDS = 5.0
_CONNECT_SECONDS = 10.0
_HEADERS_SECONDS = 180.0
_READ_IDLE_SECONDS = 120.0


class ProviderResponseTimeout(httpcore.ReadTimeout):
    """A local response deadline elapsed after dispatch may have reached the provider."""


def _load_trust_store():
    return httpx.create_ssl_context(verify=True, trust_env=False)


def _phase_timeouts(timeout: float, response_phase_limit: float | None = None) -> httpx.Timeout:
    return httpx.Timeout(
        timeout,
        pool=min(timeout, _POOL_WAIT_SECONDS),
        connect=min(timeout, _CONNECT_SECONDS),
        read=timeout if response_phase_limit is None else min(timeout, response_phase_limit),
    )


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

    def reusable(self, now: float) -> bool:
        return now < min(self.expires, self.idle_until) and _idle_connection(self.pool) is not None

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
        self.deepseek_preconnect_after = 0.0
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
            free = [slot for slot in reversed(matching) if not slot.busy]
            if free:
                # The last release may be an empty pool after a cancelled probe
                # or a closed stream. Prefer a live socket without waiting for one.
                slot = free[0]
                if len(free) > 1:
                    now = asyncio.get_running_loop().time()
                    for candidate in free:
                        if candidate.reusable(now):
                            slot = candidate
                            break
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
    async def lease(self, scope, endpoint, policy, delegate, timeouts, connecting):
        loop = asyncio.get_running_loop()
        slot = None
        try:
            try:
                async with asyncio.timeout(timeouts.get("pool")):
                    slot = await self.reserve(scope)
                    slot.cancel_timer()
            except TimeoutError:
                raise httpcore.PoolTimeout() from None
            # Resolve after waiting for capacity, even for an already warm socket.
            # DNS, TCP (including alternate addresses) and TLS share one budget.
            if timeouts.get("connect") is not None:
                connecting.reschedule(loop.time() + timeouts["connect"])
            auth = await policy.authorize(endpoint)
            if auth.endpoint != endpoint:
                raise ProviderEgressError(TARGET_FORBIDDEN)
            addresses = frozenset(auth.addresses)
            if slot.addresses != addresses or loop.time() >= min(slot.expires, slot.idle_until):
                await slot.close()
            if slot.pool is None:
                # Only local certificate loading leaves the loop. Keep each TLS
                # context pool-local and never copy request state into the worker.
                ssl_context = await loop.run_in_executor(None, Context().run, _load_trust_store)
                slot.backend = _PinnedProviderBackend(endpoint, policy, delegate)
                slot.pool = httpcore.AsyncConnectionPool(
                    ssl_context=ssl_context,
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
            # Ownership starts at reserve(), including pool-timeout teardown.
            if slot is not None:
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


def _pool_scope(provider, endpoint, policy):
    # Default policies are recreated with adapters. Custom resolvers stay
    # isolated by policy identity, even with identical CIDRs.
    custom = type(policy) is not ProviderEgressPolicy or policy._resolver is not _default_resolver
    return provider, endpoint, policy.private_cidrs, id(policy) if custom else None


def _idle_connection(pool):
    # Each leased HTTP/1.1 pool has capacity one.
    if pool is not None:
        for conn in pool.connections:
            if conn.is_idle() and conn.is_available() and not conn.has_expired():
                return conn
    return None


async def preconnect_deepseek() -> bool:
    """On demand only. True means a newly warmed socket, not model availability.

    Call on the serving loop. No credential lookup, private CIDR exceptions,
    model attempt metrics, retries or periodic refresh.
    """
    registry = _registry()
    now = asyncio.get_running_loop().time()
    if registry.closed or now < registry.deepseek_preconnect_after:
        return False
    try:
        endpoint = parse_provider_endpoint(_DEEPSEEK_ORIGIN)
        policy = ProviderEgressPolicy()
        scope = _pool_scope("deepseek", endpoint, policy)
        # Leave at least one free lease for real traffic, never evict or wait.
        if _MAX_PER_SCOPE < 2 or len(registry.slots) >= _MAX_CONNECTIONS - 1:
            return False
        matching = [slot for slot in registry.slots if slot.scope == scope]
        if len(matching) >= _MAX_PER_SCOPE or any(
            slot.busy or slot.reusable(now) for slot in matching
        ):
            return False
        # Claim the interval before the first await, including failed probes.
        registry.deepseek_preconnect_after = now + _PRECONNECT_INTERVAL
        timeouts = _phase_timeouts(_PRECONNECT_TIMEOUT).as_dict()
        async with asyncio.timeout(_PRECONNECT_TIMEOUT), asyncio.timeout(None) as connecting:
            async with registry.lease(scope, endpoint, policy, None, timeouts, connecting) as pool:
                await check_dispatch()
                # httpcore sends only Host, with no cookie jar, redirects or body.
                async with pool.stream(
                    "HEAD", _DEEPSEEK_ORIGIN + "/", extensions={"timeout": timeouts}
                ) as response:
                    # An anonymous HEAD can require authentication. A 401
                    # proves the origin answered, never that a model is usable.
                    if not (200 <= response.status < 300 or response.status in (401, 404, 405)):
                        return False
                    await response.aread()
                return not registry.closed and _idle_connection(pool) is not None
    except Exception:
        # Best effort only. External cancellation still propagates.
        return False


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream, stack, active, idle):
        self.stream = stream
        self.stack = stack
        self.active = active
        self.idle = idle
        active.add(self)

    async def __aiter__(self):
        iterator = aiter(self.stream)
        while True:
            try:
                # A timer must never span a yield to the downstream consumer.
                async with asyncio.timeout(self.idle):
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                return
            except (TimeoutError, httpcore.ReadTimeout):
                raise ProviderResponseTimeout() from None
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
        self.send_started = False
        self.headers_deadline: float | None = None
        self.limits: httpx.Timeout | None = None
        self.active: set[_ResponseStream] = set()
        self.blocked_failure_code: str | None = None

    async def handle_async_request(self, request):
        started = time.perf_counter()
        # SDKs can override client defaults on individual calls. Only tighten
        # those values, never reset a caller's shorter phase timeout.
        timeouts = dict(request.extensions.get("timeout", {}))
        if self.limits is not None:
            for key, cap in self.limits.as_dict().items():
                if timeouts.get(key) is None or timeouts[key] > cap:
                    timeouts[key] = cap
        if (
            self.headers_deadline is not None
            and asyncio.get_running_loop().time() >= self.headers_deadline
        ):
            raise httpcore.ConnectTimeout()
        headers = asyncio.timeout_at(self.headers_deadline)
        connecting = asyncio.timeout(None)
        try:
            async with headers, connecting:
                return await self._send(request, started, timeouts, connecting)
        except TimeoutError:
            if connecting.expired() or (headers.expired() and not self.send_started):
                raise httpcore.ConnectTimeout() from None
            if headers.expired():
                raise ProviderResponseTimeout() from None
            raise

    async def _send(self, request, started, timeouts, connecting):
        previous_trace = request.extensions.get("trace")
        measured = False
        observe_connection = self.provider == "deepseek" and self.endpoint.url == _DEEPSEEK_ORIGIN
        connected = False

        async def trace(name, info):
            nonlocal measured, connected
            if observe_connection and not connected:
                if (
                    name == "connection.connect_tcp.complete"
                    and info.get("return_value") is not None
                ):
                    connected = True
                    timing.record_connection(False)
                elif (
                    name == "http11.send_request_headers.complete"
                    and idle_connection is not None
                    and any(conn is idle_connection for conn in pool.connections)
                    and not idle_connection.is_idle()
                    and not idle_connection.is_closed()
                ):
                    # A matching slot alone is insufficient. httpcore can
                    # discard an idle connection immediately before sending.
                    connected = True
                    timing.record_connection(True)
            # Includes queueing, authorization and any TCP/TLS setup. A failed
            # connection has no send event and therefore no wait sample.
            if not measured and name == "http11.send_request_headers.started":
                # An immediately ready socket may never suspend before sending.
                now = asyncio.get_running_loop().time()
                connect_deadline = connecting.when()
                if connect_deadline is not None and now >= connect_deadline:
                    raise httpcore.ConnectTimeout()
                if self.headers_deadline is not None and now >= self.headers_deadline:
                    raise httpcore.ConnectTimeout()
                connecting.reschedule(None)
                measured = True
                self.send_started = True
                timing.mark_dispatch()
                timing.observe("connection_wait_ms", (time.perf_counter() - started) * 1000)
            if previous_trace is not None:
                await previous_trace(name, info)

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
            policy = self.policy
            scope = _pool_scope(self.provider, self.endpoint, policy)
            registry = self.private or _registry()
            pool = await stack.enter_async_context(
                registry.lease(
                    scope,
                    self.endpoint,
                    policy,
                    self.delegate,
                    timeouts,
                    connecting,
                )
            )
            await check_dispatch()
            # The gateway reserves one physical send per SDK attempt. A library
            # retry must never spend that reservation twice, even concurrently.
            if self.single_dispatch and self.dispatched:
                raise ProviderEgressError(TARGET_FORBIDDEN)
            self.dispatched = True
            # HTTPX supplies one read timeout. Keep its original bound for
            # both phases without letting either phase cap shorten the other.
            idle = timeouts.get("read")
            if self.limits is not None:
                timeouts["read"] = min(idle, _HEADERS_SECONDS)
                idle = min(idle, _READ_IDLE_SECONDS)
            idle_connection = _idle_connection(pool) if observe_connection else None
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
                    extensions={**request.extensions, "timeout": timeouts, "trace": trace},
                )
            )
            stack.push_async_callback(response.aclose)
            timing.mark("response_headers_ms")
            if (
                self.headers_deadline is not None
                and asyncio.get_running_loop().time() >= self.headers_deadline
            ):
                raise ProviderResponseTimeout()
            if 300 <= response.status < 400:
                raise ProviderEgressError(TARGET_FORBIDDEN)
            # httpcore samples read again when the body iterator starts.
            timeouts["read"] = idle
            return httpx.Response(
                response.status,
                headers=response.headers,
                stream=_ResponseStream(response.stream, stack, self.active, idle),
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
class GuardedHTTPClient:
    client: httpx.AsyncClient
    transport: GuardedProviderTransport
    base_url: str


@asynccontextmanager
async def guarded_http_client(
    provider: str,
    base_url: str | None,
    timeout: float,
    *,
    policy: ProviderEgressPolicy,
    transport_factory: TransportFactory | None = None,
    streaming: bool = False,
    response_phase_limit: float | None = None,
) -> AsyncIterator[GuardedHTTPClient]:
    # Scope the cap to this attempt, never to the shared connection or the
    # whole body. The header clock starts before client and request setup.
    limits = _phase_timeouts(timeout, response_phase_limit)
    assert limits.read is not None  # bounded by the profile, including for legacy clients
    deadline = asyncio.get_running_loop().time() + min(limits.read, _HEADERS_SECONDS)
    endpoint = parse_provider_endpoint(effective_provider_base_url(provider, base_url))
    transport = (
        transport_factory(endpoint, policy)
        if transport_factory is not None
        else GuardedProviderTransport(
            endpoint, policy, provider=provider.strip().lower().replace("_", "-")
        )
    )
    transport.single_dispatch = True
    transport.headers_deadline = deadline
    transport.limits = limits
    async with httpx.AsyncClient(
        transport=transport,
        # A gzip encoder can withhold the entire first SSE event until a
        # later flush. Keep HTTPX decoding enabled if the server ignores this.
        headers={"Accept-Encoding": "identity"} if streaming else None,
        timeout=transport.limits,
        follow_redirects=False,
        trust_env=False,
    ) as http_client:
        yield GuardedHTTPClient(http_client, transport, endpoint.url)
