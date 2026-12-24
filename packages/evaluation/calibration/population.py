"""Cross-batch isolation for new assigned calibration populations."""

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import JSON, Uuid, bindparam, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.families import normalized_identity

if TYPE_CHECKING:
    from packages.evaluation.calibration.reviews import CalibrationSet


# Old runs may have no family map. Join by the stored (possibly opaque) key,
# never by sample order. No answers, labels, references or actor data leave SQL.
_PG_ROWS = text("""
    SELECT s.item ->> 'split', s.item ->> 'prompt',
           coalesce(r.review_set -> 'families' ->> (s.item ->> 'key'),
                    s.item ->> 'family_id')
    FROM evaluation_judge_calibration_runs AS r
    CROSS JOIN LATERAL jsonb_array_elements(r.review_set -> 'samples') AS s(item)
    WHERE r.workspace_id = :workspace_id
""").bindparams(bindparam("workspace_id", type_=Uuid()))

# The SQLite MemorySession exposes scalars(), not stream(). Project the same
# three values as a single JSON array. Keys are data, never JSON path fragments.
_SQLITE_ROWS = (
    text("""
        SELECT json_array(json_extract(s.value, '$.split'), json_extract(s.value, '$.prompt'),
                          coalesce(f.value, json_extract(s.value, '$.family_id'))) AS projected
        FROM evaluation_judge_calibration_runs AS r
        JOIN json_each(r.review_set, '$.samples') AS s ON true
        LEFT JOIN json_each(r.review_set, '$.families') AS f
            ON f.key = json_extract(s.value, '$.key')
        WHERE r.workspace_id = :workspace_id
    """)
    .bindparams(bindparam("workspace_id", type_=Uuid()))
    .columns(projected=JSON)
)


def _identities(prompt: str, family: str | None):
    yield "prompt", normalized_identity(prompt)
    # Family IDs are workspace-wide, even when they look like row numbers.
    if family:
        yield "family", normalized_identity(family)


async def check_population(
    session: AsyncSession, workspace_id: UUID, payload: "CalibrationSet", *, lock: bool
) -> None:
    """Reject overlap involving HOLDOUT, regardless of prior status or scorer.

    The caller validates the batch and owns the transaction through insertion.
    Preview is advisory. Writers serialize even in an empty workspace.
    """
    incoming = {"DEV": set(), "HOLDOUT": set()}
    for row in payload.samples:
        incoming[row.split].update(_identities(row.prompt, row.family_id))
    forbidden = {
        "DEV": incoming["HOLDOUT"],
        "HOLDOUT": incoming["HOLDOUT"] | incoming["DEV"],
    }

    def check(split, prompt, family):
        if (
            split not in forbidden
            or not isinstance(prompt, str)
            or (family is not None and not isinstance(family, str))
            or not forbidden[split].isdisjoint(_identities(prompt, family))
        ):
            raise AgentHubError(
                "EVALUATION_CALIBRATION_INVALID",
                "Use an independent calibration population.",
                422,
            )

    if getattr(session, "db", session).get_bind().dialect.name == "sqlite":
        for row in await session.scalars(_SQLITE_ROWS.params(workspace_id=workspace_id)):
            check(*row)
        return

    if lock:
        key = func.hashtextextended(f"evaluation-calibration-population:{workspace_id}", 0)
        isolation = await session.scalar(
            select(func.current_setting("transaction_isolation"), func.pg_advisory_xact_lock(key))
        )
        # The scan must start a new snapshot after the previous writer commits.
        if isolation != "read committed":
            raise AgentHubError(
                "EVALUATION_CALIBRATION_CONFLICT",
                "Calibration creation requires a read committed transaction.",
                409,
            )

    rows = await session.stream(
        _PG_ROWS.params(workspace_id=workspace_id), execution_options={"yield_per": 256}
    )
    try:
        async for row in rows:
            check(*row)
    finally:
        await rows.close()
