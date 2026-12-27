"""Commit a reservation before media I/O. Only trusted server code may settle by ID.

Like https://docs.tigerbeetle.com/coding/two-phase-transfers/ we separate
reservation from finalization. Here expiry releases concurrency only: a lost
provider response is not proof that nothing was billed.
"""

import re
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.models import AgentVersion
from packages.core.errors.exceptions import AgentHubError
from packages.core.workspace_rls import checkpoint_workspace
from packages.threads.coach_models import CoachBinding
from packages.voice.models import VoiceDailyTotal, VoiceTurn

_LEASE = timedelta(minutes=5)
_UNIT = Decimal("0.0000000001")
_FINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN_OUTCOME"}
_FLAGS = {
    "panel_active",
    "unpriced_usage",
    "foreground_called",
    "foreground_used",
    "expert_called",
    "classifier_called",
    "reasoning_requested",
    "introduction",
    "script_matched",
    "usage_complete",
    "fact_pass",
    "fact_corrected",
    "recognition_review",
    "computed_check",
    "project_probe_pass",
    "coaching_relevant",
    "coaching_repeat",
    "coaching_depth",
    "coaching_practical",
    "practice_finished",
}
_COUNTS = {
    "evidence_count",
    "input_bytes",
    "output_bytes",
    "asr_seconds",
    "tts_characters",
    "expert_in",
    "expert_out",
    "foreground_in",
    "foreground_out",
    "reasoning_tokens",
    "tts_started",
    "tts_finished",
    "classifier_in",
    "classifier_out",
}
_CLIENT_TIMES = {"endpoint_ms": 10000, "first_sound_ms": 120000, "local_silence_ms": 5000}
RUNTIME_TIMES = frozenset(
    {
        "asr_final_ms",
        "routing_ms",
        "expert_first_token_ms",
        "foreground_first_token_ms",
        "foreground_ready_ms",
        "first_phrase_ms",
        "tts_begin_ms",
        "tts_first_audio_ms",
    }
)
_TIMES = RUNTIME_TIMES | {
    "server_audio_ms",
    "expert_audio_ms",
    "elapsed_ms",
}
_FAILURES = {
    "setup",
    "protocol",
    "upstream",
    "timeout",
    "forbidden",
    "disconnect",
    "revoked",
    "cancelled",
    "internal",
}
_TIMEOUT_STAGES = {"connect", "handshake", "asr", "generate", "tts", "close"}


def safe_metrics(raw: dict[str, Any]) -> dict[str, Any]:
    """Use the same closed projection on the durable and control-plane boundaries."""
    result = {}
    for key, value in raw.items():
        if type(key) is not str:
            continue
        if key in _FLAGS and type(value) is bool:
            result[key] = value
        elif key in _COUNTS and type(value) is int and 0 <= value < 2**63:
            result[key] = value
        elif key in _CLIENT_TIMES and type(value) is int and 0 <= value <= _CLIENT_TIMES[key]:
            result[key] = value
        elif key in _TIMES and type(value) in (float, int) and 0 <= value < 1e12:
            result[key] = value
        elif type(value) is str:
            if key in ("intent", "reference_intent") and value in ("tech", "control", "social"):
                result[key] = value
            elif key == "interview_mode" and value in ("project", "interview", "answer"):
                result[key] = value
            elif key == "tts_wait" and value in {
                "response",
                "first_audio",
                "committed",
                "more_audio",
                "receipt",
            }:
                result[key] = value
            elif key == "failure_code" and value in _FAILURES:
                result[key] = value
            elif key == "failure_stage" and value in _TIMEOUT_STAGES:
                result[key] = value
    if result.get("failure_code") != "timeout":
        result.pop("failure_stage", None)
    if result.get("failure_stage") != "tts":
        result.pop("tts_wait", None)
    return result


def _invalid() -> AgentHubError:
    return AgentHubError("VALIDATION_ERROR", "Invalid voice accounting parameters.", 422)


def _amount(value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or not 0 <= value < 10**14:
        raise _invalid()
    rounded = value.quantize(_UNIT, rounding=ROUND_CEILING)
    if rounded >= 10**14:
        raise _invalid()
    return rounded


async def _lock_subject(session: AsyncSession, workspace: UUID, subject: UUID) -> None:
    # Serialize one owner's expiry, duplicate detection and balance across days.
    # Never hold the shared day row while doing those checks.
    name = f"voice:{workspace}:{subject}"
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(name, 0))))


async def _lock_day(session: AsyncSession, day: date) -> VoiceDailyTotal:
    return (
        await session.scalars(
            select(VoiceDailyTotal).where(VoiceDailyTotal.budget_day == day).with_for_update()
        )
    ).one()


async def _lifetime(session: AsyncSession, day: date) -> Decimal:
    # Only admission with an installation-wide ceiling needs previous days.
    # Lock newest first (today already held), then sum the locked versions.
    # A prior-day settlement takes only its original day row.
    # Wait for any first insert just before midnight, also newest first.
    await session.execute(
        insert(VoiceDailyTotal)
        .values(budget_day=day - timedelta(days=1), charged_cny=0)
        .on_conflict_do_nothing()
    )
    days = (
        select(VoiceDailyTotal.charged_cny)
        .where(VoiceDailyTotal.budget_day <= day)
        .order_by(VoiceDailyTotal.budget_day.desc())
        .with_for_update()
        .subquery()
    )
    return await session.scalar(select(func.sum(days.c.charged_cny)))


def _unavailable() -> AgentHubError:
    return AgentHubError("VOICE_LEDGER_UNAVAILABLE", "Voice accounting unavailable.", 503)


class VoiceLedger:
    def __init__(self, factory: async_sessionmaker[AsyncSession]):
        self._factory = factory

    async def reserve(
        self,
        *,
        workspace_id: UUID,
        subject_id: UUID,
        conversation_id: UUID,
        thread_id: UUID,
        agent_version_id: UUID,
        request_key: str,
        profile_hash: str,
        cap_cny: Decimal,
        subject_cap_cny: Decimal,
        reserve_cny: Decimal,
        lifetime_cap_cny: Decimal | None = None,
        panel_turn: UUID | None = None,
    ) -> UUID:
        ids = (workspace_id, subject_id, conversation_id, thread_id, agent_version_id)
        if (workspace := checkpoint_workspace()) is not None and workspace != workspace_id:
            raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)
        if (
            not all(isinstance(v, UUID) and v.int for v in ids)
            or type(request_key) is not str
            or not re.fullmatch("[0-9a-f]{32}", request_key)
            or type(profile_hash) is not str
            or not re.fullmatch("[0-9a-f]{64}", profile_hash)
        ):
            raise _invalid()
        if any(_amount(v) != v or v <= 0 for v in (cap_cny, subject_cap_cny, reserve_cny)):
            raise _invalid()
        if lifetime_cap_cny is not None and (
            _amount(lifetime_cap_cny) != lifetime_cap_cny or lifetime_cap_cny <= 0
        ):
            raise _invalid()
        digest = sha256(request_key.encode("ascii")).hexdigest()
        turn_id = uuid4()
        owner = (VoiceTurn.workspace_id == workspace_id, VoiceTurn.subject_id == subject_id)
        try:
            async with self._factory.begin() as session:
                binding = await session.scalar(
                    select(CoachBinding.thread_id)
                    .join(
                        AgentVersion,
                        (AgentVersion.workspace_id == CoachBinding.workspace_id)
                        & (AgentVersion.agent_id == CoachBinding.agent_id),
                    )
                    .where(
                        CoachBinding.workspace_id == workspace_id,
                        CoachBinding.conversation_id == conversation_id,
                        CoachBinding.subject_id == subject_id,
                        CoachBinding.thread_id == thread_id,
                        CoachBinding.revoked_at.is_(None),
                        AgentVersion.id == agent_version_id,
                    )
                    .with_for_update(read=True, of=CoachBinding)
                )
                if binding is None:
                    raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)
                await _lock_subject(session, workspace_id, subject_id)
                now: datetime = (await session.scalar(select(func.clock_timestamp()))).astimezone(
                    UTC
                )
                day = now.date()
                active = (*owner, VoiceTurn.status == "RESERVED")
                await session.execute(
                    update(VoiceTurn)
                    .where(*active, VoiceTurn.expires_at <= now)
                    .values(status="UNKNOWN_OUTCOME", finished_at=now)
                )
                # Commit expiry even when the triggering request itself must be rejected.
                denial = None
                if await session.scalar(
                    select(VoiceTurn.id).where(*owner, VoiceTurn.request_key_hash == digest)
                ):
                    denial = AgentHubError(
                        "VOICE_DUPLICATE", "Voice request already reserved.", 409
                    )
                elif await session.scalar(select(VoiceTurn.id).where(*active)):
                    denial = AgentHubError("VOICE_BUSY", "Voice request in progress.", 409)
                elif (
                    await session.scalar(
                        select(func.sum(VoiceTurn.charged_cny)).where(
                            *owner, VoiceTurn.budget_day == day
                        )
                    )
                    or Decimal(0)
                ) + reserve_cny > subject_cap_cny:
                    denial = AgentHubError(
                        "VOICE_BUDGET_EXCEEDED", "Voice daily limit reached.", 429
                    )
                if denial is None:
                    # Continuity is deliberately ephemeral. A different process
                    # must not silently reopen an active panel without its state.
                    previous = (
                        await session.execute(
                            select(VoiceTurn.id, VoiceTurn.metrics["panel_active"].as_boolean())
                            .where(
                                *owner,
                                VoiceTurn.thread_id == thread_id,
                                VoiceTurn.conversation_id == conversation_id,
                                VoiceTurn.status == "SUCCEEDED",
                                VoiceTurn.finished_at > now - timedelta(seconds=180),
                            )
                            .order_by(VoiceTurn.finished_at.desc(), VoiceTurn.id.desc())
                            .limit(1)
                        )
                    ).one_or_none()
                    expected = previous[0] if previous and previous[1] else None
                    if expected != panel_turn:
                        denial = AgentHubError(
                            "VOICE_PANEL_UNAVAILABLE", "Reopen the voice panel.", 409
                        )
                if denial is None:
                    await session.execute(
                        insert(VoiceDailyTotal)
                        .values(budget_day=day, charged_cny=0)
                        .on_conflict_do_nothing()
                    )
                    total = await _lock_day(session, day)
                    now = (await session.scalar(select(func.clock_timestamp()))).astimezone(UTC)
                    if now.date() != day:
                        raise _unavailable()
                    if total.charged_cny + reserve_cny > cap_cny or (
                        lifetime_cap_cny is not None
                        and await _lifetime(session, day) > lifetime_cap_cny - reserve_cny
                    ):
                        denial = AgentHubError("VOICE_BUDGET_EXCEEDED", "Voice limit reached.", 429)
                    elif await session.scalar(
                        select(VoiceTurn.id)
                        .where(
                            VoiceTurn.workspace_id == workspace_id,
                            VoiceTurn.status == "UNKNOWN_OUTCOME",
                            VoiceTurn.metrics["unpriced_usage"].as_boolean().is_(True),
                        )
                        .limit(1)
                    ):
                        denial = _unavailable()
                if denial is None:
                    total.charged_cny += reserve_cny
                    session.add(
                        VoiceTurn(
                            id=turn_id,
                            workspace_id=workspace_id,
                            subject_id=subject_id,
                            conversation_id=conversation_id,
                            thread_id=thread_id,
                            agent_version_id=agent_version_id,
                            request_key_hash=digest,
                            profile_hash=profile_hash,
                            budget_day=day,
                            status="RESERVED",
                            reserved_cny=reserve_cny,
                            charged_cny=reserve_cny,
                            metrics={},
                            created_at=now,
                            expires_at=now + _LEASE,
                        )
                    )
            if denial is not None:
                raise denial
        except SQLAlchemyError:
            raise _unavailable() from None
        return turn_id

    async def finish(
        self, turn_id: UUID, *, status: str, metrics: dict[str, Any], estimated_cny: Decimal | None
    ) -> str:
        if (
            not isinstance(turn_id, UUID)
            or type(status) is not str
            or status not in _FINAL
            or type(metrics) is not dict
        ):
            raise _invalid()
        safe = safe_metrics(metrics)
        # Only abort_setup can attest that no provider dispatch was possible.
        if safe.get("failure_code") == "setup":
            safe["failure_code"] = "internal"
        estimate = None if estimated_cny is None else _amount(estimated_cny)
        # Legacy amount-only settlements supply an empty mapping. Once a caller
        # supplies telemetry, never infer completeness from partial counters.
        # Only abort_setup can attest to a zero-cost turn.
        complete = (
            estimate is not None
            and estimate > 0
            and (not metrics or safe.get("usage_complete") is True)
            and "failure_code" not in metrics
        )
        if not complete and "usage_complete" in safe:
            safe["usage_complete"] = False
        return await self._settle(turn_id, status, safe, estimate, complete=complete)

    async def abort_setup(self, turn_id: UUID) -> str:
        """Trusted pre-dispatch handshake failure only. Never call after provider I/O."""
        if not isinstance(turn_id, UUID):
            raise _invalid()
        return await self._settle(
            turn_id, "CANCELLED", {"failure_code": "setup"}, Decimal(0), setup=True
        )

    async def _settle(
        self,
        turn_id: UUID,
        status: str,
        safe: dict[str, Any],
        estimate: Decimal | None,
        *,
        complete: bool = False,
        setup: bool = False,
    ) -> str:
        try:
            async with self._factory.begin() as session:
                # Lock binding -> workspace subject -> original day -> turn,
                # never cache the status before a competing settlement has committed.
                scope = [VoiceTurn.id == turn_id]
                if (workspace := checkpoint_workspace()) is not None:
                    scope.append(VoiceTurn.workspace_id == workspace)
                key = (
                    await session.execute(
                        select(
                            VoiceTurn.workspace_id,
                            VoiceTurn.conversation_id,
                            VoiceTurn.budget_day,
                            VoiceTurn.subject_id,
                        ).where(*scope)
                    )
                ).one_or_none()
                if key is None:
                    raise AgentHubError("VOICE_NOT_FOUND", "Voice turn not found.", 404)
                binding = await session.get(
                    CoachBinding,
                    (key.workspace_id, key.conversation_id),
                    with_for_update={"read": True},
                )
                await _lock_subject(session, key.workspace_id, key.subject_id)
                total = await _lock_day(session, key.budget_day)
                turn = (
                    await session.scalars(select(VoiceTurn).where(*scope).with_for_update())
                ).one()
                if turn.status == "RESERVED":
                    now = await session.scalar(select(func.clock_timestamp()))
                elif (
                    not setup
                    and turn.status == "UNKNOWN_OUTCOME"
                    and turn.finished_at >= turn.expires_at
                    and turn.metrics == {}
                    and turn.estimated_cny is None
                    and (
                        safe.get("unpriced_usage")
                        or (estimate is not None and estimate > turn.charged_cny)
                    )
                ):
                    # Admission may have expired the hold before the first
                    # receipt. Only that empty placeholder accepts evidence.
                    # Keep its original finish time, day and UNKNOWN_OUTCOME.
                    now = turn.finished_at
                else:
                    return turn.status
                charge = max(turn.reserved_cny, turn.charged_cny, estimate or Decimal(0))
                if safe.get("unpriced_usage"):
                    status = "UNKNOWN_OUTCOME"
                    safe["usage_complete"] = False
                elif now >= turn.expires_at:
                    status = "UNKNOWN_OUTCOME"
                    if setup:
                        safe, estimate = {}, None
                elif setup:
                    charge = Decimal(0)
                elif (
                    binding is None
                    or binding.revoked_at is not None
                    or binding.thread_id != turn.thread_id
                    or binding.subject_id != turn.subject_id
                ):
                    status = "CANCELLED"
                    safe["failure_code"] = "revoked"
                    safe.pop("failure_stage", None)
                elif status == "SUCCEEDED" and estimate is not None and complete:
                    charge = estimate
                total.charged_cny += charge - turn.charged_cny
                turn.status = status
                turn.metrics = safe
                turn.finished_at = now
                turn.estimated_cny = estimate
                turn.charged_cny = charge
                return turn.status
        except SQLAlchemyError:
            raise _unavailable() from None
