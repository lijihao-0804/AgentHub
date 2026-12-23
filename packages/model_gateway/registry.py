"""Closed server-side transport selection. Never retry a request on a different SDK."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import TYPE_CHECKING

from packages.model_gateway.cache_capability import PromptCacheCapability
from packages.model_gateway.contracts import ModelRequest, ModelResponse, ModelStreamEvent
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ProviderCredential
from packages.model_gateway.profile_resolution import ResolvedModelProfile

if TYPE_CHECKING:
    from packages.model_gateway.gateway import ModelProviderAdapter


def default_adapter() -> str:
    choice = os.getenv("AGENTHUB_MODEL_ADAPTER", "native")
    if choice not in {"native", "litellm"}:
        raise ValueError("AGENTHUB_MODEL_ADAPTER must be native or litellm")
    return choice


def warm_coach_sdk() -> None:
    if default_adapter() == "litellm":
        from packages.model_gateway.adapters.litellm.warmup import warm_coach_sdk as warm

        warm()
    else:
        from packages.model_gateway.adapters.openai_compatible.adapter import (
            NativeProviderAdapter,  # noqa: F401
        )


class ProviderRegistry:
    """Resolve only trusted profile settings. One adapter per type, never per secret."""

    def __init__(self) -> None:
        self.default = default_adapter()
        self._instances: dict[str, ModelProviderAdapter] = {}

    def name_for(self, profile: ResolvedModelProfile) -> str:
        return getattr(profile.capabilities, "gateway_adapter", None) or self.default

    def preflight(
        self,
        profile: ResolvedModelProfile,
        credential: ProviderCredential,
        request: ModelRequest,
        *,
        workspace_id: str,
        stream: bool,
    ) -> str:
        """Validate the effective route before acquiring a slot or reserving cost."""
        from packages.model_gateway.provider_policy import (
            effective_mode,
            resolve_options,
            validate_profile_policy,
        )

        if (
            credential.id != profile.provider_credential_id
            or credential.workspace_id != profile.workspace_id
            or str(profile.workspace_id) != str(workspace_id)
        ):
            raise ModelGatewayError(ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID)
        validate_profile_policy(profile, credential)
        options = resolve_options(profile, credential, request, stream=stream)
        try:
            self.resolve(profile)
        except ImportError:
            # Optional legacy dependencies may intentionally be absent.
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE) from None

        return effective_mode(options)

    def resolve(self, profile: ResolvedModelProfile) -> ModelProviderAdapter:
        name = self.name_for(profile)
        if name not in self._instances:
            if name == "native":
                from packages.model_gateway.adapters.openai_compatible.adapter import (
                    NativeProviderAdapter,
                )

                self._instances[name] = NativeProviderAdapter()
            elif name == "litellm":
                from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter

                self._instances[name] = LiteLLMProviderAdapter()
            else:
                raise ValueError("Unknown model adapter")
        return self._instances[name]

    async def complete(
        self, profile: ResolvedModelProfile, credential: ProviderCredential, request: ModelRequest
    ) -> ModelResponse:
        return await self.resolve(profile).complete(profile, credential, request)

    async def stream(
        self, profile: ResolvedModelProfile, credential: ProviderCredential, request: ModelRequest
    ) -> AsyncIterator[ModelStreamEvent]:
        async with aclosing(self.resolve(profile).stream(profile, credential, request)) as events:
            async for event in events:
                yield event

    async def health(self, profile: ResolvedModelProfile, credential: ProviderCredential) -> None:
        await self.resolve(profile).health(profile, credential)

    def prompt_cache_capability(
        self, profile: ResolvedModelProfile, credential: ProviderCredential
    ) -> PromptCacheCapability:
        return self.resolve(profile).prompt_cache_capability(profile, credential)
