"""Opt-in original-evidence selection and adaptive routing.

No public profile or default composition installs this adapter. The wrapped
retriever still owns snapshot scope, hydration, lifecycle penalties and floor.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import asdict, replace

from packages.agent_runtime.context_budget import ContextCategory
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.call_scope import (
    auxiliary_model_attempt,
    remaining_call_seconds,
    unpriced_auxiliary_calls_allowed,
)
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.context_selection import select_budgeted_records
from packages.knowledge.contracts import (
    LOCAL_EVIDENCE_SELECTORS,
    MAX_EVIDENCE_ITEMS,
    MAX_SELECTION_CANDIDATES,
    KnowledgeProviderError,
    KnowledgeRetriever,
    RetrievalQuery,
    RetrievalResult,
    RetrievalTraceResult,
    RetrievalTraceStage,
)
from packages.knowledge.entity_links import anchored_subset, linked_subset
from packages.knowledge.evidence_set import EvidenceSetSelector
from packages.knowledge.multihop_strategies import (
    Tier3RouteDecision,
    Tier3SemanticRouter,
    gather_scoped,
    parallel_route_and_retrieve,
    parse_subquestions,
    round_robin_rerank,
    should_select,
)
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ResolvedModelExecutionPlan,
    ResolvedModelGenerator,
)
from packages.model_gateway.errors import (
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
)


def _fallback_reason(exc: Exception) -> str:
    if isinstance(exc, AgentHubError) and exc.code != "AGENT_CONTEXT_BUDGET_EXCEEDED":
        raise exc
    if isinstance(exc, ModelGatewayError) and exc.code in {
        ModelGatewayErrorCode.AGENT_VERSION_MODEL_BINDING_INVALID,
        ModelGatewayErrorCode.MODEL_TARGET_FORBIDDEN,
        ModelGatewayErrorCode.MODEL_AUTH_FAILED,
        ModelGatewayErrorCode.MODEL_PROFILE_DISABLED,
    }:
        raise exc
    # Tool receipts can reach the model. Adapter-supplied exception attributes
    # and subclass names are not trusted telemetry labels.
    if isinstance(exc, AgentHubError):
        return "AGENT_CONTEXT_BUDGET_EXCEEDED"
    if isinstance(exc, ModelGatewayError):
        return (
            exc.code.value if isinstance(exc.code, ModelGatewayErrorCode) else "ModelGatewayError"
        )
    if isinstance(exc, TimeoutError):
        return "TimeoutError"
    return "JSONDecodeError" if isinstance(exc, json.JSONDecodeError) else "ValueError"


def _timeout():
    remaining = remaining_call_seconds()
    if remaining is not None and remaining <= 0.1:
        raise TimeoutError
    return asyncio.timeout(None if remaining is None else remaining - 0.1)


def _usage(attempt, response):
    attempt["usage"] = asdict(response.usage) if response.usage is not None else None
    attempt["cost"] = asdict(response.cost_estimate) if response.cost_estimate is not None else None


class _AccountedSelectorGateway:
    def __init__(self, gateway: ResolvedModelGenerator):
        self.gateway = gateway

    async def generate_resolved(
        self,
        context: WorkspaceExecutionContext,
        plan: ResolvedModelExecutionPlan,
        request: ModelRequest,
        *,
        source: str = "complementary_selector",
    ) -> ModelResponse:
        # Prepared gateways can reject a call before provider dispatch. Start the
        # ledger entry at their hook, never by retrying a failed invocation.
        generate = self.gateway.generate_resolved
        with ExitStack() as stack:
            attempt = None

            async def dispatched():
                nonlocal attempt
                if attempt is not None:
                    raise ValueError("multiple selector attempts")
                attempt = stack.enter_context(
                    auxiliary_model_attempt(
                        source=source,
                        provider=plan.primary.provider,
                        model=plan.primary.model,
                    )
                )

            kwargs = {}
            if "before_provider_attempt" in inspect.signature(generate).parameters:
                kwargs["before_provider_attempt"] = dispatched
            else:
                await dispatched()
            try:
                response = await generate(context, plan, request, **kwargs)
            except (Exception, asyncio.CancelledError) as exc:
                if attempt is not None:
                    timeout = isinstance(exc, (asyncio.CancelledError, TimeoutError)) or (
                        isinstance(exc, ModelGatewayError)
                        and exc.code == ModelGatewayErrorCode.MODEL_TIMEOUT
                    )
                    attempt["attempt_status"] = "UNKNOWN_TIMEOUT" if timeout else "FAILED"
                    if isinstance(exc, EmptyModelResponseError) and exc.response is not None:
                        _usage(attempt, exc.response)
                raise
            if attempt is None:
                raise RuntimeError("selector gateway skipped dispatch callback")
            _usage(attempt, response)
            attempt["attempt_status"] = "SUCCEEDED"
            return response


class EvidenceSetKnowledgeRetriever:
    """Select a joint subset, preserving BGE order and every original source DTO.

    This is the frozen rank-order method, not the reading-order diagnostic.
    Direct compositions propagate failures. Published tool opt-ins explicitly
    recover the original scoped ranking without repeating the retrieval or model call.
    """

    def __init__(
        self,
        retriever: KnowledgeRetriever,
        selector: EvidenceSetSelector | None,
        *,
        product_fallback: bool = False,
        strategy: str = "complementary_v1",
        allow_anchor_swap: bool = True,
    ) -> None:
        self.retriever, self.selector = retriever, selector
        self.product_fallback = product_fallback
        self.strategy = strategy
        self.allow_anchor_swap = allow_anchor_swap

    @classmethod
    def for_product(
        cls,
        retriever: KnowledgeRetriever,
        binding: tuple[ResolvedModelGenerator, ResolvedModelExecutionPlan] | None,
        context: WorkspaceExecutionContext,
        *,
        input_constraints: Mapping[str, object] | None = None,
        strategy: str = "complementary_v1",
        allow_anchor_swap: bool = True,
    ) -> EvidenceSetKnowledgeRetriever:
        selector = None
        if strategy in LOCAL_EVIDENCE_SELECTORS and binding is not None:
            raise ValueError("Local evidence selection has no auxiliary model")
        if binding is not None:
            gateway, plan = binding
            if str(plan.primary.workspace_id) != context.workspace_id:
                raise ValueError("selector workspace differs from authorized tool workspace")
            selector = EvidenceSetSelector(
                _AccountedSelectorGateway(gateway),
                ResolvedModelExecutionPlan(
                    replace(plan.primary, max_tokens=min(256, plan.primary.max_tokens))
                ),
                input_constraints=input_constraints,
            )
        return cls(
            retriever, selector, product_fallback=True, strategy=strategy,
            allow_anchor_swap=allow_anchor_swap,
        )

    async def retrieve_with_trace(
        self, context: WorkspaceExecutionContext, query: RetrievalQuery
    ) -> RetrievalResult:
        if self.strategy in ("per_hop_rerank", "tier3_adaptive", "anchored_per_hop"):
            results = await self.retrieve_adaptive(
                context, [query], asyncio.Semaphore(1), selector=self.strategy
            )
            return results[0]
        pool = await self._pool(context, query)
        reason = None
        if self.strategy == "adaptive_complementary":
            try:
                if not should_select(query.text, pool.evidence):
                    reason = "adaptive_threshold_not_met"
            except ValueError:
                reason = "strategy_fallback:ValueError"
        return await self._finish(context, query, pool, selector_name=self.strategy, reason=reason)

    async def _pool(self, context, query):
        if (
            type(query.final_top_k) is not int
            or not 1 <= query.final_top_k <= MAX_EVIDENCE_ITEMS
            or type(query.candidate_top_k) is not int
            or not 1 <= query.candidate_top_k <= MAX_SELECTION_CANDIDATES
            or type(query.context_budget_bytes) is not int
            or not 2 <= query.context_budget_bytes <= 64000
            or query.evidence_projection is not None
        ):
            raise ValueError(
                "joint evidence selection requires its bounded original-record profile"
            )
        # Fetch only the original candidate budget, under the SAME query/snapshot/floor.
        # No final consumer budget is applied until joint subset selection.
        return await self.retriever.retrieve_with_trace(
            context,
            replace(
                query,
                final_top_k=query.candidate_top_k,
                context_budget_bytes=None,
                validate_entity_pool=self.strategy in LOCAL_EVIDENCE_SELECTORS
                or query.validate_entity_pool,
            ),
        )

    async def _complete(self, context, messages, source, tokens):
        primary = self.selector.plan.primary
        plan = ResolvedModelExecutionPlan(
            replace(primary, max_tokens=min(tokens, primary.max_tokens))
        )
        admitted = self.selector.budget(plan).admit(
            messages, categories=(ContextCategory.SYSTEM_PROMPT, ContextCategory.CURRENT_USER_TASK)
        )
        if admitted.messages != messages:
            raise ValueError("incomplete routing context")
        response = await self.selector.gateway.generate_resolved(
            context, plan, ModelRequest(messages=messages), source=source
        )
        if (
            response.model != primary.model
            or response.tool_calls
            or not isinstance(response.content, str)
        ):
            raise ValueError("invalid routing response")
        return response.content

    async def retrieve_adaptive(
        self, context, queries, semaphore, *, selector="tier3_adaptive", per_hop_complementary=True
    ):
        """One route and at most one decomposition per authorized tool invocation."""
        if not queries:
            return ()
        question = queries[0].text

        async def fetch(query):
            async with semaphore:
                return await self._pool(context, query)

        async def retrieve(_question):
            return await gather_scoped(*(fetch(query) for query in queries))

        async def route(text):
            if self.selector is None:
                return None, "unconfigured"
            if not unpriced_auxiliary_calls_allowed():
                return None, "cost_budget_unpriced_selector"
            if selector in ("per_hop_rerank", "anchored_per_hop"):
                return Tier3RouteDecision(3, "R6b", "3", 0.0), None
            try:
                async with _timeout():
                    started = time.perf_counter()
                    messages = tuple(ModelMessage(**m) for m in Tier3SemanticRouter.messages(text))
                    raw = await self._complete(context, messages, "tier3_router", 16)
                    return Tier3SemanticRouter.decision(raw, started), None
            except (TimeoutError, ValueError, ModelGatewayError, AgentHubError) as exc:
                return None, _fallback_reason(exc)

        (decision, reason), pools = await parallel_route_and_retrieve(
            question, route_fn=route, retrieve_fn=retrieve
        )
        fallback_stage = "router" if reason else None
        hops = ()
        reranker = getattr(getattr(self.retriever, "components", self.retriever), "reranker", None)
        if decision and decision.tier == 3 and any(pool.evidence for pool in pools):
            if reranker is None:
                reason = "reranker_unavailable"
                fallback_stage = "hop_rerank"
            else:
                try:
                    async with _timeout():
                        raw = await self._complete(
                            context,
                            (
                                ModelMessage(
                                    "system",
                                    "Split the question into 2 to 4 distinct retrieval "
                                    "subquestions. Return only a JSON array of strings.",
                                ),
                                ModelMessage("user", question),
                            ),
                            "tier3_decomposition",
                            256,
                        )
                        hops = parse_subquestions(raw)
                except (TimeoutError, ValueError, ModelGatewayError, AgentHubError) as exc:
                    reason = _fallback_reason(exc)
                    fallback_stage = "decomposition"

        async def finish(query, pool):
            async with semaphore:
                return await self._finish(
                    context,
                    query,
                    pool,
                    selector_name=selector,
                    decision=decision,
                    reason=reason,
                    fallback_stage=fallback_stage,
                    hops=hops,
                    reranker=reranker,
                    per_hop_complementary=per_hop_complementary,
                )

        return await gather_scoped(*(finish(q, p) for q, p in zip(queries, pools, strict=True)))

    async def _finish(
        self,
        context,
        query,
        pool,
        *,
        selector_name="complementary_v1",
        decision=None,
        reason=None,
        fallback_stage=None,
        hops=(),
        reranker=None,
        per_hop_complementary=True,
    ):
        started = time.perf_counter()
        plan = None
        ranked = pool.evidence
        candidates = ranked
        direct = decision is not None and decision.tier == 1
        local = selector_name in LOCAL_EVIDENCE_SELECTORS
        local_count = 0
        anchor_bits: list[int] = []
        if local:
            if (
                pool.trace.snapshot_id != query.knowledge_snapshot_id
                or "knowledge_run" not in context.permissions
                or len(candidates) > query.candidate_top_k
                or len({item.chunk_id for item in candidates}) != len(candidates)
                or any(
                    item.chunk_id in query.excluded_chunk_ids
                    or item.metadata.get("workspace_id", context.workspace_id)
                    != context.workspace_id
                    or item.metadata.get("snapshot_id", pool.trace.snapshot_id)
                    != pool.trace.snapshot_id
                    or item.metadata.get("knowledge_base_id", query.knowledge_base_id)
                    != query.knowledge_base_id
                    for item in candidates
                )
            ):
                raise KnowledgeProviderError("KNOWLEDGE_EVIDENCE_WITHDRAWN", "Source unavailable.")
            if (
                query.final_top_k != 4 or len(candidates) <= 4
                or (selector_name == "anchored_links_v1" and not self.allow_anchor_swap)
            ):
                reason = "local_profile_not_applicable"
                fallback_stage = "selection"
        elif self.product_fallback and self.selector is None:
            reason = "unconfigured"
            fallback_stage = "configuration"
        elif self.product_fallback and not unpriced_auxiliary_calls_allowed():
            reason = "cost_budget_unpriced_selector"
            fallback_stage = "cost_budget"
        elif reason and not fallback_stage:
            fallback_stage = "adaptive_threshold"
        if not reason and not direct and not local:
            if self.selector is None:
                raise ValueError("selector is missing")
            stage = "hop_rerank" if hops and candidates else "selector"
            try:
                async with _timeout() if self.product_fallback else asyncio.timeout(None):
                    if hops and candidates and selector_name == "anchored_per_hop":
                        candidates = await asyncio.to_thread(
                            round_robin_rerank,
                            reranker,
                            hops,
                            candidates,
                            limit=query.final_top_k,
                            protect_baseline=True,
                        )
                    elif hops and candidates:
                        candidates = await asyncio.to_thread(
                            round_robin_rerank, reranker, hops, candidates, limit=12
                        )
                    if selector_name == "anchored_per_hop" or (
                        selector_name == "per_hop_rerank" and not per_hop_complementary
                    ):
                        ranked = candidates
                        direct = True
                    else:
                        stage = "selector"
                        plan = await self.selector.select(
                            context, query.text, candidates, max_items=query.final_top_k
                        )
            except KnowledgeProviderError:
                if not hops:
                    raise
                reason = "reranker_failed"
                fallback_stage = stage
            except (TimeoutError, ValueError, ModelGatewayError, AgentHubError) as exc:
                if not self.product_fallback:
                    raise
                reason = _fallback_reason(exc)
                fallback_stage = stage
        hop_order = bool(hops and not reason and (direct or plan is not None))
        if plan is not None:
            originals = {item.chunk_id: item for item in candidates}
            if (
                len(plan.rank_order) > query.final_top_k
                or len({item.chunk_id for item in plan.rank_order}) != len(plan.rank_order)
                or any(item != originals.get(item.chunk_id) for item in plan.rank_order)
            ):
                raise ValueError("selected evidence differs from authorized original candidates")
            chosen_ids = {item.chunk_id for item in plan.rank_order}
            # In Tier 3 the candidate order already encodes the per-hop quotas.
            ranked = tuple(item for item in candidates if item.chunk_id in chosen_ids)

        def budgeted(items):
            return select_budgeted_records(
                [asdict(item) for item in items],
                max_bytes=query.context_budget_bytes,
                max_items=query.final_top_k,
            )

        records = budgeted(ranked)
        if local and not reason:
            # A byte skip, a short selection or backfill preserves the exact
            # baseline. Never trust compact text cost for final admission.
            original = tuple(item.chunk_id for item in candidates[:4])
            if tuple(r["chunk_id"] for r in records) == original:
                chosen = linked_subset(query.text, candidates, cap=query.context_budget_bytes)
                picked = budgeted(chosen)
                if len(picked) == 4:
                    if selector_name == "anchored_links_v1":
                        chosen = anchored_subset(
                            query.text,
                            candidates,
                            chosen,
                            fits=lambda rows: len(budgeted(rows)) == 4,
                            on_selection=anchor_bits.append,
                        )
                        if chosen == candidates[:4]:
                            reason = "anchor_preserved"
                            fallback_stage = "selection"
                        else:
                            picked = budgeted(chosen)
                    if not reason:
                        ranked, records = chosen, picked
                        local_count = 4
            if not local_count and not reason:
                reason = "original_budget_preserved"
                fallback_stage = "budget"
        if selector_name == "anchored_per_hop" and hop_order:
            # A byte skip can make a later original the first usable source.
            # Keep the exact baseline (including backfill) in that case.
            baseline = budgeted(pool.evidence)
            if len(records) < len(ranked) or [r["chunk_id"] for r in baseline] != [
                item.chunk_id for item in pool.evidence[: query.final_top_k]
            ]:
                ranked, records = pool.evidence, baseline
                hop_order = False
                fallback_stage = "budget"
        kept_ids = {r["chunk_id"] for r in records}
        evidence = tuple(item for item in ranked if item.chunk_id in kept_ids)
        # No overlap pass here: the underlying scoped pool was already admitted.
        # Mirror the byte selector's stopping point without serializing again.
        outcomes = {item.chunk_id: "hop_limit" for item in pool.evidence}
        if plan is not None or local_count:
            outcomes.update(dict.fromkeys((item.chunk_id for item in candidates), "selector"))
        admitted = 0
        for item in ranked:
            if item.chunk_id in kept_ids:
                outcomes[item.chunk_id] = "admitted"
                admitted += 1
            else:
                outcomes[item.chunk_id] = (
                    "count_limit" if admitted >= query.final_top_k else "budget"
                )
        # The tool forwards evidence_set.metadata. Keep these diagnostics out of
        # model input; pool_outcomes follows the base retriever's admitted_ranks.
        flow = {
            **(pool.trace.fusion.metadata or {}),
            "evidence_set": {
                "pool_outcomes": [outcomes[item.chunk_id] for item in pool.evidence],
                "admitted_document_count": len({item.document_id for item in evidence}),
                "fallback_stage": fallback_stage,
                "hop_count": len(hops),
            },
        }
        elapsed = (time.perf_counter() - started) * 1000
        return RetrievalResult(
            evidence,
            replace(
                pool.trace,
                fusion=replace(pool.trace.fusion, metadata=flow),
                total_latency_ms=pool.trace.total_latency_ms + elapsed,
                evidence_set=RetrievalTraceStage(
                    elapsed,
                    tuple(
                        RetrievalTraceResult(
                            item.chunk_id,
                            i,
                            item.rerank_score
                            if item.rerank_score is not None
                            else item.retrieval_score,
                        )
                        for i, item in enumerate(evidence, 1)
                    ),
                    {
                        "candidate_count": len(pool.evidence),
                        "selected_count": len(plan.rank_order) if plan is not None else local_count,
                        **(
                            {
                                "selector": selector_name,
                                "status": "fallback"
                                if reason
                                else "direct"
                                if direct
                                else "selected",
                                **(
                                    {
                                        "tier": decision.tier,
                                        "arm": decision.arm,
                                        "route_defaulted": decision.defaulted,
                                    }
                                    if decision
                                    else {}
                                ),
                            }
                            if self.product_fallback
                            else {}
                        ),
                        **({"reason": reason} if reason else {}),
                        "admitted_count": len(evidence),
                        **({"anchor_bits": anchor_bits[0]} if anchor_bits else {}),
                        "order": "per_hop_rerank" if hop_order else "original_relevance",
                    },
                ),
            ),
        )
