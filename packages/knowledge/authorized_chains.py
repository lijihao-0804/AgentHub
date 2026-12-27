"""Explicit local selection after HybridKnowledgeRetriever's final read check.

Only the trusted retrieval frame can supply CheckedPool: scope from _snapshot_scope,
hydrated from chunk_map and current from the final snapshot-scoped _load_chunks.
Never reconstruct these from a request, a trace or evidence metadata. Consume
synchronously in that frame, without caching. CitationQaService still owns
numbering, text admission and prompt budgets. No default route installs this.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.chain_rank import _HAN, _cost, _normalize, _terms, rank_chains
from packages.knowledge.contracts import (
    MAX_SELECTION_CANDIDATES,
    RetrievalQuery,
    RetrievedEvidence,
    VectorScope,
)
from packages.knowledge.models import Document, DocumentChunk, DocumentRevision

type Rows = dict[str, tuple[DocumentChunk, Document, DocumentRevision]]


@dataclass(frozen=True, slots=True, repr=False)
class CheckedPool:
    context: WorkspaceExecutionContext
    query: RetrievalQuery
    scope: VectorScope
    snapshot_id: str
    hydrated: Rows
    current: Rows


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _Text:
    title: str
    body: str


class _Local:
    """BM25 on admitted texts alone. No external index or callback."""

    def __init__(self, texts: tuple[_Text, ...]):
        self.lookup = {str(i): item for i, item in enumerate(texts)}

    def rank(self, question: str) -> list[_Text]:
        terms = sorted(_terms(_normalize(question)))
        docs = {}
        for item in self.lookup.values():
            text = _normalize(item.title + " " + item.body)
            counts = Counter(_HAN.sub(" ", text).split())
            for run in _HAN.findall(text):
                counts.update(run[i : i + 2] for i in range(len(run) - 1))
            docs[item] = counts
        df = Counter(term for doc in docs.values() for term in doc)
        avg = sum(doc.total() for doc in docs.values()) / len(docs) or 1
        scores = {}
        for item, doc in docs.items():
            norm = 1.2 * (0.25 + 0.75 * doc.total() / avg)
            score = sum(
                math.log1p((len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                * doc[t]
                * 2.2
                / (doc[t] + norm)
                for t in terms
                if t in doc
            )
            if score:
                scores[item] = score
        return sorted(scores, key=lambda p: (-scores[p], p.title, p.body))


def _require(ok: bool) -> None:
    if not ok:
        raise PermissionError("Missing or inconsistent evidence authorization")


def _check(item: RetrievedEvidence, pool: CheckedPool) -> None:
    scope = pool.scope
    key = item.chunk_id
    _require(
        type(key) is str
        and bool(key.strip())
        and key in pool.hydrated
        and key in pool.current
        and key not in scope.excluded_chunk_ids
        and key not in pool.query.excluded_chunk_ids
        and item.document_revision_id in scope.document_revision_ids
    )
    # vars reads only already loaded columns. In particular the final check
    # uses load_only, so ordinary ORM attribute access could trigger extra IO.
    for rows in (pool.hydrated[key], pool.current[key]):
        _require(
            type(rows) is tuple
            and len(rows) == 3
            and isinstance(rows[0], DocumentChunk)
            and isinstance(rows[1], Document)
            and isinstance(rows[2], DocumentRevision)
        )
    chunk, document, revision = (vars(row) for row in pool.hydrated[key])
    live, doc, rev = (vars(row) for row in pool.current[key])
    ws, kb = UUID(scope.workspace_id), UUID(scope.knowledge_base_id)
    for row in (chunk, document, revision):
        _require(row.get("workspace_id") == ws and row.get("knowledge_base_id") == kb)
    doc_id, rev_id = UUID(item.document_id), UUID(item.document_revision_id)
    # Membership in current is the retriever's positive readable_snapshot_revision
    # check. If its identity map also retained full columns, reject conflicts.
    for row in (live, doc, rev):
        if "workspace_id" in row:
            _require(row["workspace_id"] == ws)
        if "knowledge_base_id" in row:
            _require(row["knowledge_base_id"] == kb)
    for row in (live, rev):
        if "document_id" in row:
            _require(row["document_id"] == doc_id)
    if "document_revision_id" in live:
        _require(live["document_revision_id"] == rev_id)
    if "text" in live:
        _require(live["text"] == item.text)
    if "locator" in live:
        _require(live["locator"] == item.locator)
    if "name" in doc:
        _require(doc["name"] == document.get("name"))
    if "ingestion_status" in rev:
        _require(rev["ingestion_status"] == "READY")
    if "lifecycle_status" in rev:
        _require(rev["lifecycle_status"] in ("ACTIVE", "RETIRED"))
    _require(
        chunk.get("chunk_id") == live.get("chunk_id") == key
        and chunk.get("document_id") == document.get("id") == doc.get("id") == doc_id
        and revision.get("document_id") == doc_id
        and revision.get("ingestion_status") == "READY"
        and revision.get("lifecycle_status") in ("ACTIVE", "RETIRED")
        and chunk.get("document_revision_id") == revision.get("id") == rev.get("id") == rev_id
        and item.source == f"document:{doc_id}/revision:{rev_id}"
        and type(item.text) is str
        and bool(item.text.strip())
        and chunk.get("text") == item.text
        and chunk.get("locator") == item.locator
        and type(document.get("name")) is str
        and len(document["name"]) + len(item.text) <= 65536
        and document["name"] == item.metadata.get("document_name")
        and item.metadata.get("workspace_id", scope.workspace_id) == scope.workspace_id
        and item.metadata.get("knowledge_base_id", scope.knowledge_base_id)
        == scope.knowledge_base_id
        and item.metadata.get("snapshot_id", pool.snapshot_id) == pool.snapshot_id
    )


def verify_checked_pool(
    context: WorkspaceExecutionContext,
    query: RetrievalQuery,
    evidence: tuple[RetrievedEvidence, ...],
    checked: CheckedPool,
) -> None:
    """Use live scoped ORM rows only, before any local selection."""
    _require(
        isinstance(checked, CheckedPool)
        and isinstance(context, WorkspaceExecutionContext)
        and isinstance(query, RetrievalQuery)
        and checked.context is context
        and checked.query is query
        and isinstance(context.permissions, frozenset)
        and "knowledge_run" in context.permissions
        and isinstance(checked.scope, VectorScope)
        and context.workspace_id == checked.scope.workspace_id
        and query.knowledge_base_id == checked.scope.knowledge_base_id
        and query.knowledge_snapshot_id == checked.snapshot_id
        and isinstance(checked.scope.document_revision_ids, tuple)
        and isinstance(checked.scope.excluded_chunk_ids, tuple)
        and isinstance(query.excluded_chunk_ids, tuple)
        and type(checked.current) is dict
        and type(checked.hydrated) is dict
    )
    if (
        type(evidence) is not tuple
        or len(evidence) > MAX_SELECTION_CANDIDATES
        or type(query.final_top_k) is not int
        or not 1 <= query.final_top_k <= 64
        or len(evidence) > query.final_top_k
    ):
        raise ValueError("Expected a bounded final evidence tuple")
    try:
        UUID(checked.snapshot_id)
        UUID(checked.scope.workspace_id)
        UUID(checked.scope.knowledge_base_id)
        _require(len(checked.current) == len(evidence))
        seen: set[str] = set()
        for item in evidence:
            _require(isinstance(item, RetrievedEvidence) and item.chunk_id not in seen)
            _check(item, checked)
            seen.add(item.chunk_id)
    except (TypeError, KeyError, ValueError, AttributeError):
        raise PermissionError("Invalid evidence authorization") from None


def rank_authorized_chains(
    context: WorkspaceExecutionContext,
    query: RetrievalQuery,
    evidence: tuple[RetrievedEvidence, ...],
    *,
    checked: CheckedPool,
    max_hops: int = 4,
    max_bytes: int = 8000,
    adaptive: bool = False,
    guarded: bool = False,
) -> tuple[RetrievedEvidence, ...]:
    """Select original, already delivered records only. No fallback or refill.

    max_bytes further bounds the chain's text projection. It cannot increase
    the upstream pool or replace the consumer's full serialization budget.
    Only the trusted caller opts in with adaptive=True. Never infer this
    choice from the query, document contents or evidence metadata.
    """
    verify_checked_pool(context, query, evidence, checked)
    if (
        type(adaptive) is not bool
        or type(guarded) is not bool
        or (guarded and not adaptive)
        or type(max_bytes) is not int
        or not 2 <= max_bytes <= 65536
        or type(max_hops) is not int
        or not 1 <= max_hops <= 8
    ):
        raise ValueError("Expected a bounded final evidence tuple")
    if not evidence:
        return ()
    if query.context_budget_bytes is not None:
        if type(query.context_budget_bytes) is not int or query.context_budget_bytes < 2:
            raise ValueError("Invalid evidence budget")
        max_bytes = min(max_bytes, query.context_budget_bytes)
    originals = {_Text(e.metadata["document_name"], e.text): e for e in evidence}
    if len({(t.title, t.body) for t in originals}) != len(evidence):
        raise ValueError("Duplicate evidence text")
    rank = rank_chains
    if adaptive:
        from packages.knowledge.chain_adaptive import rank_adaptive

        rank = rank_adaptive
        if guarded:
            from packages.knowledge.chain_guarded import rank_guarded

            rank = rank_guarded
    selected = rank(
        query.text,
        _Local(tuple(originals)),
        limit=query.final_top_k,
        max_hops=max_hops,
        max_bytes=max_bytes,
    )
    _require(len(set(selected)) == len(selected) and all(t in originals for t in selected))
    if adaptive:
        _require(1 + sum(_cost(t) for t in selected) <= max_bytes)
    return tuple(originals[t] for t in selected)
