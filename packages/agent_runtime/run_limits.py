"""Versioned Run limits shared by initial invocation and checkpoint resume."""

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, AgentVersion


def remaining_wall_seconds(started: datetime, limit: int, now: datetime) -> float:
    # SQLite test sessions may return naive UTC for a timezone-aware column.
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return max(0.0, limit - max(0.0, (now - started).total_seconds()))


async def wall_budget(session, run: AgentRun) -> float | None:
    # The checkpoint command on resume carries no initial state. Always use
    # the immutable version bound to the Run, never caller-supplied limits.
    value = await session.scalar(
        select(AgentVersion.resolved_spec["runtime"]["max_wall_seconds"]).where(
            AgentVersion.workspace_id == run.workspace_id,
            AgentVersion.id == run.agent_version_id,
        )
    )
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= 86400:
        raise ValueError("invalid published wall limit")
    return remaining_wall_seconds(run.started_at, value, datetime.now(UTC))


def repeating_rounds(history: Sequence[str], repetitions: int) -> bool:
    """Detect a repeated suffix of one to four rounds, including A/B loops."""
    for width in range(1, min(4, len(history) // repetitions) + 1):
        suffix = list(history[-width:])
        if list(history[-width * repetitions :]) == suffix * repetitions:
            return True
    return False
