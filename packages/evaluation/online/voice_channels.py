"""Read-only operational counts for an authorized workspace, never listening grades."""

from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, case, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentVersion
from packages.threads.coach_models import CoachBinding
from packages.voice.ledger import safe_metrics
from packages.voice.models import VoiceTurn


async def voice_channels(
    session: AsyncSession, *, workspace_id: UUID, start: datetime, end: datetime
) -> dict:
    """Count one ledger reservation per request in [start, end), as in voice_summary.

    Census of closed, linked turns. Dispatch is a lower bound on provider activity.
    Lost means an observed disconnect or
    uncertain settlement. A missing check is neither a failure nor a human vote.
    Caller owns workspace authorization and the database transaction.
    """
    if start.utcoffset() is None or end.utcoffset() is None or start >= end:
        raise ValueError("Expected an ordered timezone-aware window")
    turn, binding = VoiceTurn, CoachBinding
    linked = and_(
        binding.subject_id == turn.subject_id,
        binding.thread_id == turn.thread_id,
        AgentVersion.agent_id == binding.agent_id,
    )
    # The unique ledger key is (workspace, subject, request hash). Neither
    # version nor binding joins fan out, even after a request is replayed.
    stmt = (
        select(
            turn.status,
            linked,
            binding.revoked_at.is_not(None),
            case((and_(linked, binding.revoked_at.is_(None)), turn.metrics)),
        )
        .select_from(turn)
        .outerjoin(
            binding,
            and_(
                binding.workspace_id == turn.workspace_id,
                binding.conversation_id == turn.conversation_id,
            ),
        )
        .outerjoin(
            AgentVersion,
            and_(
                AgentVersion.workspace_id == turn.workspace_id,
                AgentVersion.id == turn.agent_version_id,
            ),
        )
        .where(
            turn.workspace_id == workspace_id,
            turn.created_at >= start.astimezone(UTC),
            turn.created_at < end.astimezone(UTC),
        )
    )
    counts = Counter()
    for status, bound, revoked, raw in await session.execute(
        stmt.execution_options(autoflush=False)
    ):
        counts["reservations"] += 1
        if not bound or revoked:
            counts["revoked" if revoked else "unlinked"] += 1
            continue
        if status == "RESERVED":
            counts["pending"] += 1
            continue
        counts["eligible"] += 1
        m = safe_metrics(raw) if isinstance(raw, dict) else {}
        reason = m.get("failure_code")
        if any(
            m.get(k) is True for k in ("expert_called", "classifier_called", "foreground_called")
        ) or (m.get("tts_started", 0) > 0 or "asr_final_ms" in m or m.get("output_bytes", 0) > 0):
            counts["provider_dispatch_observed"] += 1
        elif reason == "setup":
            counts["setup_aborted"] += 1
        else:
            counts["provider_dispatch_unknown"] += 1
        if "first_sound_ms" in m and m.get("output_bytes", 0) > 0:
            counts["playback_observed"] += 1
        if status == "UNKNOWN_OUTCOME" or reason == "disconnect":
            counts["lost"] += 1
        elif status == "FAILED":
            counts["failed"] += 1
        elif status == "CANCELLED":
            counts["cancelled"] += 1
        elif status == "SUCCEEDED":
            counts["succeeded"] += 1
            if m.get("interview_mode") == "project":
                result = m.get("project_probe_pass")
                kind = "project"
            elif m.get("interview_mode") != "interview" and m.get("reference_intent") == "tech":
                result = m.get("fact_pass")
                kind = "fact"
            else:
                continue
            if type(result) is bool:
                counts["judgeable"] += 1
                counts[kind + "_checked"] += 1
                counts[kind + "_passed"] += result
    # Provider activity is not dispatch to an online evaluator. The voice
    # ledger carries no evaluation sampler, ballot or simulated-voter event.
    fields = (
        "reservations",
        "unlinked",
        "revoked",
        "pending",
        "eligible",
        "lost",
        "failed",
        "succeeded",
        "cancelled",
        "judgeable",
        "project_checked",
        "fact_checked",
        "provider_dispatch_observed",
        "provider_dispatch_unknown",
        "setup_aborted",
        "playback_observed",
    )
    return {
        "channel": "voice",
        "basis": "terminal_voice_ledger_rules",
        **{key: counts[key] for key in fields},
        "project_passed": counts["project_passed"] if counts["project_checked"] else None,
        "fact_passed": counts["fact_passed"] if counts["fact_checked"] else None,
        "sampled": counts["eligible"],
        "dispatched": counts["provider_dispatch_observed"]
        or (None if counts["provider_dispatch_unknown"] else 0),
        "evaluation_sampled": None,
        "evaluation_dispatched": None,
        "human_labels": None,
        "simulated_labels": None,
    }
