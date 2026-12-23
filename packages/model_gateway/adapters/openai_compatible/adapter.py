"""One guarded HTTPX dispatch per gateway attempt. No SDK or implicit retries."""

from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager

import httpx

from packages.core.config.settings import get_settings
from packages.model_gateway.adapters.common.codec import _value
from packages.model_gateway.adapters.common.transport import (
    ProviderResponseTimeout,
    TransportFactory,
    guarded_http_client,
)
from packages.model_gateway.cache_capability import PromptCacheCapability, prompt_cache_capability
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
)
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential

from .errors import normalize_error
from .request import build_request
from .response import bad_response, parse_response
from .streaming import stream_response

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
_AUTO_RESPONSE_PHASE_SECONDS = 30.0


def _response_phase_limit(profile: ModelProfile) -> float | None:
    """Only an explicit native + auto profile opts in, never a request hint."""
    caps = getattr(profile, "capabilities", None)
    if _value(caps, "gateway_adapter") == "native" and _value(caps, "reasoning_mode") == "auto":
        return _AUTO_RESPONSE_PHASE_SECONDS
    return None


async def _read_json(response: httpx.Response) -> bytes:
    body = bytearray()
    async for block in response.aiter_bytes():
        if len(body) + len(block) > MAX_RESPONSE_BYTES:
            raise bad_response()
        body.extend(block)
    return bytes(body)


async def _raise_status(response: httpx.Response) -> None:
    # aread() on the untrusted stream has no size limit. Buffer only a bounded
    # decoded representation, discarding oversized envelopes but retaining status.
    async def bounded_body() -> AsyncIterator[bytes]:
        body = bytearray()
        async for block in response.aiter_bytes():
            if len(body) + len(block) > MAX_ERROR_BYTES:
                return
            body.extend(block)
        yield bytes(body)

    headers = httpx.Headers(response.headers)
    headers.pop("content-encoding", None)
    buffered = httpx.Response(
        response.status_code, headers=headers, request=response.request, content=bounded_body()
    )
    await buffered.aread()
    buffered.raise_for_status()


class NativeProviderAdapter:
    def __init__(
        self,
        *,
        egress_policy: ProviderEgressPolicy | None = None,
        egress_transport_factory: TransportFactory | None = None,
    ) -> None:
        self.egress_policy = egress_policy or ProviderEgressPolicy(
            private_cidrs=get_settings().model_provider_private_cidrs
        )
        self.egress_transport_factory = egress_transport_factory

    @staticmethod
    def prompt_cache_capability(
        profile: ModelProfile, credential: ProviderCredential
    ) -> PromptCacheCapability:
        return prompt_cache_capability(base_url=credential.base_url, model=profile.model)

    @asynccontextmanager
    async def _attempt(
        self,
        profile: ModelProfile,
        credential: ProviderCredential,
        request: ModelRequest,
        *,
        stream: bool,
    ) -> AsyncIterator[httpx.Response]:
        bound = None
        try:
            body = build_request(profile, credential, request, stream=stream)
            async with guarded_http_client(
                credential.provider,
                credential.base_url,
                float(profile.timeout_seconds),
                policy=self.egress_policy,
                transport_factory=self.egress_transport_factory,
                streaming=stream,
                response_phase_limit=_response_phase_limit(profile),
            ) as bound:
                async with bound.client.stream(
                    "POST",
                    bound.base_url.rstrip("/") + "/chat/completions",
                    headers={
                        "Authorization": f"Bearer {credential.secret}",
                        "Accept": "text/event-stream" if stream else "application/json",
                        "Accept-Encoding": "identity",
                    },
                    json=body,
                ) as response:
                    if not response.is_success:
                        await _raise_status(response)
                    yield response
        except ProviderResponseTimeout:
            # A local watchdog cannot establish whether the provider completed
            # this generation. Do not recommend repeating the same attempt.
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_TIMEOUT) from None
        except Exception as error:
            raise normalize_error(error, bound) from None

    async def complete(
        self, profile: ModelProfile, credential: ProviderCredential, request: ModelRequest
    ) -> ModelResponse:
        async with self._attempt(profile, credential, request, stream=False) as response:
            return parse_response(await _read_json(response), profile, credential)

    async def stream(
        self, profile: ModelProfile, credential: ProviderCredential, request: ModelRequest
    ) -> AsyncIterator[ModelStreamEvent]:
        async with self._attempt(profile, credential, request, stream=True) as response:
            async with aclosing(stream_response(response, profile, credential)) as events:
                async for event in events:
                    yield event

    async def health(self, profile: ModelProfile, credential: ProviderCredential) -> None:
        request = ModelRequest(messages=(ModelMessage(role="user", content="ping"),))
        await self.complete(profile, credential, request)
