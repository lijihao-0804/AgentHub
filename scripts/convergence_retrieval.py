"""Offline paired retrieval check: python -B -X utf8 -m scripts.convergence_retrieval.

One synthetic snapshot, deterministic local encoders/reranker and in-memory storage.
Production hybrid retrieval, per-hop round robin and compact evidence admission.
Use --anchored for the opt-in protected ordering. Default retains the original loss.
Semicolons supply local subquestions, not a learned router. Model counts are read
at a recording model boundary after ContextBudgetPolicy, never provider receipts.
Shared encoding/recall latency is recorded once per question, arm times are extra.
"""

import asyncio
import hashlib
import json
from collections import Counter
from time import perf_counter_ns
from types import SimpleNamespace
from uuid import UUID

from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
)
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.knowledge.adapters.fakes import (
    DeterministicFakeDenseEmbedder,
    DeterministicFakeReranker,
    DeterministicFakeSparseEncoder,
)
from packages.knowledge.contracts import KnowledgeProviderError, RetrievalQuery, VectorSearchHit
from packages.knowledge.evidence_plan import assemble_evidence_plan, validate_evidence_view
from packages.knowledge.evidence_records import (
    EvidenceAdmission,
    evidence_record,
    evidence_reference,
)
from packages.knowledge.multihop_strategies import parse_subquestions, round_robin_rerank
from packages.knowledge.retrieval import HybridKnowledgeRetriever
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelToolCall

WS, KB, SNAP = (UUID(int=i) for i in (1, 2, 3))
CHUNKS = {
    "a1": (1, "atlas launch permit office is delta"),
    "a2": (1, "atlas launch permit checklist and filing hours"),
    "a3": (1, "atlas launch permit office forms"),
    "b1": (2, "delta fee is twelve credits"),
    "c1": (3, "harbor gate opens at noon"),
    "d1": (4, "orchid returns through harbor gate"),
    "e1": (5, "lunar guide cites polar station"),
    "f1": (6, "polar station altitude is three kilometers"),
    "g1": (7, "orchid catalog archive. " + "appendix " * 90),
    "h1": (8, "lunar station permits use the west gate"),
}
QUESTIONS = (
    "atlas launch permit office; delta fee",
    "lunar guide; polar station altitude",
    "orchid returns; harbor gate opens",
    "atlas launch permit office; harbor gate",
    "delta fee",
    "orchid catalog archive",
    "harbor gate; harbor gate",
    "lunar station permits",
    "lunar guide; station permits excluding altitude",
)
# Supporting chunks, grouped by document only at scoring time.
GOLD = (
    ("a1", "b1"),
    ("e1", "f1"),
    ("d1", "c1"),
    ("a1", "c1"),
    ("b1",),
    ("g1",),
    ("c1",),
    ("h1",),
    ("e1", "h1"),
)
STAGES = ("recall", "rerank", "budget", "model")
CONTEXT = WorkspaceExecutionContext(
    organization=OrganizationContext(
        principal=PrincipalContext(request_id="synthetic", trace_id="synthetic"),
        organization_id=str(UUID(int=4)),
        org_role="MEMBER",
    ),
    workspace_id=str(WS),
    permissions=frozenset({"knowledge_run"}),
)


def _bytes(text):
    return len(text.encode("utf-8"))


def _json(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _sparse(vector):
    return dict(zip(vector.indices, vector.values, strict=True))


class _FixtureIndex:
    """Exact dot products over the same fixed rows for both retrieval branches."""

    def __init__(self):
        self.dense = DeterministicFakeDenseEmbedder(dimension=32)
        self.sparse = DeterministicFakeSparseEncoder()
        texts = [text for _, text in CHUNKS.values()]
        self.document_bytes = sum(map(_bytes, texts))
        self.vectors = self.dense.embed_documents(texts)
        self.weights = [_sparse(v) for v in self.sparse.encode_documents(texts)]
        self.dense_calls = self.sparse_calls = 0
        self.dense_bytes = self.sparse_bytes = 0

    def embed_query(self, text):
        self.dense_calls += 1
        self.dense_bytes += _bytes(text)
        return self.dense.embed_query(text)

    def encode_query(self, text):
        self.sparse_calls += 1
        self.sparse_bytes += _bytes(text)
        return self.sparse.encode_query(text)

    @staticmethod
    def _hits(scores, limit):
        ranked = sorted(zip(CHUNKS, scores, strict=True), key=lambda pair: (-pair[1], pair[0]))
        return tuple(VectorSearchHit(k, v, {"chunk_id": k}) for k, v in ranked[:limit])

    def dense_search(self, query, *, scope, limit):
        return self._hits(
            (sum(x * y for x, y in zip(query, v, strict=True)) for v in self.vectors), limit
        )

    def sparse_search(self, query, *, scope, limit):
        terms = _sparse(query)
        return self._hits(
            (sum(v.get(k, 0) * w for k, w in terms.items()) for v in self.weights), limit
        )


class _FixtureRetriever(HybridKnowledgeRetriever):
    """Replace just the database lookups for the single synthetic scope."""

    async def _snapshot_scope(self, session, context, query):
        if (context.workspace_id, query.knowledge_base_id, query.knowledge_snapshot_id) != (
            str(WS),
            str(KB),
            str(SNAP),
        ):
            raise ValueError("invalid synthetic scope")
        return WS, KB, tuple(sorted({str(UUID(int=100 + n)) for n, _ in CHUNKS.values()}))

    async def _load_chunks(self, session, *, chunk_ids, **kwargs):
        rows = {}
        for key in chunk_ids:
            doc, text = CHUNKS[key]
            rows[key] = (
                SimpleNamespace(
                    chunk_id=key,
                    text=text,
                    locator={},
                    ordinal=0,
                    normalized_content_hash=hashlib.sha256(text.encode()).hexdigest(),
                ),
                SimpleNamespace(
                    id=UUID(int=doc),
                    name=key[0],
                    effective_date=None,
                    superseded_by_document_id=None,
                ),
                SimpleNamespace(id=UUID(int=100 + doc)),
            )
        return rows


def _record_request(request: ModelRequest):
    """Local model double. Only complete compact items in the delivered request count."""
    for message in request.messages:
        if message.role == "tool" and message.name == "search_knowledge" and message.content:
            view = json.loads(message.content)
            if validate_evidence_view(view):
                return view["results"]
    return []


def _deliver(question, ranked, *, budget, cap, receiver):
    plan = assemble_evidence_plan(
        [evidence_record(item, snapshot_id=str(SNAP)) for item in ranked],
        [
            evidence_reference(item, snapshot_id=str(SNAP), knowledge_base_id=str(KB))
            for item in ranked
        ],
        budget=budget,
        estimator=_bytes,
        citation_prefix="R00001E",
        max_items=3,
        evidence_admission=EvidenceAdmission(),
        raise_on_invalid=True,
    )
    payload = _json(plan.payload) if plan else "{}"
    registry = plan.registry if plan else {}
    policy = ContextBudgetPolicy(
        profiles=[SimpleNamespace(max_context_tokens=4096, max_tokens=160)],
        config=ContextBudgetConfig(reserved_output_tokens=160, max_retrieval_tokens=cap),
    )
    admitted = policy.admit(
        (
            ModelMessage("user", question),
            ModelMessage(
                "assistant",
                tool_calls=(ModelToolCall("search_knowledge", {"query": question}, "call"),),
            ),
            ModelMessage("tool", payload, name="search_knowledge", tool_call_id="call"),
        ),
        [
            ContextCategory.CURRENT_USER_TASK,
            ContextCategory.CONVERSATION,
            ContextCategory.RAG_EVIDENCE,
        ],
        [None, "turn", "turn"],
    )
    received = tuple(receiver(ModelRequest(messages=admitted.messages)))
    original = {item["id"]: item for item in plan.payload["results"]} if plan else {}
    visible = {
        registry[item["id"]]["reference"]["chunk_id"]
        for item in received
        if item.get("id") in original and item == original[item["id"]]
    }
    kept = {entry["reference"]["chunk_id"] for entry in registry.values()}
    # Ignore renumbering, metadata noise and order changes. Only a different
    # set of delivered facts qualifies for the development comparison.
    snippets = frozenset(
        item["snippet"] for item in received if item == original.get(item.get("id"))
    )
    return (
        kept,
        visible,
        _bytes(payload) if plan else 0,
        admitted.usage.estimated_input_after,
        snippets,
    )


def _arm(question, result, *, use_hops, budget, cap, receiver, reranker, anchored=False):
    start = perf_counter_ns()
    ranked = result.evidence
    fallback = pairs = pair_bytes = 0

    class Meter:
        def rerank(self, text, candidates):
            nonlocal pairs, pair_bytes
            pairs += len(candidates)
            pair_bytes += sum(_bytes(text) + _bytes(c.text) for c in candidates)
            return reranker.rerank(text, candidates)

    if use_hops and ";" in question:
        try:
            hops = parse_subquestions(_json(question.split(";")))
            ranked = round_robin_rerank(
                Meter(), hops, ranked, limit=3, max_workers=1, protect_baseline=anchored
            )
        except (KnowledgeProviderError, ValueError, TimeoutError):
            fallback = 1
    ranked = ranked[:3]
    ranked_at = perf_counter_ns()
    kept, visible, used, estimated, snippets = _deliver(
        question, ranked, budget=budget, cap=cap, receiver=receiver
    )
    stages = (
        {hit.chunk_id for hit in result.trace.fusion.results},
        {item.chunk_id for item in ranked},
        kept,
        visible,
    )
    return (
        stages,
        snippets,
        dict(
            fallback=fallback,
            extra_rerank_pairs=pairs,
            evidence_bytes=used,
            extra_rerank_bytes=pair_bytes,
            estimated_input_tokens=estimated,
            budget_chunks=len(kept),
            model_chunks=len(visible),
            ordering_us=(ranked_at - start) // 1000,
            latency_us=(perf_counter_ns() - start) // 1000,
        ),
    )


def _score(stages, support):
    required = {CHUNKS[k][0] for k in support}
    hits = [{CHUNKS[k][0] for k in support if k in stage} for stage in stages]
    return required, hits


def _paired(left, right, support):
    required, base = _score(left, support)
    _, trial = _score(right, support)
    counts = {}
    for name, a, b in zip(STAGES, base, trial, strict=True):
        counts[name] = dict(
            base_hits=len(a),
            trial_hits=len(b),
            added=len(b - a),
            lost=len(a - b),
            net=len(b) - len(a),
            base_complete=int(a == required),
            trial_complete=int(b == required),
            gained_complete=int(a != required and b == required),
            lost_complete=int(a == required and b != required),
        )
    return len(required), counts


def _totals(rows):
    totals = {"questions": len(rows), "support_docs": sum(row["support_docs"] for row in rows)}
    for key in (
        "dense_calls",
        "sparse_calls",
        "query_encoded_bytes",
        "shared_rerank_pairs",
        "shared_rerank_bytes",
        "retrieval_us",
    ):
        totals[key] = sum(row[key] for row in rows)
    for section in (*STAGES, "base", "trial"):
        totals[section] = (
            {k: sum(row[section][k] for row in rows) for k in rows[0][section]} if rows else {}
        )
    return totals


async def evaluate(*, budget=840, cap=135, receiver=_record_request, reranker=None, anchored=False):
    index = _FixtureIndex()
    engine = _FixtureRetriever(
        session=object(),
        dense_embedder=index,
        sparse_encoder=index,
        vector_index=index,
        reranker=DeterministicFakeReranker(),
    )
    rows = []
    for question in QUESTIONS:
        before = (index.dense_calls, index.sparse_calls, index.dense_bytes + index.sparse_bytes)
        result = await engine.retrieve_with_trace(
            CONTEXT,
            RetrievalQuery(
                question,
                str(KB),
                str(SNAP),
                dense_top_k=5,
                sparse_top_k=5,
                candidate_top_k=7,
                rerank_top_k=6,
                final_top_k=6,
            ),
        )
        metrics = dict(
            dense_calls=index.dense_calls - before[0],
            sparse_calls=index.sparse_calls - before[1],
            query_encoded_bytes=index.dense_bytes + index.sparse_bytes - before[2],
            shared_rerank_pairs=len(result.trace.rerank.results),
            shared_rerank_bytes=sum(
                _bytes(question) + _bytes(CHUNKS[hit.chunk_id][1])
                for hit in result.trace.rerank.results
            ),
            shared_rerank_us=round(result.trace.rerank.latency_ms * 1000),
            fusion_us=round(result.trace.fusion.latency_ms * 1000),
            dense_us=round(result.trace.dense.latency_ms * 1000),
            sparse_us=round(result.trace.sparse.latency_ms * 1000),
            retrieval_us=round(result.trace.total_latency_ms * 1000),
        )
        arms = [
            _arm(
                question,
                result,
                use_hops=flag,
                anchored=anchored,
                budget=budget,
                cap=cap,
                receiver=receiver,
                reranker=reranker or engine.reranker,
            )
            for flag in (False, True)
        ]
        rows.append((metrics, *arms))
    report = {
        **({"strategy": "anchored_per_hop"} if anchored else {}),
        "budget_bytes": budget,
        "retrieval_cap": cap,
        "documents": len({n for n, _ in CHUNKS.values()}),
        "indexed_chunks": len(CHUNKS),
        "dense_index_count": len(index.vectors),
        "sparse_index_count": len(index.weights),
        "index_bytes_per_encoder": index.document_bytes,
        "single": [],
        "multi": [],
    }
    for i, ((metrics, (a, base_text, base), (b, trial_text, trial)), support) in enumerate(
        zip(rows, GOLD, strict=True)
    ):
        size, counts = _paired(a, b, support)
        report["single" if size == 1 else "multi"].append(
            dict(
                index=i,
                support_docs=size,
                distinct_evidence=int(base_text != trial_text),
                **metrics,
                base=base,
                trial=trial,
                **counts,
            )
        )
    report["totals"] = {group: _totals(report[group]) for group in ("single", "multi")}
    return report


def _minimum_families():
    # Repeat attempts within one family do not add independent observations.
    from scripts.ctx49_risk import upper
    from scripts.ctx50_gate import LIMITS

    tests = LIMITS["risk_tests"]
    risk = LIMITS["risk"]
    n = 1
    while upper(0, n, tests=tests) > risk:
        n += 1
    return {
        "independent_families": n,
        "risk_tests": tests,
        "target": risk,
        "upper_if_clean": upper(0, n, tests=tests),
    }


def _observations(report):
    return tuple(
        (
            row["index"],
            row["distinct_evidence"],
            tuple((row[s]["base_complete"], row[s]["trial_complete"]) for s in STAGES),
        )
        for row in sorted(report["single"] + report["multi"], key=lambda row: row["index"])
    )


async def review(*, receiver=_record_request, anchored=False):
    """Reproduce a development gap. No grant, formal data or paid model here."""
    first = await evaluate(receiver=receiver, anchored=anchored)
    repeat = await evaluate(receiver=receiver, anchored=anchored)
    observations = _observations(first)
    reasons = ["synthetic_only", "no_independent_business_validation"]
    initial_gaps = Counter()
    changed = gained = lost = 0
    for _, distinct, pairs in observations:
        changed += int(distinct)
        if not pairs[-1][0]:
            # Identify where evidence ceased being complete, even after
            # a temporary miss recovered at a subsequent stage.
            last = max((i for i, (a, _) in enumerate(pairs) if a), default=-1)
            initial_gaps[STAGES[last + 1]] += 1
        gained += int(distinct and pairs[-1] == (0, 1))
        lost += int(pairs[-1] == (1, 0))
    if observations != _observations(repeat):
        reasons.append("unstable_development_fixture")
    if not changed:
        reasons.append("no_effective_input_difference")
    if not gained:
        reasons.append("no_recovered_context")
    if lost:
        reasons.append("previously_complete_context_lost")
    return {
        **(
            {
                "strategy": first["strategy"],
                "multi_by_stage": {
                    stage: {
                        key: first["totals"]["multi"][stage][key]
                        for key in ("added", "lost", "net")
                    }
                    for stage in STAGES
                },
            }
            if anchored
            else {}
        ),
        "decision": "engineering_only",
        "reasons": reasons,
        "fixture_count": len(observations),
        "repeat_passes": 2,
        "baseline_incomplete_by_stage": dict(initial_gaps),
        "changed_evidence": changed,
        "gained_complete": gained,
        "lost_complete": lost,
        "zero_event_plan": _minimum_families(),
        "formal_exposures": 0,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", action="store_true", help="Check development readiness only")
    parser.add_argument("--anchored", action="store_true", help="Protect baseline source anchors")
    args = parser.parse_args()
    run = review if args.review else evaluate
    print(_json(asyncio.run(run(anchored=args.anchored))))
