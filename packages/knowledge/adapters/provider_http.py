"""HTTP clients for retrieval providers. Keep the approved IP below TLS."""

from __future__ import annotations

import ipaddress
import socket

import httpcore
import httpx

from packages.core.network_address import is_strict_global_address
from packages.model_gateway.egress import (
    ProviderEgressError,
    ProviderEgressPolicy,
    ProviderEndpoint,
    parse_provider_endpoint,
)


def provider_url(url: str, client: httpx.Client | httpx.AsyncClient | None) -> str:
    """Only in-process transports may replace the guarded network client."""
    if client is not None:
        if not isinstance(client._transport, httpx.MockTransport) or client._mounts:
            raise ValueError("Injected retrieval clients must use an in-process transport")
        # Legacy offline fixtures also use plaintext named origins.
        if url.startswith("http://"):
            return parse_provider_endpoint("https://" + url[7:]).url.replace("https:", "http:", 1)
    try:
        return parse_provider_endpoint(url).url
    except ProviderEgressError:
        raise ValueError("Invalid retrieval provider endpoint") from None


class _PinnedBackend(httpcore.SyncBackend):
    """Sync counterpart of the model gateway backend, for HTTPX's blocking pool."""

    def __init__(self, endpoint: ProviderEndpoint, private_cidrs: tuple[str, ...]) -> None:
        self.endpoint = endpoint
        self.networks = tuple(
            ipaddress.ip_network(value)
            for value in ProviderEgressPolicy(private_cidrs).private_cidrs
        )

    def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ) -> httpcore.NetworkStream:
        if (host, port) != (self.endpoint.host, self.endpoint.port):
            raise httpcore.ConnectError("Unexpected retrieval provider origin")
        try:
            answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(answer[4][0]) for answer in answers]
        except (OSError, ValueError):
            raise httpcore.ConnectError("Retrieval provider resolution failed") from None
        if not addresses or any(
            getattr(ip, "scope_id", None)
            or (self.endpoint.scheme == "http" and not ip.is_loopback)
            or not (is_strict_global_address(ip) or any(ip in net for net in self.networks))
            for ip in addresses
        ):
            raise httpcore.ConnectError("Retrieval provider address is not authorized")

        # The HTTP origin, Host, certificate checks and SNI still use the
        # configured hostname. Only the TCP delegate receives a numeric IP.
        address = addresses[0]
        stream = super().connect_tcp(str(address), port, timeout, local_address, socket_options)
        try:
            peer = stream.get_extra_info("server_addr")
            if ipaddress.ip_address(peer[0]) == address and peer[1] == port:
                return stream
        except (IndexError, TypeError, ValueError, OSError):
            pass
        stream.close()
        raise httpcore.ConnectError("Unexpected retrieval provider peer")


class _PinnedTransport(httpx.HTTPTransport):
    def __init__(
        self, endpoint: ProviderEndpoint, private_cidrs: tuple[str, ...], limits: httpx.Limits
    ) -> None:
        # HTTPTransport exposes no backend parameter. Supply its pool directly,
        # retaining HTTPX stream ownership and exception mapping.
        self._pool = httpcore.ConnectionPool(
            network_backend=_PinnedBackend(endpoint, private_cidrs),
            ssl_context=httpx.create_ssl_context(trust_env=False),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            retries=0,
        )


def provider_client(
    base_url: str, timeout: float, limits: httpx.Limits, private_cidrs: tuple[str, ...]
) -> httpx.Client:
    return httpx.Client(
        transport=_PinnedTransport(parse_provider_endpoint(base_url), private_cidrs, limits),
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    )
