"""HTTP proxy transport for a single validated scholarly request hop."""

from __future__ import annotations

import ssl
from typing import Any

import httpcore2
import httpx2


class _ProxyStream(httpcore2.AsyncNetworkStream):
    def __init__(
        self, stream: httpcore2.AsyncNetworkStream, origin_tls: ssl.SSLContext, origin_host: str
    ) -> None:
        self._stream = stream
        self._origin_tls = origin_tls
        self._origin_host = origin_host

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return await self._stream.read(max_bytes, timeout)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._stream.write(buffer, timeout)

    async def aclose(self) -> None:
        await self._stream.aclose()

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        # The CONNECT authority is numeric; the origin certificate still names the origin.
        if ssl_context is self._origin_tls:
            return await self._stream.start_tls(ssl_context, self._origin_host, timeout)
        stream = await self._stream.start_tls(ssl_context, server_hostname, timeout)
        return _ProxyStream(stream, self._origin_tls, self._origin_host)


class _ProxyBackend(httpcore2.AnyIOBackend):
    def __init__(self, origin_tls: ssl.SSLContext, origin_host: str) -> None:
        self._origin_tls = origin_tls
        self._origin_host = origin_host

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        stream = await super().connect_tcp(host, port, timeout, local_address, socket_options)
        return _ProxyStream(stream, self._origin_tls, self._origin_host)


class _NumericProxyPool(httpcore2.AsyncHTTPProxy):
    async def handle_async_request(self, request: httpcore2.Request) -> httpcore2.Response:
        # httpcore serializes the host verbatim when forming proxy request targets.
        if b":" in request.url.host:
            request.url.host = b"[" + request.url.host + b"]"
        return await super().handle_async_request(request)


class PinnedHttpProxyTransport(httpx2.AsyncHTTPTransport):
    """Keep HTTPX's streaming and error mapping with a proxy-aware TLS backend."""

    def __init__(self, proxy: httpx2.Proxy, origin_host: str) -> None:
        origin_tls = httpx2.create_ssl_context()
        self._pool = _NumericProxyPool(
            proxy_url=httpcore2.URL(
                scheme=proxy.url.raw_scheme,
                host=proxy.url.raw_host,
                port=proxy.url.port,
                target=proxy.url.raw_path,
            ),
            proxy_auth=proxy.raw_auth,
            proxy_headers=proxy.headers.raw,
            proxy_ssl_context=proxy.ssl_context,
            ssl_context=origin_tls,
            network_backend=_ProxyBackend(origin_tls, origin_host),
        )
