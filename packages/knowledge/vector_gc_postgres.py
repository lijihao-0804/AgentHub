"""Postgres is authoritative. Only identifiers and counts leave the database."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from packages.knowledge.vector_gc import VectorIdentity

# These stores contain nested JSON, including legacy/experiment-specific shapes.
# Match identifiers anywhere in the row. False positives retain extra vectors.
_HISTORY = (
    "agent_versions",
    "agent_runs",
    "run_steps",
    "agent_run_events",
    "wiki_pages",
    "wiki_extractions",
    "wiki_source_revocations",
    "evaluation_dataset_items",
    "evaluation_experiments",
    "evaluation_experiment_variants",
    "evaluation_experiment_runs",
    "evaluation_experiment_case_results",
    "evaluation_interactive_episodes",
    "evaluation_interactive_episode_turns",
    "evaluation_metric_results",
    "evaluation_metric_snapshots",
    "evaluation_experiment_comparisons",
    "evaluation_ablation_results",
    "evaluation_online_samples",
    "evaluation_scoring_runs",
    "evaluation_evidence_records",
    "evaluation_evidence_assessments",
)
_FENCED = (
    "workspaces",
    "knowledge_bases",
    "documents",
    "document_revisions",
    "document_chunks",
    "ingestion_jobs",
    "knowledge_snapshots",
    "knowledge_snapshot_items",
    *_HISTORY,
)


async def preview_points(
    session: AsyncSession, workspace: UUID, points: tuple[VectorIdentity, ...]
) -> tuple[VectorIdentity, ...] | None:
    if not points:
        return ()
    # The preview precedes the NOWAIT fence, including on approved runs.
    # Avoid queuing behind DDL while preserving the normal scan time budget.
    await session.execute(text("SET LOCAL lock_timeout = '500ms'"))
    try:
        return await eligible_points(session, workspace, points)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        await session.rollback()
        return None


async def fence_writers(session: AsyncSession) -> bool:
    # A row lock cannot protect absent parents or new JSON references. Existing
    # writers win. Never wait behind them or use a pre-lock transaction snapshot.
    if await session.scalar(text("SHOW transaction_isolation")) != "read committed":
        raise RuntimeError("Vector GC requires READ COMMITTED")
    await session.execute(text("SET LOCAL statement_timeout = '2s'"))
    try:
        await session.execute(
            text("LOCK TABLE " + ", ".join(_FENCED) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        await session.rollback()
        return False
    return True


_HISTORY_SQL = " UNION ALL ".join(
    f"SELECT lower(to_jsonb(h)::text) AS body FROM {table} h WHERE h.workspace_id = :ws"
    for table in _HISTORY
)

# Missing parents must be genuinely absent, never merely outside the tenant.
# Existing inactive revisions require a newer ready successor: finalization can
# otherwise reactivate them. Preserve siblings when a single chunk is cited.
# A policy can hide a reference even when every parent is visible. Require
# complete visibility for both orphan and retired-revision decisions.
_VISIBLE = " AND ".join(f"NOT row_security_active('{table}')" for table in _FENCED)
_QUERY = text(
    """
WITH page AS (
    SELECT * FROM jsonb_to_recordset(CAST(:page AS jsonb)) AS p(
        knowledge_base_id uuid, document_id uuid, document_revision_id uuid,
        chunk_id text, point_id text)
), possible AS MATERIALIZED (
    SELECT p.*, k.id IS NULL AS missing_kb FROM page p
    LEFT JOIN knowledge_bases k ON k.id = p.knowledge_base_id
    LEFT JOIN documents d ON d.id = p.document_id
    LEFT JOIN document_revisions r ON r.id = p.document_revision_id
    LEFT JOIN document_chunks c ON c.chunk_id = p.chunk_id
    WHERE """
    + _VISIBLE
    + """ AND EXISTS (SELECT FROM workspaces WHERE id = :ws)
      AND (k.id IS NULL OR k.workspace_id = :ws)
      AND (k.id IS NOT NULL OR NOT EXISTS (
            SELECT FROM knowledge_snapshots ks WHERE ks.knowledge_base_id = p.knowledge_base_id
      ))
      AND (d.id IS NULL OR (d.workspace_id = :ws AND d.knowledge_base_id = k.id))
      AND (
        (r.id IS NULL AND c.chunk_id IS NULL
        AND NOT EXISTS (
            SELECT FROM document_chunks x WHERE x.document_revision_id = p.document_revision_id
        ))
        OR (r.workspace_id = :ws AND r.knowledge_base_id = k.id AND r.document_id = d.id
            AND r.lifecycle_status IN ('RETIRED','DELETED') AND r.ingestion_status = 'READY'
            AND c.document_revision_id = r.id AND c.workspace_id = :ws
            AND c.document_id = d.id AND c.knowledge_base_id = k.id
            AND EXISTS (SELECT FROM document_revisions newer WHERE newer.document_id = d.id
                AND newer.workspace_id = :ws AND newer.knowledge_base_id = k.id
                AND newer.revision_number > r.revision_number AND newer.lifecycle_status = 'ACTIVE'
                AND newer.ingestion_status = 'READY'))
      )
      AND NOT EXISTS (SELECT FROM knowledge_snapshot_items s
                      WHERE s.document_revision_id = p.document_revision_id)
      AND NOT EXISTS (SELECT FROM ingestion_jobs j
                      WHERE j.document_revision_id = p.document_revision_id
                      AND (r.id IS NULL OR j.status IS DISTINCT FROM 'SUCCEEDED'
                           OR j.lease_token IS NOT NULL
                           OR j.lease_expires_at IS NOT NULL OR j.next_attempt_at IS NOT NULL))
), tokens AS (
    SELECT document_revision_id AS rev, document_revision_id::text AS token FROM possible
    UNION SELECT document_revision_id, replace(document_revision_id::text, '-', '') FROM possible
    UNION SELECT document_revision_id, chunk_id FROM possible
    UNION SELECT document_revision_id, point_id FROM possible
    UNION SELECT document_revision_id, replace(point_id, '-', '') FROM possible
    UNION SELECT document_revision_id, knowledge_base_id::text FROM possible WHERE missing_kb
    UNION SELECT document_revision_id, replace(knowledge_base_id::text, '-', '')
          FROM possible WHERE missing_kb
    UNION SELECT c.document_revision_id, c.chunk_id FROM document_chunks c
          JOIN possible p USING (document_revision_id) WHERE c.workspace_id = :ws
), history AS MATERIALIZED (
    SELECT body FROM ("""
    + _HISTORY_SQL
    + """) h WHERE EXISTS (SELECT FROM possible)
), protected AS (
    SELECT DISTINCT t.rev FROM history h JOIN tokens t ON strpos(h.body, t.token) > 0
)
SELECT p.point_id FROM possible p
WHERE NOT EXISTS (SELECT FROM protected WHERE rev = p.document_revision_id)
"""
)


async def eligible_points(
    session: AsyncSession, workspace: UUID, points: tuple[VectorIdentity, ...]
) -> tuple[VectorIdentity, ...]:
    if not points:
        return ()
    ids = set(
        await session.scalars(
            _QUERY, {"ws": workspace, "page": json.dumps([asdict(p) for p in points])}
        )
    )
    return tuple(sorted(p for p in points if p.point_id in ids))
