"""One authorized, bounded PCM stream per connection. No replayable transcript."""

import asyncio
import json
import logging
import os
from contextlib import aclosing, suppress
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from time import perf_counter, time
from uuid import UUID

from anyio import CancelScope
from fastapi import APIRouter, Response, WebSocket, WebSocketDisconnect

from apps.api.coach_privacy import check_private_input
from apps.api.coach_revocation import DeliveryWindow
from apps.api.voice_access import (
    VoiceGrant,
    VoiceStop,
    authorize_voice,
    recheck_delivery,
    recheck_voice,
    watch_voice,
)
from apps.api.voice_grant import accepted_brief
from apps.api.voice_interview import InterviewQuestions, questions
from apps.api.voice_quota import VoiceQuota
from apps.api.voice_service import AuthorizedProvider, caps, get_provider, lifetime_cap
from packages.core.errors.exceptions import AgentHubError
from packages.core.workspace_rls import workspace_scope
from packages.evaluation.online.voice import project_check, reference_check
from packages.voice.coaching_signals import signals
from packages.voice.contracts import MAX_INPUT_BYTES, TurnStats, VoiceError
from packages.voice.grounding import lookup_verified
from packages.voice.ledger import RUNTIME_TIMES, VoiceLedger, safe_metrics
from packages.voice.practice import report
from packages.voice.practice_turn import PracticeTurn
from packages.voice.profile import (
    FOREGROUND_TIER,
    RESERVATION,
    estimate,
    observed_cost,
    voice_profile_hash,
)
from packages.voice.runtime import run_turn

router = APIRouter(prefix="/api/v1/coach/conversations", tags=["coach"])
_log = logging.getLogger(__name__)

# ASR connects after ready. Allow eight seconds at the usual 20 ms cadence,
# bounded separately by PCM duration for large frames and count for tiny ones.
_ASR_QUEUE_FRAMES = 400
_ASR_QUEUE_BYTES = 16000 * 2 * 8
_BLOCKED_SEND_POLL = 0.1

# Only exact provider boundary codes establish a stage. ASR and TTS can run
# concurrently, so neither the last timing nor a usage count identifies it.
_TIMEOUT_STAGES = {
    "voice_connect_timeout": "connect",
    "voice_handshake_timeout": "handshake",
    "voice_asr_timeout": "asr",
    "voice_generate_timeout": "generate",
    "voice_tts_timeout": "tts",
    "voice_close_timeout": "close",
}


def interview_evidence(text):
    return lookup_verified(text)


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise VoiceError("protocol")
    return dict(pairs)


def _command(text):
    if (
        not isinstance(text, str)
        or len(text) > 12_000
        or len(text.encode("utf-8", errors="surrogatepass")) > 16_384
    ):
        raise VoiceError("protocol")
    try:
        obj = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise VoiceError("protocol") from None
    if not isinstance(obj, dict) or (len(text) > 160 and obj.get("type") != "interview"):
        raise VoiceError("protocol")
    return obj


class Media:
    def __init__(self, ws: WebSocket, grant: VoiceGrant, stop: asyncio.Event):
        self.ws, self.grant, self.stop = ws, grant, stop
        self.queue = asyncio.Queue[bytes | None](maxsize=_ASR_QUEUE_FRAMES)
        self._drained_bytes = 0
        self.input_size = 0
        self.output_size = 0
        self.started = perf_counter()
        self.committed = None
        self.synthesis_window = asyncio.Event()
        self.transcript = ""
        self.delivery = {}
        self.played = asyncio.Event()
        self.denied = asyncio.Event()
        self._upload = DeliveryWindow()
        self._playback = DeliveryWindow()
        self.quota: VoiceQuota | None = None
        self.terminal = False
        self.reader = self.revoked = None
        self.stats = TurnStats()
        self.exercise = PracticeTurn()
        self.panel = None
        self.proof_expires: int | None = None
        self.proof_timer: asyncio.TimerHandle | None = None

    async def receive(self):
        while True:
            event = await self.ws.receive()
            if self.stop.is_set():
                raise VoiceError("revoked")
            if event["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            data = event.get("bytes")
            if data is not None:
                self.exercise.check_input()
                self.input_size += len(data)
                if (
                    self.committed
                    or not 0 < len(data) <= 3200
                    or len(data) % 2
                    or self.input_size > MAX_INPUT_BYTES
                    or self.input_size - self._drained_bytes > _ASR_QUEUE_BYTES
                ):
                    raise VoiceError("protocol")
                # A blocked ASR upload must not trap cancel behind an unbounded wait.
                try:
                    self.queue.put_nowait(data)
                except asyncio.QueueFull:
                    raise VoiceError("protocol") from None
                continue
            obj = _command(event.get("text"))
            if obj.get("type") == "interview":
                if self.input_size or self.committed:
                    raise VoiceError("protocol")
                # Site-only deployment switch. A supplied proof is always checked,
                # including while a previous relay version is still permitted.
                brief = accepted_brief(
                    obj,
                    self.grant,
                    required=os.getenv("AGENTHUB_VOICE_REQUIRE_SOURCE_PROOF", "1") != "0",
                )
                # Compare only verified scope, never the expiring signature. A new
                # repository, revision or signature downgrade requires a fresh panel.
                scope = obj["proof"].get("scope_digest", "") if "proof" in obj else None
                if self.exercise.prior is not None and self.panel.site_scope != scope:
                    raise VoiceError("protocol")
                self.exercise.consent(brief)
                if "proof" in obj:
                    # Wake a blocked send on expiry. The stop event is local to
                    # this socket, never shared with a newer consent.
                    self.proof_expires = obj["proof"]["expires_at"]
                    self.proof_timer = asyncio.get_running_loop().call_later(
                        max(0, self.proof_expires - time()), self.stop.set
                    )
                    self.check_input()
                if self.panel is not None:
                    self.panel.site_scope = scope
                continue
            if obj == {"type": "cancel"}:
                return "cancelled"
            if obj.get("type") == "commit" and not self.committed and self.input_size >= 3200:
                if obj.keys() - {"type", "endpoint_ms"}:
                    raise VoiceError("protocol")
                if "endpoint_ms" in obj:
                    elapsed = obj["endpoint_ms"]
                    if type(elapsed) is not int or not 0 <= elapsed <= 10000:
                        raise VoiceError("protocol")
                try:
                    self.queue.put_nowait(None)
                except asyncio.QueueFull:
                    raise VoiceError("protocol") from None
                self.committed = perf_counter()
                self.synthesis_window.set()
                # Keep client observations only for accepted commits.
                if "endpoint_ms" in obj:
                    self.delivery["endpoint_ms"] = obj["endpoint_ms"]
                continue
            if self.output_size:
                for kind, key, limit in (
                    ("playback", "first_sound_ms", 120000),
                    ("mute", "local_silence_ms", 5000),
                ):
                    if (
                        obj.get("type") == kind
                        and set(obj) == {"type", key}
                        and key not in self.delivery
                        and type(obj[key]) is int
                        and 0 <= obj[key] <= limit
                    ):
                        self.delivery[key] = obj[key]
                        if kind == "playback":
                            self.played.set()
                        break
                else:
                    raise VoiceError("protocol")
                continue
            raise VoiceError("protocol")

    async def frames(self):
        async with asyncio.timeout(40):
            while True:
                frame = await self.queue.get()
                # EOF itself authorizes the ASR commit. Guard it like PCM.
                if self.closed():
                    raise VoiceError("revoked")
                if frame is None:
                    return
                self._drained_bytes += len(frame)
                yield frame

    async def _authorized_frames(self):
        # The queue can outlive a remote DELETE. Check at the provider pull,
        # including the separate pull which authorizes the ASR commit.
        async with aclosing(self.frames()) as source:
            while True:
                frame = await anext(source, None)
                try:
                    if frame is None or not isinstance(self.stop, VoiceStop):
                        await recheck_voice(self.ws, self.grant, True)
                    else:
                        await self._pcm_check(self._upload, upload=True)
                except Exception:
                    self.denied.set()
                    raise
                self.check_input()
                if frame is None:
                    return
                yield frame

    async def _pcm_check(self, window: DeliveryWindow, *, upload: bool = False):
        async def check():
            if upload:
                await recheck_voice(self.ws, self.grant, True)
            else:
                await recheck_delivery(self.ws, self.grant)

        # Only the subscribed socket may reuse a verdict. Authorization for
        # standalone delivery, dispatch, ASR commit and final text stays fresh.
        self.check_input()
        if not await window.verify(check, self.denied, continuous=True):
            raise AgentHubError("FORBIDDEN", "Speech delivery denied.", 403)
        self.check_input()

    def closed(self):
        # Also cover a forward wall clock adjustment before the scheduled callback.
        if self.panel is not None and self.panel.timer.cancelled():
            self.stop.set()
        if self.proof_expires is not None and time() >= self.proof_expires:
            self.stop.set()
        return self.terminal or self.stop.is_set() or self.denied.is_set()

    async def _listen(self):
        try:
            return await self.receive()
        finally:
            # Latch before yielding to any buffered model, PCM or dispatch work.
            self.terminal = True

    async def aclose(self):
        if self.proof_timer is not None:
            self.proof_timer.cancel()
        self.terminal = True
        if self.panel is not None:
            self.panel.running = None
        if self.panel is not None and (self.stop.is_set() or self.denied.is_set()):
            history = getattr(getattr(self.ws.app, "state", None), "voice_questions", None)
            if history is not None:
                history.discard_if_current(self.grant.thread_id, self.panel)
        tasks = [task for task in (self.reader, self.revoked) if task is not None]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def check_input(self):
        if self.reader is not None and self.reader.done():
            raise VoiceError(self.reader.result())
        if self.closed():
            raise VoiceError("revoked")

    async def guarded(self, operation):
        # One reader spans ready, generation, settlement and final delivery.
        # Only interrupt cancellable work. Ledger settlement is never raced.
        job = asyncio.create_task(operation)
        if self.reader is None:
            self.reader = asyncio.create_task(self._listen())
            self.revoked = asyncio.create_task(self.stop.wait())
        try:
            await asyncio.wait(
                (job, self.reader, self.revoked), return_when=asyncio.FIRST_COMPLETED
            )
            if self.denied.is_set():
                raise AgentHubError("FORBIDDEN", "Speech delivery denied.", 403)
            self.check_input()
            return job.result()
        finally:
            if not job.done():
                self.terminal = True
                if not job.cancelling():
                    job.cancel()
                await asyncio.gather(job, return_exceptions=True)
            elif not job.cancelled():
                # Observe a simultaneous failure even when the reader won.
                job.exception()

    async def _send(self, item):
        """Cancel a stalled ASGI handoff on remote denial. Never retry a send."""

        loop = asyncio.get_running_loop()
        watcher = None

        async def monitor():
            try:
                while not self.closed():
                    await recheck_delivery(self.ws, self.grant)
                    await asyncio.sleep(_BLOCKED_SEND_POLL)
            except Exception:
                self.denied.set()
                if not deadline.expired():
                    deadline.reschedule(loop.time())

        def watch_stall():
            nonlocal watcher
            watcher = asyncio.create_task(monitor())

        # The normal path has no extra task, DB read or scheduling gap between
        # the authorization decision and entering the transport.
        try:
            async with asyncio.timeout(4) as deadline:
                timer = loop.call_later(_BLOCKED_SEND_POLL, watch_stall)
                try:
                    self.check_input()
                    with CancelScope() as handoff:
                        if isinstance(self.stop, VoiceStop):
                            self.stop.sends.add(handoff)
                        try:
                            if isinstance(item, bytes):
                                await self.ws.send_bytes(item)
                            else:
                                await self.ws.send_json(item)
                        finally:
                            if isinstance(self.stop, VoiceStop):
                                self.stop.sends.discard(handoff)
                finally:
                    timer.cancel()
                    if watcher is not None:
                        watcher.cancel()
                        await asyncio.gather(watcher, return_exceptions=True)
        except TimeoutError:
            if self.denied.is_set():
                raise AgentHubError("FORBIDDEN", "Speech delivery denied.", 403) from None
            raise
        self.check_input()

    async def emit(self, item):
        if self.closed():
            raise VoiceError("revoked")
        # Re-resolve privilege/snapshot at stream boundaries and on the idle timer.
        try:
            if (isinstance(item, bytes) and not self.output_size) or (
                isinstance(item, dict) and item["type"] == "transcript"
            ):
                await recheck_voice(self.ws, self.grant)
            elif isinstance(item, bytes) and isinstance(self.stop, VoiceStop):
                await self._pcm_check(self._playback)
            else:
                await recheck_delivery(self.ws, self.grant)
        except Exception:
            self.denied.set()
            raise
        if self.closed():
            raise VoiceError("revoked")
        if isinstance(item, bytes):
            if self.committed is None:
                raise VoiceError("protocol")
            await self._send(item)
            self.output_size += len(item)
            if self.stats.introduction and self.stats.tts_finished:
                self.delivery.setdefault(
                    "expert_audio_ms", round(1000 * (perf_counter() - self.committed), 2)
                )
            self.delivery.setdefault(
                "server_audio_ms", round(1000 * (perf_counter() - self.committed), 2)
            )
        else:
            check_private_input(item["text"], {})
            if item["type"] == "transcript":
                self.transcript = item["text"]
            await self._send(item)

    async def run(self, provider, previous):
        self.check_input()
        async with asyncio.timeout(4):
            await self.guarded(
                self.ws.send_json({"type": "ready", "input_rate": 16000, "output_rate": 24000})
            )
        self.check_input()
        return await self.guarded(self._produce(provider, previous))

    async def _produce(self, provider, previous):
        self.check_input()
        answer = await run_turn(
            provider=AuthorizedProvider(
                provider,
                self.ws,
                self.grant,
                self.stop,
                self.closed,
                self.denied,
                synthesis_window=self.synthesis_window,
                quota=self.quota,
            ),
            frames=self._authorized_frames(),
            emit=self.emit,
            stats=self.stats,
            lookup=interview_evidence,
            previous=previous,
            exercise=self.exercise,
        )
        if not self.played.is_set() and self.output_size:
            # A missing optional report is not zero latency.
            with suppress(TimeoutError):
                async with asyncio.timeout(0.18):
                    await self.played.wait()
        self.check_input()
        await recheck_voice(self.ws, self.grant)
        self.check_input()
        return answer

    async def deliver_done(self, answer):
        self.check_input()
        response = {"type": "done", "text": answer, "intent": self.stats.intent}
        state = self.exercise.result
        if state is not None:
            response["practice"] = report(state)
        try:
            await recheck_voice(self.ws, self.grant)
        except Exception:
            self.denied.set()
            raise
        self.check_input()
        await self._send(response)

    def receipt(self, reason, answer):
        stats = self.stats
        usage = stats.usage
        amount = (
            None
            if reason
            else estimate(
                usage,
                classifier=stats.classifier_called,
                expert=stats.expert_called,
                foreground=stats.foreground_called,
            )
        )
        counts = asdict(usage)
        counts.pop("complete")
        if not usage.reasoning_tokens:
            counts.pop("reasoning_tokens")
        metrics = {
            **counts,
            # Playback and delivered audio are transport observations only.
            **{k: v for k, v in stats.timings.items() if k in RUNTIME_TIMES},
            **self.delivery,
            "input_bytes": self.input_size,
            "output_bytes": self.output_size,
            "elapsed_ms": round((perf_counter() - self.started) * 1000, 2),
            "intent": stats.intent,
            "interview_mode": stats.interview_mode,
            "classifier_called": stats.classifier_called,
            "expert_called": stats.expert_called,
            "foreground_called": stats.foreground_called,
            "foreground_used": stats.foreground_used,
            "reasoning_requested": stats.reasoning_requested,
            "introduction": stats.introduction,
            "tts_started": stats.tts_started,
            "tts_finished": stats.tts_finished,
            "script_matched": stats.script_matched,
            "evidence_count": stats.evidence_count,
            "recognition_review": stats.recognition_review,
            "computed_check": stats.computed_check,
            "fact_corrected": stats.fact_corrected,
            "usage_complete": amount is not None,
        }
        if usage.foreground_in > FOREGROUND_TIER:
            metrics["unpriced_usage"] = True
        if amount is None:
            # Lost tails and cancelled deliveries may still contain more
            # observed billable usage than the original reservation.
            floor = observed_cost(usage)
            if floor is not None and floor > RESERVATION:
                amount = floor
        if reason != "cancelled":
            # An unsolicited mute report on a successful turn is not a barge-in.
            metrics.pop("local_silence_ms", None)
        if reason:
            metrics["failure_code"] = reason
        elif answer and self.transcript:
            if self.exercise.result is not None:
                metrics["practice_finished"] = self.exercise.result.finished
            if stats.interview_mode in ("interview", "project"):
                metrics.update(
                    signals(
                        self.transcript,
                        answer,
                        previous=self.exercise.previous,
                        material=(
                            self.exercise.state.brief.material
                            if self.exercise.state and self.exercise.result.use_material
                            else ""
                        ),
                    )
                )
            if stats.interview_mode == "project":
                before, after = self.exercise.state, self.exercise.result
                # ASR may contain only the start command. Grade against the consented
                # focus, never the entire panel or an earlier turn's material.
                focus = None
                if (
                    before
                    and after
                    and before.round == 0
                    and after.round == 1
                    and before.use_material
                    and after.use_material
                    and before.brief.sources
                    and not after.finished
                ):
                    focus = before.brief.sources[0].fact
                metrics.update(project_check(self.transcript, answer, opening_fact=focus))
            elif stats.interview_mode != "interview" and not self.exercise.result:
                metrics.update(reference_check(self.transcript, answer))
        return safe_metrics(metrics), amount


@dataclass
class _Reservation:
    """Recover exactly this ledger entry, never replay external work."""

    settled: bool = False
    amount: Decimal | None = None
    unpriced: bool = False
    quota: VoiceQuota | None = None

    async def recover(self, ledger, turn_id):
        if self.settled:
            return
        try:
            if self.quota is not None and self.quota.dispatched:
                await ledger.finish(
                    turn_id,
                    status="UNKNOWN_OUTCOME",
                    metrics={
                        "failure_code": "internal",
                        "usage_complete": False,
                        "unpriced_usage": self.unpriced,
                    },
                    estimated_cny=self.amount,
                )
            else:
                await ledger.abort_setup(turn_id)
        except Exception:
            # Do not leak database exception strings or provider data.
            _log.error("Voice accounting requires reconciliation for turn %s", turn_id)


async def _serve(ws, grant, provider, ledger, turn_id, reservation=None):
    reservation = reservation or _Reservation()
    reason = "internal"
    failure_stage = None
    tts_wait = None
    answer = None
    async with watch_voice(ws, grant) as stop, aclosing(Media(ws, grant, stop)) as media:
        media.quota = reservation.quota
        history = questions(ws.app)
        panel, previous = history.begin(grant)
        media.panel = panel
        panel.running = stop
        media.exercise.prior = getattr(panel, "practice", None)
        if media.exercise.prior is not None and media.exercise.prior.partial is not None:
            # A fragment is offered to exactly one subsequent submission.
            # Cancellation, disconnect or failed consent cannot resurrect it.
            # An explicitly repeated pause re-arms it only after done.
            panel.practice = replace(media.exercise.prior, partial=None)
        if previous:
            media.exercise.previous = previous.question
        try:
            if stop.is_set():
                raise VoiceError("revoked")
            async with asyncio.timeout(90):
                answer = await media.run(provider, previous)
            reason = None
        except WebSocketDisconnect:
            reason = "disconnect"
        except AgentHubError:
            reason = "forbidden"
            media.denied.set()
        except TimeoutError:
            reason = "timeout"
        except VoiceError as e:
            code = e.code if type(e.code) is str else None
            failure_stage = _TIMEOUT_STAGES.get(code)
            if failure_stage == "tts":
                tts_wait = e.tts_wait
            if failure_stage is not None:
                reason = "timeout"
            else:
                reason = code if code in ("protocol", "revoked", "cancelled") else "upstream"
        finally:
            reservation.amount = observed_cost(media.stats.usage)
            reservation.unpriced = media.stats.usage.foreground_in > FOREGROUND_TIER
            metrics, amount = media.receipt(reason, answer)
            if not reason and (
                (media.exercise.result is not None and not media.exercise.result.finished)
                or (
                    media.exercise.result is None
                    and answer
                    and InterviewQuestions.next_cue(media.stats, answer) is not None
                )
            ):
                metrics["panel_active"] = True
            if failure_stage is not None:
                metrics["failure_stage"] = failure_stage
                if tts_wait:
                    metrics["tts_wait"] = tts_wait
            status = (
                "SUCCEEDED"
                if not reason
                else ("CANCELLED" if reason in ("cancelled", "revoked", "disconnect") else "FAILED")
            )
            # Both producer tasks have drained. A refused admission can release
            # the turn only if neither adapter crossed its handoff boundary.
            refused = (
                media.quota is not None and media.quota.attempted and not media.quota.dispatched
            )
            settlement = asyncio.create_task(
                ledger.abort_setup(turn_id)
                if refused
                else ledger.finish(turn_id, status=status, metrics=metrics, estimated_cny=amount)
            )
            try:
                actual = await asyncio.shield(settlement)
                reservation.settled = True
            except asyncio.CancelledError:
                # Retain ownership of this single write across ASGI cancellation.
                with CancelScope(shield=True):
                    await asyncio.gather(settlement, return_exceptions=True)
                    reservation.settled = (
                        not settlement.cancelled() and settlement.exception() is None
                    )
                raise
            if actual != status:
                reason = "revoked" if actual == "CANCELLED" else "unconfirmed"
                if reason == "revoked":
                    media.denied.set()
        # A late cancel suppresses delivery and continuity only. Never reopen
        # the settled turn, refund it, or start a second settlement.
        if reason == "disconnect":
            return
        try:
            if not reason:
                await media.guarded(media.deliver_done(answer))
                media.check_input()
                panel.delivered_turn = turn_id
                state = media.exercise.result
                if state is not None:
                    history.finish_practice(grant.thread_id, panel, state)
                else:
                    history.finish(grant.thread_id, panel, media.stats, answer)
                return
            if media.reader is not None and media.reader.done():
                media.check_input()
        except WebSocketDisconnect:
            return
        except VoiceError as exc:
            reason = exc.code
        await _notice(ws, reason)


async def _notice(ws, reason):
    with suppress(Exception):
        async with asyncio.timeout(4):
            if reason == "cancelled":
                await ws.send_json({"type": "cancelled"})
            else:
                await ws.send_json({"type": "error", "code": "VOICE_UNAVAILABLE"})


async def _reserve(ledger: VoiceLedger, **values) -> UUID:
    # If ASGI is cancelled at commit, wait for the reservation result so a
    # successful insert can be released before any possible provider dispatch.
    pending = asyncio.create_task(ledger.reserve(**values))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            await asyncio.gather(pending, return_exceptions=True)
            if not pending.cancelled() and pending.exception() is None:
                await _Reservation().recover(ledger, pending.result())
        raise


@router.websocket("/{conversation_id}/voice")
async def voice(ws: WebSocket, conversation_id: UUID):
    accepted = False
    try:
        if getattr(ws.app.state, "dedicated_coach", False) is not True:
            raise AgentHubError("COACH_NOT_CONFIGURED", "Voice is unavailable.", 503)
        grant = await authorize_voice(ws, conversation_id)
        quota = VoiceQuota(ws.app.state, grant.access.context)
        provider = get_provider(ws)
        global_cap, user_cap = caps()
        overall = lifetime_cap()
        factory = ws.app.state.db_session_factory
        ledger = VoiceLedger(factory)
        with workspace_scope(grant.access.context):
            try:
                turn_id = await _reserve(
                    ledger,
                    workspace_id=UUID(grant.access.context.workspace_id),
                    subject_id=grant.access.subject_id,
                    conversation_id=conversation_id,
                    thread_id=grant.thread_id,
                    agent_version_id=grant.agent_version_id,
                    request_key=grant.request_key,
                    profile_hash=voice_profile_hash(),
                    cap_cny=global_cap,
                    subject_cap_cny=user_cap,
                    lifetime_cap_cny=overall,
                    reserve_cny=RESERVATION,
                    panel_turn=questions(ws.app).delivered_turn(grant.thread_id),
                )
            except AgentHubError as exc:
                # Only the authenticated site may distinguish exhausted admission
                # from an invalid grant. Never expose which limit or the balance.
                if (
                    exc.code == "VOICE_BUDGET_EXCEEDED"
                    and exc.status_code == 429
                    and "websocket.http.response" in ws.scope.get("extensions", {})
                ):
                    await ws.send_denial_response(
                        Response(status_code=429, headers={"Cache-Control": "no-store"})
                    )
                    return
                raise
            reservation = _Reservation(quota=quota)
            try:
                async with quota.execution(turn_id):
                    await ws.accept()
                    accepted = True
                    await _serve(ws, grant, provider, ledger, turn_id, reservation)
            finally:
                if not reservation.settled:
                    with CancelScope(shield=True):
                        await asyncio.shield(reservation.recover(ledger, turn_id))
    except Exception as exc:
        # No provider, database, prompt or credential details in ASGI errors.
        if (
            not isinstance(exc, (AgentHubError, WebSocketDisconnect))
            or accepted
            or (isinstance(exc, AgentHubError) and exc.status_code >= 500)
        ):
            _log.warning("Voice transport closed (%s)", type(exc).__name__)
        if accepted:
            await _notice(ws, "internal")
    finally:
        with suppress(Exception):
            async with asyncio.timeout(4):
                await ws.close(code=1000 if accepted else 1008)
