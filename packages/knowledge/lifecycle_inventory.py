"""Read-only PostgreSQL evidence for revision retention, never a deletion permit."""

import json
from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.control_plane.rbac import WORKSPACE_READ, resolve_permissions
from packages.control_plane.repositories import SqlAlchemyAuthSessionRepository
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.snapshots import _content_hash
from packages.knowledge.vector_gc import PAGE_SIZE, VectorIdentity
from packages.knowledge.vector_gc_postgres import _HISTORY, _VISIBLE, inspect_points, recovery_key

_READ_ONLY = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
_ACCESS = text("""
    SELECT o.role, m.role
    FROM workspaces w
    JOIN organization_memberships o ON o.organization_id=w.organization_id
    JOIN users u ON u.id=o.user_id AND u.is_active
    LEFT JOIN workspace_memberships m ON m.workspace_id=w.id
        AND m.organization_id=w.organization_id AND m.user_id=u.id
    WHERE w.id=:ws AND u.id=:actor
""")


async def _authorize(session, workspace_id, principal, family_id):
    # TenantService's denial path records an audit write. This report must
    # remain read-only even when a formerly authorized principal is denied.
    denied = AgentHubError("FORBIDDEN", "Knowledge inventory unavailable.", 403)
    if not principal.user_id:
        raise denied
    actor = UUID(principal.user_id)
    roles = (await session.execute(_ACCESS, {"ws": workspace_id, "actor": actor})).one_or_none()
    if not roles or not {WORKSPACE_READ, "knowledge_run", "knowledge_edit"}.issubset(
        resolve_permissions(*roles)
    ):
        raise denied
    if family_id is not None and not await SqlAlchemyAuthSessionRepository(
        session
    ).is_family_active(actor, family_id, datetime.now(UTC)):
        raise denied


# Follow GC's conservative nested-JSON matching, including compact UUIDs.
# Match snapshot IDs/hashes too: a pinned version need not name any revision.
# Only the store name and matching published version IDs leave PostgreSQL.
_SOURCES = " UNION ALL ".join(
    f"SELECT '{table}' AS source, "
    + ("h.id" if table == "agent_versions" else "NULL::uuid")
    + f" AS version_id, lower(to_jsonb(h)::text) AS body FROM {table} h WHERE h.workspace_id=:ws"
    for table in _HISTORY
)
_REFERENCES = text(
    """
    WITH tokens AS (
        SELECT * FROM jsonb_to_recordset(CAST(:tokens AS jsonb)) AS t(rev uuid, token text)
    ), history AS MATERIALIZED ("""
    + _SOURCES
    + """)
    SELECT DISTINCT t.rev, h.source, h.version_id
    FROM history h JOIN tokens t ON strpos(h.body,t.token)>0
    """
)
_REVISIONS = text("""
    SELECT r.id, r.knowledge_base_id, r.document_id, r.revision_number,
           r.lifecycle_status, r.ingestion_status, d.effective_date, d.superseded_by_document_id,
           v.document_revision_id IS NOT NULL AS revoked,
           j.status AS job_status, j.stage AS job_stage,
           j.id IS NOT NULL AND (j.status IS DISTINCT FROM 'SUCCEEDED'
             OR j.lease_token IS NOT NULL OR j.lease_expires_at IS NOT NULL
             OR j.next_attempt_at IS NOT NULL) AS pending_job,
           EXISTS (SELECT FROM document_revisions n WHERE n.workspace_id=r.workspace_id
             AND n.knowledge_base_id=r.knowledge_base_id AND n.document_id=r.document_id
             AND n.revision_number>r.revision_number AND n.lifecycle_status='ACTIVE'
             AND n.ingestion_status='READY') AS successor
    FROM document_revisions r
    JOIN documents d ON d.workspace_id=r.workspace_id AND d.knowledge_base_id=r.knowledge_base_id
        AND d.id=r.document_id
    LEFT JOIN wiki_source_revocations v ON v.workspace_id=r.workspace_id
        AND v.knowledge_base_id=r.knowledge_base_id AND v.document_revision_id=r.id
    LEFT JOIN ingestion_jobs j ON j.workspace_id=r.workspace_id
        AND j.knowledge_base_id=r.knowledge_base_id AND j.document_revision_id=r.id
    WHERE r.workspace_id=:ws ORDER BY r.id
""")
_SNAPSHOTS = text("""
    SELECT s.id, s.knowledge_base_id, s.snapshot_schema_version, s.content_hash,
           i.document_id, i.document_revision_id
    FROM knowledge_snapshots s LEFT JOIN knowledge_snapshot_items i
      ON i.workspace_id=s.workspace_id AND i.knowledge_base_id=s.knowledge_base_id
      AND i.snapshot_id=s.id
    WHERE s.workspace_id=:ws ORDER BY s.id, i.document_id, i.document_revision_id
""")


async def _collect(session, workspace_id):
    params = {"ws": workspace_id}
    if not await session.scalar(text("SELECT " + _VISIBLE)):
        raise AgentHubError("FORBIDDEN", "Incomplete inventory visibility.", 403)
    bases = await session.scalars(
        text("SELECT id FROM knowledge_bases WHERE workspace_id=:ws ORDER BY id"), params
    )
    revisions = {r.id: r for r in await session.execute(_REVISIONS, params)}
    tokens = defaultdict(set)
    for rid in revisions:
        tokens[rid].update((str(rid), rid.hex))
    snapshots = {}
    members = defaultdict(list)
    pins = defaultdict(list)
    for s in await session.execute(_SNAPSHOTS, params):
        snapshots[s.id] = s
        if s.document_revision_id is not None:
            rid = s.document_revision_id
            if rid not in revisions or (s.knowledge_base_id, s.document_id) != (
                revisions[rid].knowledge_base_id,
                revisions[rid].document_id,
            ):
                raise ValueError("Unbound snapshot membership")
            members[s.id].append((s.document_id, rid))
            pins[rid].append(str(s.id))
            tokens[rid].update((str(s.id), s.id.hex, s.content_hash))
    frozen = []
    for s in snapshots.values():
        digest = _content_hash(
            s.knowledge_base_id, members[s.id], schema_version=s.snapshot_schema_version
        )
        if digest != s.content_hash:
            raise ValueError("Inconsistent snapshot membership")
        frozen.append(
            dict(
                snapshot_id=str(s.id),
                knowledge_base_id=str(s.knowledge_base_id),
                content_hash=digest,
                members=len(members[s.id]),
            )
        )

    points = defaultdict(list)
    chunks = defaultdict(list)
    query = text("""
        SELECT document_revision_id, chunk_id, normalized_content_hash
        FROM document_chunks WHERE workspace_id=:ws ORDER BY document_revision_id, chunk_id
    """)
    for rid, chunk, digest in await session.execute(query, params):
        row = revisions[rid]
        point = deterministic_point_id(chunk)
        points[rid].append(
            VectorIdentity(
                str(workspace_id),
                str(row.knowledge_base_id),
                str(row.document_id),
                str(rid),
                chunk,
                point,
            )
        )
        chunks[rid].append([chunk, digest])
        if chunk:
            tokens[rid].update((chunk.lower(), point, UUID(point).hex))

    sources, published = defaultdict(set), defaultdict(set)
    if tokens:
        payload = [{"rev": str(r), "token": t} for r, group in tokens.items() for t in group]
        for rid, source, version in await session.execute(
            _REFERENCES, {**params, "tokens": json.dumps(payload)}
        ):
            sources[rid].add(source)
            if version is not None:
                published[rid].add(str(version))

    report = []
    for rid, r in revisions.items():
        reasons = {
            "active": r.lifecycle_status == "ACTIVE",
            "not_ready": r.ingestion_status != "READY",
            "no_ready_successor": not r.successor,
            "snapshot": bool(pins[rid]),
            "published": bool(published[rid]),
            "historical_reference": bool(sources[rid]),
            "revoked": r.revoked,
            "ingestion_pending": r.pending_job,
            # PostgreSQL alone cannot establish how many external writes landed.
            "failed_ingestion": r.ingestion_status == "FAILED" or r.job_status == "FAILED",
            "index_write_unconfirmed": r.pending_job and r.job_stage == "INDEXING",
            "no_index_metadata": not points[rid],
            "invalid_index_identity": any(not p.valid_for(workspace_id) for p in points[rid]),
        }
        blocked = [key for key, applies in reasons.items() if applies]
        if not blocked:
            for start in range(0, len(points[rid]), PAGE_SIZE):
                page = tuple(points[rid][start : start + PAGE_SIZE])
                review = await inspect_points(session, workspace_id, page)
                if review.status != "dry_run":
                    raise AgentHubError("FORBIDDEN", "Incomplete inventory visibility.", 403)
                if len(review.candidates) != len(page):
                    blocked.append("vector_gc_protected")
                    break
        # Snapshot membership does not freeze these mutable document fields.
        # Detect drift between inventories without changing published identities
        # or claiming the original metadata can be recovered from the digest.
        successor = r.superseded_by_document_id
        lifecycle_hash = canonical_json_hash(
            {
                "document_id": str(r.document_id),
                "effective_date": r.effective_date.isoformat() if r.effective_date else None,
                "superseded_by_document_id": str(successor) if successor else None,
            }
        )
        report.append(
            dict(
                revision_id=str(rid),
                document_id=str(r.document_id),
                knowledge_base_id=str(r.knowledge_base_id),
                revision_number=r.revision_number,
                lifecycle=r.lifecycle_status,
                ingestion=r.ingestion_status,
                job_status=r.job_status,
                superseded=successor is not None,
                document_lifecycle_hash=lifecycle_hash,
                wiki_revoked=r.revoked,
                snapshot_ids=pins[rid],
                published_version_ids=sorted(published[rid]),
                reference_sources=sorted(sources[rid]),
                chunk_count=len(chunks[rid]),
                chunk_manifest_hash=canonical_json_hash(chunks[rid]),
                retention="protected" if blocked else "review_required",
                retention_reasons=blocked
                or ["separate_approval_required", "vector_gc_apply_disabled"],
                cleanup_allowed=False,
            )
        )
        if reasons["failed_ingestion"]:
            report[-1]["recovery_key"] = recovery_key(workspace_id, rid)
    return dict(
        schema="knowledge.inventory.v1",
        workspace_id=str(workspace_id),
        knowledge_base_ids=[str(k) for k in bases],
        snapshots=frozen,
        revisions=report,
        cleanup_allowed=False,
    )


async def lifecycle_inventory(
    factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID,
    principal: PrincipalContext,
    family_id: UUID | None = None,
) -> dict:
    """Accept an authenticated principal. Recheck live grants before returning metadata."""
    async with factory.begin() as session:
        await session.execute(_READ_ONLY)
        await _authorize(session, workspace_id, principal, family_id)
        report = await _collect(session, workspace_id)
    digest = canonical_json_hash(report)
    async with factory.begin() as session:
        await session.execute(_READ_ONLY)
        await _authorize(session, workspace_id, principal, family_id)
    return {**report, "inventory_hash": digest}
