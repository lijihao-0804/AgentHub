"""LiteLLM SDK construction and compatibility exports for the guarded transport."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import Any

import httpx

from packages.model_gateway.adapters.common import transport as _transport
from packages.model_gateway.adapters.common.transport import guarded_http_client
from packages.model_gateway.egress import (
    TARGET_FORBIDDEN,
    ProviderEgressError,
    ProviderEgressPolicy,
)

GuardedProviderTransport = _transport.GuardedProviderTransport
TransportFactory = _transport.TransportFactory
close_provider_http_pools = _transport.close_provider_http_pools
_PinnedProviderBackend = _transport._PinnedProviderBackend
_registry = _transport._registry
_POOL_LIMITS = {"_MAX_CONNECTIONS", "_MAX_PER_SCOPE", "_TTL_SECONDS", "_IDLE_SECONDS"}


class _LegacyExports(ModuleType):
    """Keep old pool limit overrides on the same registry as native clients."""

    def __getattr__(self, name):
        if name in _POOL_LIMITS:
            return getattr(_transport, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in _POOL_LIMITS:
            setattr(_transport, name, value)
        else:
            super().__setattr__(name, value)


sys.modules[__name__].__class__ = _LegacyExports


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
    async with guarded_http_client(
        provider,
        base_url,
        timeout,
        policy=policy,
        transport_factory=transport_factory,
        streaming=streaming,
    ) as bound:
        http_client = bound.client
        if response_hook is not None:
            http_client.event_hooks["response"].append(response_hook)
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
                base_url=bound.base_url,
                max_retries=0,
                timeout=timeout,
                http_client=http_client,
            )
        yield GuardedSDKClient(sdk, bound.transport, bound.base_url)
