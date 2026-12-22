"""One authorized, bounded PCM stream per connection. No replayable transcript."""

import asyncio
import json
from contextlib import suppress
from dataclasses import asdict
from time import perf_counter
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from apps.api.coach_privacy import check_private_input
from apps.api.voice_access import (
    VoiceGrant,
    authorize_voice,
    recheck_delivery,
    recheck_voice,
    watch_voice,
)
from apps.api.voice_interview import questions
from apps.api.voice_service import AuthorizedProvider, caps, get_provider, lifetime_cap
from packages.core.errors.exceptions import AgentHubError
from packages.core.workspace_rls import workspace_scope
from packages.evaluation.online.voice import project_check, reference_check
from packages.voice.brief import validate_brief
from packages.voice.coaching_signals import signals
from packages.voice.contracts import MAX_INPUT_BYTES, TurnStats, VoiceError
from packages.voice.interview_cards import lookup_interview
from packages.voice.ledger import VoiceLedger
from packages.voice.practice import report
from packages.voice.practice_turn import PracticeTurn
from packages.voice.profile import RESERVATION, estimate, voice_profile_hash
from packages.voice.public_cards import lookup
from packages.voice.runtime import run_turn

router = APIRouter(prefix="/api/v1/coach/conversations", tags=["coach"])

# ASR connects after ready. Allow eight seconds at the usual 20 ms cadence,
# bounded separately by PCM duration for large frames and count for tiny ones.
_ASR_QUEUE_FRAMES = 400
_ASR_QUEUE_BYTES = 16000 * 2 * 8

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
    cards = lookup_interview(text)
    if len(cards) < 2:
        topics = {card["id"].rsplit(".", 1)[-1] for card in cards}
        cards = [
            *cards,
            *(card for card in lookup(text) if card["id"].rsplit(".", 1)[-1] not in topics),
        ]
    return cards[:2]


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise VoiceError("protocol")
    return dict(pairs)


def _command(text):
    if not isinstance(text, str) or len(text) > 12000:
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
        self.transcript = ""
        self.delivery = {}
        self.played = asyncio.Event()
        self.terminal = False
        self.stats = TurnStats()
        self.exercise = PracticeTurn()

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
                brief = validate_brief(obj)
                check_private_input(brief.role, {"material": brief.material})
                self.exercise.consent(brief)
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
                if self.stop.is_set() or self.terminal:
                    raise VoiceError("revoked")
                if frame is None:
                    return
                self._drained_bytes += len(frame)
                yield frame

    async def emit(self, item):
        if self.stop.is_set():
            raise VoiceError("revoked")
        # Check the durable binding before *every* delivery. Re-resolve the
        # full privilege/snapshot at stream boundaries and on the idle timer.
        if (isinstance(item, bytes) and not self.output_size) or (
            isinstance(item, dict) and item["type"] == "transcript"
        ):
            await recheck_voice(self.ws, self.grant)
        else:
            await recheck_delivery(self.ws, self.grant)
        if self.stop.is_set():
            raise VoiceError("revoked")
        async with asyncio.timeout(4):
            if isinstance(item, bytes):
                if self.committed is None:
                    raise VoiceError("protocol")
                await self.ws.send_bytes(item)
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
                await self.ws.send_json(item)

    async def run(self, provider, previous):
        runner = asyncio.create_task(
            run_turn(
                provider=AuthorizedProvider(provider, self.ws, self.grant, self.stop),
                frames=self.frames(),
                emit=self.emit,
                stats=self.stats,
                lookup=interview_evidence,
                previous=previous,
                exercise=self.exercise,
            )
        )

        async def listen():
            try:
                return await self.receive()
            finally:
                # Latch terminal input in the reader itself. A queued cancel
                # can otherwise lose a scheduling turn to TTS or a new dispatch.
                self.terminal = True
                if not runner.done() and not runner.cancelling():
                    runner.cancel()

        read = asyncio.create_task(listen())
        revoked = asyncio.create_task(self.stop.wait())
        try:
            finished, _ = await asyncio.wait(
                (runner, read, revoked), return_when=asyncio.FIRST_COMPLETED
            )
            if self.stop.is_set():
                raise VoiceError("revoked")
            if read in finished or read.done():
                raise VoiceError(read.result())
            answer = runner.result()
            # Some short replies finish synthesis before the client has played its
            # first non-silent buffer. A missing optional report is not zero latency.
            if not self.played.is_set() and self.output_size:
                playback = asyncio.create_task(self.played.wait())
                try:
                    await asyncio.wait(
                        (read, revoked, playback),
                        timeout=0.18,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if self.stop.is_set():
                        raise VoiceError("revoked")
                    if read.done():
                        raise VoiceError(read.result())
                finally:
                    playback.cancel()
                    await asyncio.gather(playback, return_exceptions=True)
            # Keep listening through the final authorization round-trip. Once
            # this decision is made the settlement is durable and idempotent.
            await recheck_voice(self.ws, self.grant)
            if self.stop.is_set():
                raise VoiceError("revoked")
            if read.done():
                raise VoiceError(read.result())
            return answer
        finally:
            for job in (runner, read, revoked):
                if not job.done() and not job.cancelling():
                    job.cancel()
            await asyncio.gather(runner, read, revoked, return_exceptions=True)

    def receipt(self, reason, answer):
        stats = self.stats
        usage = stats.usage
        amount = (
            None
            if reason
            else estimate(usage, classifier=stats.classifier_called, expert=stats.expert_called)
        )
        counts = asdict(usage)
        counts.pop("complete")
        if not usage.reasoning_tokens:
            counts.pop("reasoning_tokens")
        metrics = {
            **counts,
            **stats.timings,
            **self.delivery,
            "input_bytes": self.input_size,
            "output_bytes": self.output_size,
            "elapsed_ms": round((perf_counter() - self.started) * 1000, 2),
            "intent": stats.intent,
            "interview_mode": stats.interview_mode,
            "classifier_called": stats.classifier_called,
            "expert_called": stats.expert_called,
            "reasoning_requested": stats.reasoning_requested,
            "introduction": stats.introduction,
            "tts_started": stats.tts_started,
            "tts_finished": stats.tts_finished,
            "script_matched": stats.script_matched,
            "evidence_count": stats.evidence_count,
            "fact_corrected": stats.fact_corrected,
            "usage_complete": amount is not None,
        }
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
                metrics.update(project_check(self.transcript, answer))
            elif stats.interview_mode != "interview" and not self.exercise.result:
                metrics.update(reference_check(self.transcript, answer))
        return metrics, amount


async def _serve(ws, grant, provider, ledger, turn_id):
    reason = "internal"
    failure_stage = None
    tts_wait = None
    answer = None
    async with watch_voice(ws, grant) as stop:
        media = Media(ws, grant, stop)
        history = questions(ws.app)
        panel, previous = history.begin(grant)
        media.exercise.prior = getattr(panel, "practice", None)
        if previous:
            media.exercise.previous = previous.question
        try:
            if stop.is_set():
                raise VoiceError("revoked")
            await ws.send_json({"type": "ready", "input_rate": 16000, "output_rate": 24000})
            async with asyncio.timeout(90):
                answer = await media.run(provider, previous)
            reason = None
        except WebSocketDisconnect:
            reason = "disconnect"
        except AgentHubError:
            reason = "forbidden"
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
            metrics, amount = media.receipt(reason, answer)
            if failure_stage is not None:
                metrics["failure_stage"] = failure_stage
                if tts_wait:
                    metrics["tts_wait"] = tts_wait
            status = (
                "SUCCEEDED"
                if not reason
                else ("CANCELLED" if reason in ("cancelled", "revoked", "disconnect") else "FAILED")
            )
            actual = await asyncio.shield(
                ledger.finish(turn_id, status=status, metrics=metrics, estimated_cny=amount)
            )
            if actual != status:
                reason = "revoked" if actual == "CANCELLED" else "unconfirmed"
        if reason == "disconnect":
            return
        if reason == "cancelled":
            await ws.send_json({"type": "cancelled"})
        elif reason or stop.is_set():
            await ws.send_json({"type": "error", "code": "VOICE_UNAVAILABLE"})
        else:
            await recheck_voice(ws, grant)
            if not stop.is_set():
                response = {"type": "done", "text": answer, "intent": media.stats.intent}
                state = media.exercise.result
                if state is not None:
                    response["practice"] = report(state)
                await ws.send_json(response)
                if not stop.is_set():
                    if state is not None:
                        history.finish_practice(grant.thread_id, panel, state)
                    else:
                        history.finish(grant.thread_id, panel, media.stats, answer)


@router.websocket("/{conversation_id}/voice")
async def voice(ws: WebSocket, conversation_id: UUID):
    accepted = False
    try:
        grant = await authorize_voice(ws, conversation_id)
        provider = get_provider(ws)
        global_cap, user_cap = caps()
        overall = lifetime_cap()
        factory = ws.app.state.db_session_factory
        ledger = VoiceLedger(factory)
        with workspace_scope(grant.access.context):
            turn_id = await ledger.reserve(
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
            )
            try:
                await ws.accept()
            except BaseException:
                # This code path precedes watch, ready, ASR and TTS setup.
                await asyncio.shield(ledger.abort_setup(turn_id))
                raise
            accepted = True
            await _serve(ws, grant, provider, ledger, turn_id)
    except Exception:
        # No provider, database, prompt or credential details in ASGI errors.
        if accepted:
            with suppress(Exception):
                await ws.send_json({"type": "error", "code": "VOICE_UNAVAILABLE"})
    finally:
        with suppress(Exception):
            await ws.close(code=1000 if accepted else 1008)
