"""Published-snapshot search adapter for the existing hybrid retriever."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.composition import retrieval_model_identity_mismatches
from packages.knowledge.context_selection import select_budgeted_records
from packages.knowledge.contracts import (
    LOCAL_EVIDENCE_SELECTORS,
    PRODUCT_MODEL_SELECTORS,
    KnowledgeRetriever,
    RetrievalQuery,
    RetrievalResult,
    RetrievalStrategy,
    RetrievedEvidence,
    SectionSelector,
)
from packages.knowledge.evidence_plan import EvidenceProjectionError, assemble_evidence_plan
from packages.knowledge.evidence_records import (
    EvidenceAdmission,
    drop_overlapping_records,
    evidence_record,
    evidence_reference,
)
from packages.knowledge.evidence_set_retriever import EvidenceSetKnowledgeRetriever
from packages.knowledge.models import KnowledgeSnapshot
from packages.knowledge.multihop_strategies import interleave_rankings
from packages.knowledge.onyx_retriever import OnyxSelectionKnowledgeRetriever
from packages.tools.contracts import ToolDefinition, ToolExecutionContext, ToolSessionFactory
from packages.tools.errors import ToolHandlerError

_MAX_QUERY_LENGTH = 4_000
_MAX_RESULTS = 10
_MAX_FILTER_LENGTH = 256
_MAX_EXCLUDE_IDS = 200
_MAX_CHUNK_ID_LENGTH = 256
_MAX_SNAPSHOT_CONCURRENCY = 4
_ALL_SEEN_HINT = (
    "All matching passages were already returned in earlier turns. "
    "Rephrase your query with different terms or filters, or answer based on existing evidence."
)


def _optional_str_filter(arguments: Mapping[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_FILTER_LENGTH:
        raise ToolHandlerError("SEARCH_INVALID_ARGUMENT", f"The {key} filter is invalid.")
    return value.strip()


def _optional_exclude_ids(arguments: Mapping[str, Any]) -> frozenset[str]:
    raw = arguments.get("exclude_chunk_ids")
    if raw is None:
        return frozenset()
    if (
        not isinstance(raw, list)
        or len(raw) > _MAX_EXCLUDE_IDS
        or any(
            not isinstance(item, str)
            or not item.strip()
            or len(item.strip()) > _MAX_CHUNK_ID_LENGTH
            for item in raw
        )
    ):
        raise ToolHandlerError(
            "SEARCH_INVALID_ARGUMENT", "The exclude_chunk_ids filter is invalid."
        )
    return frozenset(item.strip() for item in raw)


def _optional_retrieval_limit(value: Any) -> int | None:
    return None if value is None else min(int(value), 100)


def _retrieval_context(context: ToolExecutionContext) -> WorkspaceExecutionContext:
    workspace = context.workspace_context
    if not {"knowledge_run", "tool_run"} <= workspace.permissions:
        raise ToolHandlerError("FORBIDDEN", "Knowledge access is unavailable.")
    return workspace


def _retrieval_excluded_match_count(result: RetrievalResult) -> int | None:
    if result.trace is None or result.trace.rerank is None:
        return None
    metadata = result.trace.rerank.metadata
    if isinstance(metadata, Mapping):
        value = metadata.get("excluded_match_count")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


async def _snapshot_queries(
    session: AsyncSession,
    context: ToolExecutionContext,
    definition: ToolDefinition,
    *,
    text: str,
    limit: int,
) -> list[RetrievalQuery]:
    try:
        workspace_id = UUID(context.workspace_id)
    except ValueError:
        raise ToolHandlerError(
            "TOOL_EXECUTION_FAILED", "The workspace context is invalid."
        ) from None
    if definition.retrieval_config.get("knowledge_binding_mode") != "PINNED":
        raise ToolHandlerError(
            "TOOL_REVISION_INVALID", "The published knowledge binding is invalid."
        )
    if not definition.snapshot_refs or any(
        not item.get("snapshot_id") or not item.get("snapshot_hash")
        for item in definition.snapshot_refs
    ):
        raise ToolHandlerError(
            "TOOL_REVISION_INVALID", "The published knowledge binding is invalid."
        )
    queries: list[RetrievalQuery] = []
    for reference in definition.snapshot_refs:
        try:
            snapshot_id = UUID(reference["snapshot_id"])
        except (KeyError, ValueError):
            raise ToolHandlerError(
                "TOOL_REVISION_INVALID", "The published knowledge binding is invalid."
            ) from None
        snapshot = await session.scalar(
            select(KnowledgeSnapshot).where(
                KnowledgeSnapshot.workspace_id == workspace_id,
                KnowledgeSnapshot.id == snapshot_id,
            )
        )
        if snapshot is None or snapshot.content_hash != reference["snapshot_hash"]:
            raise ToolHandlerError(
                "KNOWLEDGE_SNAPSHOT_INTEGRITY_ERROR",
                "The published knowledge snapshot is unavailable.",
            )
        config = definition.retrieval_config
        try:
            strategy = RetrievalStrategy(
                config.get("retrieval_strategy", RetrievalStrategy.HYBRID_RERANK.value)
            )
        except ValueError:
            raise ToolHandlerError(
                "TOOL_REVISION_INVALID", "The published retrieval strategy is invalid."
            ) from None
        queries.append(
            RetrievalQuery(
                text=text,
                knowledge_base_id=str(snapshot.knowledge_base_id),
                knowledge_snapshot_id=str(snapshot.id),
                expected_snapshot_hash=reference["snapshot_hash"],
                strategy=strategy,
                dense_top_k=min(int(config.get("dense_top_k", 30)), 100),
                sparse_top_k=min(int(config.get("sparse_top_k", 30)), 100),
                candidate_top_k=min(int(config.get("candidate_top_k", 20)), 100),
                # search_knowledge already isolated the public limit from this
                # local fetch budget. Re-clamping here would suppress small refills.
                final_top_k=limit,
                rerank_top_k=_optional_retrieval_limit(config.get("rerank_top_k")),
                max_chunks_per_document=_optional_retrieval_limit(
                    config.get("max_chunks_per_document")
                ),
                context_budget_bytes=config.get("context_budget_bytes"),
                rerank_method=config.get("rerank_method"),
                evidence_projection=config.get("evidence_projection"),
            )
        )
    return queries


type _Row = tuple[RetrievedEvidence, dict[str, str]]


def _merge_snapshots(
    rankings: list[list[_Row]], *, question: str, per_hop: bool, reranked: bool
) -> list[_Row]:
    """Preserve local rank for incomparable scores and per-hop selections."""
    nonempty = [rows for rows in rankings if rows]
    if len(nonempty) < 2:
        return nonempty[0] if nonempty else []
    if (
        reranked
        and not per_hop
        and all(item.rerank_score is not None for rows in nonempty for item, _ in rows)
    ):
        return sorted(
            (row for rows in nonempty for row in rows),
            key=lambda row: (
                -row[0].rerank_score,
                row[0].document_revision_id,
                row[0].chunk_id,
                row[1]["snapshot_id"],
            ),
        )
    # Stable even when bindings are reordered. Rotate the first slot by query
    # so the same snapshot doesn't always win a partial round (e.g. top-1).
    by_snapshot = {}
    for rows in nonempty:
        by_snapshot.setdefault(rows[0][1]["snapshot_id"], rows)
    order = sorted(by_snapshot, key=lambda sid: canonical_json_hash([question, sid]))
    emitted: set[tuple[str, str]] = set()

    def distinct(rows: list[_Row]):
        # A shared revision must not consume another snapshot's turn.
        for item, reference in rows:
            key = item.document_revision_id, item.chunk_id
            if key not in emitted:
                emitted.add(key)
                yield item, reference

    return list(interleave_rankings([distinct(by_snapshot[sid]) for sid in order]))


def _budgeted_snapshot_union(
    ranked: list[tuple[RetrievedEvidence, dict[str, str]]],
    *,
    budget: int,
    limit: int,
    compact: bool,
) -> tuple[list[dict], list[dict]]:
    # Keep the highest-ranked snapshot reference for each immutable source chunk.
    sources = {}
    for item, ref in ranked:
        sources.setdefault((item.document_revision_id, item.chunk_id), (item, ref))
    if not compact:
        selected = select_budgeted_records(
            [asdict(item) for item, _ in sources.values()],
            max_bytes=budget,
            max_items=limit,
            evidence_admission=EvidenceAdmission(),
        )
        pairs = [
            sources[(record["document_revision_id"], record["chunk_id"])] for record in selected
        ]
        return [evidence_record(item) for item, _ in pairs], [ref for _, ref in pairs]

    records, references = [], []
    for item, ref in sources.values():
        if len(records) == limit:
            break
        record = evidence_record(item, snapshot_id=ref["snapshot_id"])
        # A union can exceed the compact planner's 100-input limit. Each trial
        # prices the actual deliverable view of at most 10 records, including
        # its citation IDs. Only already-delivered records can suppress a tail.
        proposal = [*records, record]
        plan = assemble_evidence_plan(
            proposal,
            [*references, ref],
            budget=budget,
            estimator=lambda text: len(text.encode("utf-8")),
            citation_prefix="R00001E",
            raise_on_invalid=True,
            max_items=limit,
            evidence_admission=EvidenceAdmission(),
        )
        if plan is None:
            return [], []
        if len(plan.registry) == len(proposal):
            records.append(record)
            references.append(ref)
    return records, references


@asynccontextmanager
async def _map_projection_error() -> AsyncIterator[None]:
    try:
        yield
    except EvidenceProjectionError as exc:
        raise ToolHandlerError(exc.code, exc.message) from None


@_map_projection_error()
async def search_knowledge(
    context: ToolExecutionContext,
    definition: ToolDefinition,
    arguments: Mapping[str, Any],
    session_factory: ToolSessionFactory | None,
    *,
    retriever: KnowledgeRetriever | None,
    section_selector: SectionSelector | None = None,
) -> dict[str, Any]:
    # Resolve authorization before even reading snapshot metadata or selecting a model.
    _retrieval_context(context)
    if session_factory is None or retriever is None:
        raise ToolHandlerError("TOOL_EXECUTION_FAILED", "The knowledge search is unavailable.")
    text = arguments.get("query")
    if not isinstance(text, str) or not text.strip() or len(text) > _MAX_QUERY_LENGTH:
        raise ToolHandlerError("SEARCH_INVALID_ARGUMENT", "The search query is invalid.")
    # A ceiling, not a target: the projection drops whatever the evidence
    # budget cannot carry as a complete record (FIX-06).
    limit = arguments.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_RESULTS:
        raise ToolHandlerError("SEARCH_INVALID_ARGUMENT", "The result limit is invalid.")
    # A larger per-snapshot refill or selector pool never raises the published
    # output ceiling, including when several snapshots contribute.
    limit = min(limit, int(definition.retrieval_config.get("final_top_k", limit)))
    kb_filter = _optional_str_filter(arguments, "knowledge_base_id")
    title_filter = _optional_str_filter(arguments, "document_title")
    seen_chunk_ids = getattr(context, "seen_chunk_ids", frozenset()) | _optional_exclude_ids(
        arguments
    )
    mismatches = retrieval_model_identity_mismatches(definition.retrieval_config, retriever)
    if mismatches:
        raise ToolHandlerError(
            "KNOWLEDGE_MODEL_IDENTITY_DRIFT",
            "The published retrieval model is not the deployed model.",
        )
    if (
        getattr(definition, "retrieval_config", None)
        and definition.retrieval_config.get("evidence_set_selector") == "onyx_v1"
    ):
        # Version-level opt-in: the wrapped retriever owns the fail-closed
        # fallback to the original ranking when the selector is missing or
        # fails, so an unconfigured deployment degrades to baseline, never
        # to an error the agent would read as "nothing found".
        retriever = OnyxSelectionKnowledgeRetriever(retriever, section_selector)

    selector = definition.retrieval_config.get("evidence_set_selector")
    model_selection = selector in PRODUCT_MODEL_SELECTORS
    local_selection = selector in LOCAL_EVIDENCE_SELECTORS
    joint_selection = model_selection or local_selection
    if model_selection:
        binding = context.selector_binding
        retriever = EvidenceSetKnowledgeRetriever.for_product(
            retriever,
            binding[:2] if binding else None,
            context.workspace_context,
            input_constraints=binding[2] if binding and len(binding) == 3 else None,
        )
    needs_refill = title_filter is not None or bool(seen_chunk_ids)
    # This is a retrieval ceiling for backfill, not the public result limit.
    fetch_limit = (
        limit + len(seen_chunk_ids) + (10 if title_filter else 0) if needs_refill else limit
    )
    if (
        joint_selection
        or selector == "onyx_v1"
        or definition.retrieval_config.get("evidence_projection") == "compact_v1"
    ):
        # These planners already examine the candidate pool after pushdown.
        # Keep their bounded output profile even during filtered searches.
        fetch_limit = limit
    async with session_factory() as session:
        queries = await _snapshot_queries(
            session, context, definition, text=text, limit=fetch_limit
        )
    if kb_filter is not None:
        queries = [q for q in queries if q.knowledge_base_id == kb_filter]
        if not queries:
            return {
                "evidence_refs": [],
                "results": [],
                "filter_matched_snapshots": 0,
            }

    if local_selection:
        # Combining independent rankings could drop a protected source or
        # split a dependency chain. Still use the checked pool for every scope.
        retriever = EvidenceSetKnowledgeRetriever.for_product(
            retriever, None, context.workspace_context, strategy=selector,
            allow_anchor_swap=len(queries) == 1 and title_filter is None and limit == 4,
        )
    if needs_refill:
        queries = [
            replace(
                query,
                excluded_chunk_ids=tuple(sorted(seen_chunk_ids)),
                document_title=title_filter,
            )
            for query in queries
        ]
    semaphore = asyncio.Semaphore(_MAX_SNAPSHOT_CONCURRENCY)

    def snapshot_rows(query: RetrievalQuery, result: RetrievalResult):
        if not isinstance(result, RetrievalResult):
            raise ToolHandlerError(
                "TOOL_EXECUTION_FAILED", "The knowledge search returned an invalid result."
            )
        selection = None
        if joint_selection:
            stage = result.trace.evidence_set
            if stage is None or stage.metadata is None:
                raise ToolHandlerError("TOOL_EXECUTION_FAILED", "Missing selection receipt.")
            selection = {"snapshot_id": query.knowledge_snapshot_id, **stage.metadata}
        rows = []
        for item in result.evidence:
            if title_filter is not None:
                meta = item.metadata if isinstance(item.metadata, Mapping) else {}
                candidates_title = (
                    item.source or "",
                    str(meta.get("document_name") or ""),
                    str(meta.get("document_title") or ""),
                )
                needle = title_filter.lower()
                if not any(needle in candidate.lower() for candidate in candidates_title):
                    continue
            reference = evidence_reference(
                item,
                snapshot_id=query.knowledge_snapshot_id,
                knowledge_base_id=query.knowledge_base_id,
            )
            rows.append((item, reference))
        explicit_seen_count = _retrieval_excluded_match_count(result)
        fallback_seen_count = sum(item.chunk_id in seen_chunk_ids for item, _ in rows)
        return (
            rows,
            selection,
            (explicit_seen_count if explicit_seen_count is not None else fallback_seen_count),
        )

    async def retrieve_snapshot(query: RetrievalQuery):
        async with semaphore:
            result = await retriever.retrieve_with_trace(_retrieval_context(context), query)
        return snapshot_rows(query, result)

    if selector in ("tier3_adaptive", "per_hop_rerank", "anchored_per_hop"):
        results = await retriever.retrieve_adaptive(
            _retrieval_context(context),
            queries,
            semaphore,
            selector=selector,
            per_hop_complementary=definition.retrieval_config.get("per_hop_complementary", True),
        )
        retrieved = [snapshot_rows(q, r) for q, r in zip(queries, results, strict=True)]
    else:
        retrieved = await asyncio.gather(
            *(retrieve_snapshot(query) for query in queries), return_exceptions=True
        )
        for snapshot_result in retrieved:
            if isinstance(snapshot_result, BaseException):
                raise snapshot_result
    selection_status = [selection for _, selection, _ in retrieved if selection is not None]
    evidence = _merge_snapshots(
        [
            [row for row in rows if row[0].chunk_id not in seen_chunk_ids]
            for rows, _, _ in retrieved
        ],
        question=text,
        per_hop=selector in ("per_hop_rerank", "anchored_per_hop")
        or any(receipt.get("order") == "per_hop_rerank" for receipt in selection_status),
        reranked=all(query.strategy == RetrievalStrategy.HYBRID_RERANK for query in queries),
    )
    # Onyx chooses sections, while the single-snapshot delivery contract
    # orders the selected records by their original comparable scores.
    if selector == "onyx_v1" and len(queries) == 1:
        evidence.sort(
            key=lambda row: (
                -(
                    row[0].rerank_score
                    if row[0].rerank_score is not None
                    else row[0].retrieval_score
                ),
                -row[0].retrieval_score,
                row[0].document_revision_id,
                row[0].chunk_id,
            )
        )
    already_seen_count = sum(count for _, _, count in retrieved)
    # Multi-snapshot unions can re-admit fixed-window neighbours whose overlap
    # a higher-ranked record already delivers; dropping them here frees result
    # slots for complementary passages. chunk_id hashes the revision id and
    # content, so one chunk_id always identifies the same passage.
    retrieval_config = getattr(definition, "retrieval_config", None) or {}
    include_snapshot_ids = retrieval_config.get("evidence_projection") == "compact_v1"
    # A shared revision can occur in two pinned snapshots. Keep the winning
    # reference with the record; reselecting by a set of chunk IDs restores both.
    budget = retrieval_config.get("context_budget_bytes")
    if len(queries) > 1 and budget is not None:
        records, references = _budgeted_snapshot_union(
            evidence, budget=budget, limit=limit, compact=include_snapshot_ids
        )
    else:
        records, references = drop_overlapping_records(
            [
                evidence_record(
                    item, snapshot_id=ref["snapshot_id"] if include_snapshot_ids else None
                )
                for item, ref in evidence
            ],
            [ref for _, ref in evidence],
        )
        records = records[:limit]
        references = references[:limit]
    payload: dict[str, Any] = {
        "evidence_refs": references[:limit],
        "results": records[:limit],
        **({"evidence_selection": selection_status} if joint_selection else {}),
    }
    if selector == "anchored_links_v1" and records:
        # Only pass a positional mask when every record survived the union
        # in exactly the original order, with the winning snapshot reference.
        mask = selection_status[0].get("anchor_bits", 0)
        if mask:
            original = retrieved[0][0]
            if (
                len(retrieved) != 1 or len(original) != 4 or len(records) != 4
                or references != [ref for _, ref in original]
                or any(
                    (r["document_revision_id"], r["chunk_id"])
                    != (item.document_revision_id, item.chunk_id)
                    for r, (item, _) in zip(records, original, strict=True)
                )
            ):
                raise ToolHandlerError("TOOL_EXECUTION_FAILED", "Inconsistent evidence order.")
        payload["anchor_bits"] = mask
    if already_seen_count > 0:
        payload["already_seen_count"] = already_seen_count
    if local_selection and not records:
        # Local pools exclude seen chunks before selection. A nonempty pool
        # with no admissions is a byte-budget miss, even on the first page.
        if any(
            receipt["candidate_count"] > 0 and receipt["admitted_count"] == 0
            for receipt in selection_status
        ):
            payload["hint"] = "No unseen passage fit the current evidence budget."
        elif already_seen_count and all(
            receipt["candidate_count"] == 0 for receipt in selection_status
        ):
            payload["all_results_already_seen"] = True
            payload["hint"] = _ALL_SEEN_HINT
    elif already_seen_count and not records:
        payload["all_results_already_seen"] = True
        payload["hint"] = _ALL_SEEN_HINT
    return payload


__all__ = ["search_knowledge"]
