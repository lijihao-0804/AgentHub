"""Opt-in maintenance. Beat should enqueue dry runs only, one workspace per task."""

import logging
from dataclasses import asdict
from uuid import UUID

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from apps.worker.tasks.vector_gc_policy import gc_policy
from packages.core.config.settings import get_settings
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.composition import production_retrieval_components
from packages.knowledge.vector_gc import Cursor, collect_page

logger = logging.getLogger(__name__)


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
    if offset is not None and not (
        (type(offset) is int and 0 <= offset < 2**64)
        or (isinstance(offset, str) and str(UUID(offset)) == offset)
    ):
        raise ValueError("Invalid scroll offset")
    settings = get_settings()
    # Reuse the worker's collection selection, including versioned BM25 names.
    index = production_retrieval_components(settings).index
    if not isinstance(index, QdrantVectorIndex):
        raise TypeError("Vector GC requires Qdrant")
    report = run_in_worker_runtime(
        lambda factory: collect_page(factory, index, workspace, offset=offset, approval=approval),
        settings=settings,
    )
    summary = asdict(report)
    logger.info("knowledge_vector_gc workspace=%s offset=%s report=%s", workspace, offset, summary)
    # Continue only ordinary scheduled previews. Apply is always one reviewed page.
    if approval is None and report.next_offset is not None and report.next_offset != offset:
        gc_knowledge_vectors.apply_async(
            args=(str(workspace),),
            kwargs={"offset": report.next_offset},
            countdown=5,
            expires=3600,
        )
    return summary
