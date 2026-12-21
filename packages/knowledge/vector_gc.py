"""One bounded page per run. A reviewed dry-run digest authorizes only that exact set."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_gc_postgres import eligible_points, fence_writers, preview_points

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

    def delete_gc_points(self, workspace: UUID, points: tuple[VectorIdentity, ...]) -> None: ...


@dataclass(frozen=True)
class GCReport:
    scanned: int
    candidates: int
    submitted: int
    next_offset: Cursor
    digest: str | None
    status: str


async def collect_page(
    factory: async_sessionmaker[AsyncSession],
    index: MaintenanceIndex,
    workspace: UUID,
    *,
    offset: Cursor = None,
    approval: str | None = None,
) -> GCReport:
    page = index.gc_page(workspace, offset)
    if not len(page.points) <= page.scanned <= PAGE_SIZE or any(
        not p.valid_for(workspace) for p in page.points
    ):
        raise ValueError("Invalid GC page")
    async with factory.begin() as session:
        candidates = await preview_points(session, workspace, page.points)
        if candidates is None:
            return GCReport(page.scanned, 0, 0, offset, None, "busy")
    digest = (
        canonical_json_hash(
            {
                "policy": 1,
                "collection": index.collection_name,
                "workspace": str(workspace),
                "points": [asdict(p) for p in candidates],
            }
        )
        if candidates
        else None
    )

    def report(status: str, submitted: int = 0) -> GCReport:
        return GCReport(page.scanned, len(candidates), submitted, page.next_offset, digest, status)

    if approval is None:
        return report("dry_run")
    if not candidates or digest != approval:
        return report("stale")
    async with factory.begin() as session:
        if not await fence_writers(session):
            return report("busy")
        if await eligible_points(session, workspace, page.points) != candidates:
            return report("stale")
        # Keep the transaction open until the synchronous wait=True request returns.
        # A timeout is ambiguous. Never retry it in this task.
        index.delete_gc_points(workspace, candidates)
    return report("completed", len(candidates))
