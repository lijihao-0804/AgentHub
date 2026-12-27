"""Opt-in, preview-only maintenance. Never dispatch an index deletion."""

import asyncio
import logging
from dataclasses import asdict, dataclass
from uuid import UUID

from redis import Redis
from redis.exceptions import RedisError

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from apps.worker.tasks.vector_gc_policy import gc_policy
from packages.core.config.settings import get_settings
from packages.core.workspace_rls import checkpoint_workspace
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.composition import production_retrieval_components
from packages.knowledge.vector_gc import Cursor, collect_page
from packages.knowledge.vector_gc_postgres import worker_preview_status

logger = logging.getLogger(__name__)
_PAGE_TTL = 3600


def _claim_preview(redis_url: str, workspace: UUID, offset: Cursor) -> bool:
    # A lock released on return does not suppress queued duplicates on a
    # single-consumer worker. Cool down the exact page for its delivery lifetime.
    # A distinct cursor is free to proceed immediately, even after worker loss.
    key = f"agenthub:vector-gc:preview:{workspace}:{offset}"
    with Redis.from_url(redis_url, socket_connect_timeout=1, socket_timeout=1) as redis:
        return bool(redis.set(key, "1", nx=True, ex=_PAGE_TTL))


def _blocked(workspace: UUID, status: str) -> dict[str, object]:
    logger.warning("knowledge_vector_gc workspace=%s status=%s", workspace, status)
    return {"status": status, "submitted": 0, "apply_enabled": False}


@dataclass(frozen=True, slots=True)
class VectorPreview:
    """Only the worker role dispatcher can supply the verified workspace."""

    workspace: UUID
    offset: Cursor

    def matches(self, workspace: str, offset: Cursor) -> bool:
        return (
            type(self.workspace) is UUID
            and UUID(workspace) == self.workspace
            and type(self.offset) is type(offset)
            and self.offset == offset
        )

    async def __call__(self, factory):
        # A runtime lacking the verified role dispatcher cannot run this job.
        return _blocked(self.workspace, "incomplete_visibility")

    async def verified(self, factory, workspace: UUID):
        settings = get_settings()
        if (
            not settings.workspace_rls_enabled
            or workspace != self.workspace
            or checkpoint_workspace() != workspace
            or workspace not in gc_policy()
        ):
            return _blocked(self.workspace, "incomplete_visibility")
        # No Redis claim or index request until both persisted ownership and
        # the maintenance login's complete visibility have been established.
        async with factory.begin() as session:
            status = await worker_preview_status(session, workspace)
        if status != "dry_run":
            return _blocked(workspace, status)
        try:
            if not await asyncio.to_thread(
                _claim_preview, settings.redis_url, workspace, self.offset
            ):
                return _blocked(workspace, "cooldown")
        except RedisError:
            return _blocked(workspace, "cooldown_unavailable")
        index = _index(settings)
        return await collect_page(
            factory, index, workspace, offset=self.offset, verified_worker=True
        )


def _index(settings):
    index = production_retrieval_components(settings).index
    if not isinstance(index, QdrantVectorIndex):
        raise TypeError("Vector GC requires Qdrant")
    return index


@celery_app.task(
    name="agenthub.gc_knowledge_vectors",
    acks_late=False,
    reject_on_worker_lost=False,
    max_retries=0,
)
def gc_knowledge_vectors(
    workspace_id: str, *, offset: Cursor = None, approval: str | None = None
) -> dict[str, object]:
    workspace = UUID(workspace_id)
    policy = gc_policy().get(workspace)
    if policy is None:
        return {"status": "disabled"}
    if approval is not None and (policy == "dry_run" or policy != approval):
        return {"status": "denied"}
    if approval is not None:
        return _blocked(workspace, "apply_disabled")
    if offset is not None and not (
        (type(offset) is int and 0 <= offset < 2**64)
        or (isinstance(offset, str) and str(UUID(offset)) == offset)
    ):
        raise ValueError("Invalid scroll offset")
    settings = get_settings()
    if settings.workspace_rls_enabled:
        report = run_in_worker_runtime(VectorPreview(workspace, offset), settings=settings)
        if isinstance(report, dict):
            return report
    else:
        try:
            if not _claim_preview(settings.redis_url, workspace, offset):
                return _blocked(workspace, "cooldown")
        except RedisError:
            return _blocked(workspace, "cooldown_unavailable")
        index = _index(settings)
        report = run_in_worker_runtime(
            lambda factory: collect_page(factory, index, workspace, offset=offset),
            settings=settings,
        )
    summary = asdict(report)
    log = logger.info if report.status == "dry_run" else logger.warning
    log("knowledge_vector_gc workspace=%s offset=%s report=%s", workspace, offset, summary)
    if (
        report.status == "dry_run"
        and report.next_offset is not None
        and report.next_offset != offset
    ):
        gc_knowledge_vectors.apply_async(
            args=(str(workspace),),
            kwargs={"offset": report.next_offset},
            countdown=5,
            expires=_PAGE_TTL,
        )
    return summary
