"""Postgres is authoritative. Only identifiers and counts leave the database."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.workspace_rls import _WORKSPACE_GUARD, checkpoint_workspace

if TYPE_CHECKING:
    from packages.knowledge.vector_gc import VectorIdentity

# These stores contain nested JSON, including legacy/experiment-specific shapes.
# Match identifiers anywhere in the row. False positives retain extra vectors.
_HISTORY = (
    "agent_versions",
    "agent_runs",
    "run_steps",
    "agent_run_events",
    "agent_run_retention_archives",
    "wiki_compilations",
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
# Historical name also used by inventory restore checks. These are required
# visibility inputs, not a list of tables to lock for a preview.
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


def recovery_key(workspace: UUID, revision: UUID) -> str:
    """Join a page finding to the authorized inventory without logging document IDs."""
    return canonical_json_hash({"workspace": str(workspace), "failed_revision": str(revision)})


@dataclass(frozen=True)
class RecoveryFinding:
    revision_key: str
    observed_points: int
    action: str


@dataclass(frozen=True)
class PointReview:
    status: str
    candidates: tuple[VectorIdentity, ...] = ()
    recovery: tuple[RecoveryFinding, ...] = ()

    @property
    def failed_ingestion_points(self):
        return sum(item.observed_points for item in self.recovery)


# pg_settings exposes both budgets in milliseconds, zero meaning unlimited.
# Bound the read-only scan without relaxing a shorter operator timeout.
_BUDGET = text("""
    SELECT set_config(name, least(nullif(setting::int, 0),
        CASE name WHEN 'lock_timeout' THEN 500 ELSE 5000 END)::text, true)
    FROM pg_settings WHERE name IN ('lock_timeout', 'statement_timeout')
""")

# 0091 and 0110 grant the named worker full SELECT through two policies.
# row_security_active() remains true even for that login. Check *both*
# policies and refuse any additional restrictive read policy, even if it
# currently appears to target a different role.
_ACCESS = (
    "(CURRENT_USER = ANY (ARRAY['agenthub_workspace'::name, 'agenthub_worker'::name, "
    "'agenthub_control'::name]))"
)
_WORKER_VISIBLE = """
    current_user = 'agenthub_worker' AND session_user = current_user
    AND EXISTS (SELECT FROM pg_roles WHERE rolname=current_user
        AND NOT rolsuper AND NOT rolbypassrls AND NOT rolcreaterole)
    AND NOT row_security_active('workspaces')
    AND EXISTS (SELECT FROM workspaces WHERE id=:ws)
    AND NOT EXISTS (
        SELECT FROM unnest(CAST(:guarded AS text[])) AS required(name)
        LEFT JOIN pg_class c ON c.oid=to_regclass(required.name)
        WHERE c.oid IS NULL OR NOT c.relrowsecurity OR NOT c.relforcerowsecurity
            OR NOT row_security_active(c.oid) OR NOT has_table_privilege(c.oid,'SELECT')
            OR NOT EXISTS (SELECT FROM pg_policy p WHERE p.polrelid=c.oid
                AND p.polname='ah_access' AND p.polpermissive AND p.polcmd='*'
                AND p.polroles=ARRAY[0::oid] AND pg_get_expr(p.polqual,c.oid)=:access)
            OR NOT EXISTS (SELECT FROM pg_policy p WHERE p.polrelid=c.oid
                AND p.polname='ah_workspace' AND NOT p.polpermissive AND p.polcmd='*'
                AND p.polroles=ARRAY[0::oid] AND pg_get_expr(p.polqual,c.oid)=:guard
                AND pg_get_expr(p.polwithcheck,c.oid)=:guard)
            OR EXISTS (SELECT FROM pg_policy p WHERE p.polrelid=c.oid
                AND NOT p.polpermissive AND p.polcmd IN ('*','r') AND p.polname<>'ah_workspace')
    )
"""
_WORKER_CHECK = text("SELECT " + _WORKER_VISIBLE)


def _worker_params(workspace: UUID):
    return {
        "ws": workspace,
        "guarded": [name for name in _FENCED if name != "workspaces"],
        "access": _ACCESS,
        "guard": _WORKSPACE_GUARD,
    }


async def worker_preview_status(session: AsyncSession, workspace: UUID) -> str:
    """Preflight before external I/O. Page SQL must repeat the proof."""
    if checkpoint_workspace() != workspace:
        return "incomplete_visibility"
    try:
        await session.execute(text("SET LOCAL transaction_read_only = on"))
        await session.execute(_BUDGET)
        if await session.scalar(_WORKER_CHECK, _worker_params(workspace)) is True:
            return "dry_run"
        return "incomplete_visibility"
    except DBAPIError as exc:
        return await _scan_error(session, exc)


async def _scan_error(session: AsyncSession, exc: DBAPIError) -> str:
    reason = {
        "55P03": "busy",
        "57014": "scan_cancelled",
        "42501": "incomplete_visibility",
    }.get(getattr(exc.orig, "sqlstate", None))
    if reason is None:
        raise exc
    await session.rollback()
    return reason


async def preview_points(
    session: AsyncSession,
    workspace: UUID,
    points: tuple[VectorIdentity, ...],
    *,
    verified_worker: bool = False,
) -> PointReview:
    if verified_worker and checkpoint_workspace() != workspace:
        return PointReview("incomplete_visibility")
    if not points and not verified_worker:
        return PointReview("dry_run")
    try:
        await session.execute(text("SET LOCAL transaction_read_only = on"))
        await session.execute(_BUDGET)
        return await inspect_points(session, workspace, points, verified_worker=verified_worker)
    except DBAPIError as exc:
        return PointReview(await _scan_error(session, exc))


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
_PAGE_SQL = (
    """ AS complete), page AS MATERIALIZED (
    SELECT * FROM jsonb_to_recordset(CAST(:page AS jsonb)) AS p(
        knowledge_base_id uuid, document_id uuid, document_revision_id uuid,
        chunk_id text, point_id text)
    WHERE (SELECT complete FROM visibility) AND EXISTS (SELECT FROM workspaces WHERE id = :ws)
), failed AS (
    -- Count observed points, not all chunks of a failed multi-batch ingestion.
    -- A retry can reuse these identities. They are never deletion candidates.
    -- A possible *manual review* for the existing in-place retry endpoint.
    -- Never release a point or enqueue a provider call based on this read.
    SELECT r.id AS revision_id, p.point_id,
        (j.stage = 'INDEXING' AND j.lease_token IS NULL AND j.lease_expires_at IS NULL
        AND j.next_attempt_at IS NULL AND j.last_error_code IS DISTINCT FROM 'UNKNOWN_OUTCOME'
        AND r.lifecycle_status = 'ACTIVE'
        AND NOT EXISTS (SELECT FROM document_revisions newer WHERE newer.workspace_id=:ws
            AND newer.knowledge_base_id=r.knowledge_base_id AND newer.document_id=r.document_id
            AND newer.revision_number>r.revision_number)
        AND NOT EXISTS (SELECT FROM wiki_source_revocations v WHERE v.workspace_id=:ws
            AND v.knowledge_base_id=r.knowledge_base_id AND v.document_revision_id=r.id)
        AND EXISTS (SELECT FROM documents d WHERE d.workspace_id=:ws
            AND d.knowledge_base_id=r.knowledge_base_id AND d.id=r.document_id
            AND d.superseded_by_document_id IS NULL)) AS review_retry
    FROM page p
    JOIN document_chunks c ON c.workspace_id = :ws AND c.knowledge_base_id = p.knowledge_base_id
        AND c.document_id = p.document_id AND c.document_revision_id = p.document_revision_id
        AND c.chunk_id = p.chunk_id
    JOIN document_revisions r ON r.workspace_id = :ws AND r.knowledge_base_id = p.knowledge_base_id
        AND r.document_id = p.document_id AND r.id = p.document_revision_id
    JOIN ingestion_jobs j ON j.workspace_id = :ws AND j.knowledge_base_id = p.knowledge_base_id
        AND j.document_revision_id = r.id
    WHERE r.ingestion_status = 'FAILED' AND j.status = 'FAILED'
), failed_groups AS (
    SELECT revision_id, count(DISTINCT point_id) AS observed, bool_and(review_retry) AS review_retry
    FROM failed GROUP BY revision_id
), possible AS MATERIALIZED (
    SELECT p.*, k.id IS NULL AS missing_kb FROM page p
    LEFT JOIN knowledge_bases k ON k.id = p.knowledge_base_id
    LEFT JOIN documents d ON d.id = p.document_id
    LEFT JOIN document_revisions r ON r.id = p.document_revision_id
    LEFT JOIN document_chunks c ON c.chunk_id = p.chunk_id
    WHERE (k.id IS NULL OR k.workspace_id = :ws)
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
SELECT complete,
       ARRAY(SELECT p.point_id FROM possible p
             WHERE NOT EXISTS (SELECT FROM protected WHERE rev = p.document_revision_id)),
       (SELECT coalesce(jsonb_agg(jsonb_build_array(revision_id, observed, review_retry)
                                  ORDER BY revision_id), '[]'::jsonb) FROM failed_groups)
FROM visibility
"""
)
_PREFIX = "WITH visibility AS MATERIALIZED (SELECT "
_QUERY = text(_PREFIX + _VISIBLE + _PAGE_SQL)
_WORKER_QUERY = text(_PREFIX + _WORKER_VISIBLE + _PAGE_SQL)


async def inspect_points(
    session: AsyncSession,
    workspace: UUID,
    points: tuple[VectorIdentity, ...],
    *,
    verified_worker: bool = False,
) -> PointReview:
    params = {"ws": workspace, "page": json.dumps([asdict(p) for p in points])}
    statement = _QUERY
    if verified_worker:
        if checkpoint_workspace() != workspace:
            return PointReview("incomplete_visibility")
        params.update(_worker_params(workspace))
        statement = _WORKER_QUERY
    complete, ids, failed = (await session.execute(statement, params)).one()
    if not complete:
        return PointReview("incomplete_visibility")
    recovery = tuple(
        RecoveryFinding(
            recovery_key(workspace, UUID(revision)),
            count,
            "review_latest_retry" if review is True else "retain_for_reconciliation",
        )
        for revision, count, review in failed
    )
    return PointReview("dry_run", tuple(sorted(p for p in points if p.point_id in ids)), recovery)
