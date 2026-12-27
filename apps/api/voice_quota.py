"""Apply the shared workspace meters to the dedicated speech adapter.

The operator must attest one stream bound per model, provider "aliyun-voice",
basis_identity "voice:<voice_profile_hash>", mode provider_default, CNY.
The four profile IDs are separate and share one voice credential ID. ASR and
TTS are metered per realtime session, including all segments. No conversation
content, service credential or fabricated AgentRun enters the gateway.
"""

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from decimal import Decimal
from uuid import UUID

from packages.core.http.quota import QuotaError
from packages.model_gateway.contracts import ModelCapabilities, ModelRequest
from packages.model_gateway.model_admission import DispatchState
from packages.model_gateway.profile_resolution import ResolvedModelProfile
from packages.model_gateway.quota import WorkspaceQuotas
from packages.voice.contracts import ASR, EXPERT, FOREGROUND, MAX_SPEECH_CHARS, TTS
from packages.voice.profile import MAX_GENERATION_TOKENS, MAX_PROMPT_BYTES, voice_profile_hash


class VoiceQuota:
    def __init__(self, state, context):
        # A turn can overlap ASR and TTS. Only the per-attempt state below
        # is refundable; a single handoff consumes the turn reservation.
        self.attempted = False
        self.dispatched = False
        self.quotas = getattr(state, "workspace_model_quota", None)
        self.context = context
        policies = getattr(getattr(state, "settings", None), "workspace_quotas", None)
        if policies is None and self.quotas is None:
            return
        if policies is None or not isinstance(self.quotas, WorkspaceQuotas):
            raise QuotaError()
        workspace = UUID(context.workspace_id)
        org = UUID(context.organization.organization_id)
        self.quotas.runs(context)  # Check ownership and lifespan before reserving any CNY.
        bounds = [
            b
            for p in policies
            if p.workspace_id == workspace and p.organization_id == org and p.currency == "CNY"
            for b in p.bounds
            if b.provider == "aliyun-voice"
            and b.operation == "stream"
            and b.request_mode == "provider_default"
            and b.basis_identity == "voice:" + voice_profile_hash()
        ]
        output = {ASR: 1, TTS: MAX_SPEECH_CHARS, EXPERT: MAX_GENERATION_TOKENS, FOREGROUND: 80}
        if (
            len(bounds) != len(output)
            or {b.model for b in bounds} != output.keys()
            or len({b.credential_id for b in bounds}) != 1
            or len({b.profile_id for b in bounds}) != len(output)
        ):
            raise QuotaError()
        self.profiles = {}
        for bound in bounds:
            generation = bound.model in (EXPERT, FOREGROUND)
            if (
                bound.max_tokens < output[bound.model]
                or bound.timeout_seconds < 90
                or (generation and bound.temperature != Decimal("0.1"))
                or (generation and bound.max_context_tokens < MAX_PROMPT_BYTES + bound.max_tokens)
            ):
                raise QuotaError()
            self.profiles[bound.model] = ResolvedModelProfile(
                id=bound.profile_id,
                workspace_id=workspace,
                provider_credential_id=bound.credential_id,
                model=bound.model,
                temperature=bound.temperature,
                max_tokens=bound.max_tokens,
                timeout_seconds=bound.timeout_seconds,
                fallback_profile_id=None,
                capabilities=ModelCapabilities(
                    streaming=True, max_context_tokens=bound.max_context_tokens
                ),
            )

    def execution(self, turn_id):
        if self.quotas is None:
            return nullcontext()
        return self.quotas.execution(self.context, turn_id)

    @asynccontextmanager
    async def dispatch(self, model, *, authorize: Callable[[], Awaitable[None]] | None = None):
        self.attempted = True
        attempt = DispatchState()
        admission = (
            self.quotas.reserve(
                self.context,
                self.profiles[model],
                ModelRequest(messages=()),
                "aliyun-voice",
                "stream",
                dispatch=attempt,
            )
            if self.quotas is not None
            else nullcontext()
        )
        async with admission as lease:
            if authorize is not None:
                await authorize()
            if lease is not None:
                lease.check()
            # No suspension between the final gate and entering the adapter.
            attempt.started = self.dispatched = True
            yield
            if lease is not None:
                lease.check()
