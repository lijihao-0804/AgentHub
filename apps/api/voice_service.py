"""Composition and delivery guards for an internal Coach speech turn."""

import asyncio
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation

from fastapi import WebSocket

from apps.api.coach_privacy import check_private_input
from apps.api.voice_access import VoiceGrant, recheck_voice
from apps.api.voice_quota import VoiceQuota
from packages.core.errors.exceptions import AgentHubError
from packages.voice.contracts import ASR, EXPERT, FOREGROUND, TTS, VoiceError, VoiceProvider
from packages.voice.policy import normalize
from packages.voice.profile import FOREGROUND_TIER, RESERVATION, observed_cost, voice_profile_hash


def caps() -> tuple[Decimal, Decimal]:
    try:
        global_cap = Decimal(os.getenv("AGENTHUB_VOICE_DAILY_CNY", "5"))
        user_cap = Decimal(os.getenv("AGENTHUB_VOICE_SUBJECT_DAILY_CNY", "1"))
        if (
            global_cap.is_finite()
            and user_cap.is_finite()
            and RESERVATION <= user_cap <= global_cap <= 50
        ):
            return global_cap, user_cap
    except InvalidOperation:
        pass
    raise AgentHubError("VOICE_NOT_CONFIGURED", "Invalid speech budget.", 503)


def lifetime_cap() -> Decimal | None:
    """Explicit non-resetting limit for a metered installation."""
    raw = os.getenv("AGENTHUB_VOICE_TOTAL_CNY")
    if raw is None:
        return None
    try:
        value = Decimal(raw)
        if value.is_finite() and RESERVATION <= value <= Decimal(50):
            return value
    except InvalidOperation:
        pass
    raise AgentHubError("VOICE_NOT_CONFIGURED", "Invalid cumulative speech limit.", 503)


def get_provider(ws: WebSocket) -> VoiceProvider:
    # Injection is local to an ASGI app instance. No test-mode HTTP header or env switch.
    factory = getattr(ws.app.state, "voice_provider_factory", None)
    if factory is not None:
        return factory()
    if os.getenv("AGENTHUB_VOICE_PROFILE_HASH") != voice_profile_hash():
        raise AgentHubError("VOICE_NOT_CONFIGURED", "Voice profile unavailable.", 503)
    cached = getattr(ws.app.state, "voice_provider", None)
    if cached is None:
        from packages.voice.provider import AliyunVoiceProvider

        try:
            cached = AliyunVoiceProvider(
                os.environ["AGENTHUB_VOICE_HOST"], os.environ["AGENTHUB_VOICE_KEY"]
            )
        except (KeyError, ValueError, VoiceError):
            raise AgentHubError("VOICE_NOT_CONFIGURED", "Speech unavailable.", 503) from None
        ws.app.state.voice_provider = cached
    return cached


class AuthorizedProvider:
    """A new external dispatch requires live authority, even after ASR."""

    def __init__(
        self,
        provider: VoiceProvider,
        ws: WebSocket,
        grant: VoiceGrant,
        stop: asyncio.Event,
        closed: Callable[[], bool] | None = None,
        denied: asyncio.Event | None = None,
        *,
        synthesis_window: asyncio.Event | None = None,
        quota: VoiceQuota | None = None,
    ):
        self.provider = provider
        self.ws = ws
        self.grant = grant
        self.stop = stop
        self.closed = closed
        self.synthesis_window = synthesis_window
        self.denied = denied if denied is not None else asyncio.Event()
        self.quota = quota
        self.attempts = set()

    @asynccontextmanager
    async def dispatch(self, model, usage, *, purpose=None):
        # A voice turn has one ASR and TTS session, at most one classifier,
        # one foreground and one expert (including reasoning) dispatch.
        key = "classifier" if purpose == "classifier" else model
        amount = observed_cost(usage)
        if (
            key in self.attempts
            or amount is None
            or amount >= RESERVATION
            or usage.foreground_in > FOREGROUND_TIER
        ):
            raise VoiceError("voice_budget")
        self.attempts.add(key)
        if self.quota is None:
            await self.check()
            yield
        else:
            async with self.quota.dispatch(model, authorize=self.check):
                yield

    async def check(self):
        self.ensure_open()
        try:
            await recheck_voice(self.ws, self.grant)
        except Exception:
            # No concurrent dispatch may outlive a denial, even if its own
            # read uses a pre-revocation snapshot and completes later.
            self.denied.set()
            raise
        self.ensure_open()

    def ensure_open(self):
        if (
            self.denied.is_set()
            or self.stop.is_set()
            or (self.closed is not None and self.closed())
        ):
            raise VoiceError("revoked")

    async def recognize(self, frames, usage):
        async with self.dispatch(ASR, usage):
            return await self._recognize(frames, usage)

    async def _recognize(self, frames, usage):
        # Overlap a credential-free connection probe with the user's speech.
        # Neither ASR completion nor a cancelled turn may leave a background dial.
        warm = getattr(self.provider, "prewarm", None)
        if warm is None:
            heard = await self.provider.recognize(frames, usage)
        else:
            probe = asyncio.create_task(self._prepare_connections(warm))
            try:
                heard = await self.provider.recognize(frames, usage)
            finally:
                if not probe.done():
                    probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)
        self.ensure_open()
        check_private_input(heard, {})
        check_private_input(normalize(heard), {})
        return heard

    async def _prepare_connections(self, warm):
        # Renew only anonymous HEAD probes on long live recordings. The
        # provider deduplicates them across users. Never replay a POST.
        for attempt in range(5):
            if attempt:
                if self.synthesis_window is None:
                    return
                try:
                    async with asyncio.timeout(6):
                        await self.synthesis_window.wait()
                        return
                except TimeoutError:
                    pass
            self.ensure_open()
            if self.synthesis_window is not None and self.synthesis_window.is_set():
                return
            if not await warm(paired=True):
                return

    @asynccontextmanager
    async def speaker(self, usage):
        # A long recording should not consume a silent synthesizer session.
        # Overlap its handshake with the ASR final and the expert's first tokens.
        if self.synthesis_window is not None:
            await self.synthesis_window.wait()
        async with self.dispatch(TTS, usage):
            async with self._speaker(usage) as speak:
                yield speak

    @asynccontextmanager
    async def _speaker(self, usage):
        async with self.provider.speaker(usage) as speech:

            async def expose(text):
                check_private_input(text, {})
                await self.check()
                amount = observed_cost(usage)
                if amount is None or amount >= RESERVATION or usage.foreground_in > FOREGROUND_TIER:
                    raise VoiceError("voice_budget")
                async with _closing(speech(text)) as pcm:
                    async for data in pcm:
                        self.ensure_open()
                        yield data

            yield expose

    async def generate(self, messages, *, purpose, max_tokens, usage):
        model = FOREGROUND if purpose == "foreground" else EXPERT
        async with self.dispatch(model, usage, purpose=purpose):
            async with _closing(
                self.provider.generate(
                    messages, purpose=purpose, max_tokens=max_tokens, usage=usage
                )
            ) as stream:
                async for chunk in stream:
                    self.ensure_open()
                    yield chunk


@asynccontextmanager
async def _closing(iterator):
    try:
        yield iterator
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()
