"""Read-only inspection. A page digest is evidence, never a deletion permit."""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.workspace_rls import checkpoint_workspace
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_gc_postgres import RecoveryFinding, preview_points

PAGE_SIZE = 64
Cursor = str | int | None


@dataclass(frozen=True, order=True)
class VectorIdentity:
    workspace_id: str
    knowledge_base_id: str
    document_id: str
    document_revision_id: str
    chunk_id: str
    point_id: str

    def valid_for(self, workspace: UUID) -> bool:
        try:
            return (
                self.workspace_id == str(workspace)
                and all(
                    isinstance(value, str) and str(UUID(value)) == value
                    for value in (
                        self.knowledge_base_id,
                        self.document_id,
                        self.document_revision_id,
                    )
                )
                and isinstance(self.chunk_id, str)
                and re.fullmatch("[0-9a-f]{64}", self.chunk_id) is not None
                and self.point_id == deterministic_point_id(self.chunk_id)
            )
        except ValueError:
            return False


@dataclass(frozen=True)
class VectorPage:
    scanned: int
    points: tuple[VectorIdentity, ...]
    next_offset: Cursor


class MaintenanceIndex(Protocol):
    collection_name: str

    def gc_page(self, workspace: UUID, offset: Cursor) -> VectorPage: ...


@dataclass(frozen=True)
class GCReport:
    scanned: int
    candidates: int
    submitted: int
    next_offset: Cursor
    digest: str | None
    status: str
    failed_ingestion_points: int = 0
    apply_enabled: bool = False
    recovery: tuple[RecoveryFinding, ...] = ()


async def collect_page(
    factory: async_sessionmaker[AsyncSession],
    index: MaintenanceIndex,
    workspace: UUID,
    *,
    offset: Cursor = None,
    approval: str | None = None,
    verified_worker: bool = False,
) -> GCReport:
    if verified_worker and checkpoint_workspace() != workspace:
        return GCReport(0, 0, 0, offset, None, "incomplete_visibility")
    # The only index I/O happens before opening a database transaction.
    page = await asyncio.to_thread(index.gc_page, workspace, offset)
    if not len(page.points) <= page.scanned <= PAGE_SIZE or any(
        not p.valid_for(workspace) for p in page.points
    ):
        raise ValueError("Invalid GC page")
    async with factory.begin() as session:
        preview = await preview_points(
            session, workspace, page.points, verified_worker=verified_worker
        )
    if preview.status != "dry_run":
        return GCReport(page.scanned, 0, 0, offset, None, preview.status)
    candidates = preview.candidates
    digest = (
        canonical_json_hash(
            {
                "policy": "preview-only-v2",
                "collection": index.collection_name,
                "workspace": str(workspace),
                "points": [asdict(p) for p in candidates],
            }
        )
        if candidates
        else None
    )

    # Keep old callers fail-closed. Rechecking a digest cannot fence new JSON
    # references or a leased upsert still in flight. Do not reintroduce apply
    # without a durable guard shared by reference writers and index writers.
    status = "dry_run"
    if approval is not None:
        status = "apply_disabled" if digest and digest == approval else "stale"
    return GCReport(
        page.scanned,
        len(candidates),
        0,
        page.next_offset,
        digest,
        status,
        failed_ingestion_points=preview.failed_ingestion_points,
        recovery=preview.recovery,
    )
