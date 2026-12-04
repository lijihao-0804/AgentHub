# ADR-019: Retrieval scoring separates per-binding components from runtime global ranking (D07)

- Status: Proposed (V2-0 records the decision; partial fix already in FIX-17)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §7 (D07)
- Related: FIX-05, FIX-17

## Context

Multi-knowledge-base evaluation conflated three different scopes. The earlier implementation
merged bindings with `**first` metadata and sorted/concatenated ids, which distorts Top-K and
MRR. FIX-17 already replaced that with a score-ordered, order-invariant merge and preserved
per-binding `knowledge_bindings`.

## Decision

Define three explicit scopes:

- SINGLE_BINDING: score against one bound library/snapshot's real ranking.
- MULTI_BINDING_COMPONENT: score each binding independently (own rank + k); report macro/
  micro averages; never claim a global ranking.
- RUNTIME_END_TO_END: score the actual evidence set fed to the model; report global MRR/nDCG
  only if the Runtime really produces a global fused ranking.

Per binding persist kb_id/snapshot_id/hash, candidate/final ranked ids, k, config hash,
stage timing, status. Union recall is a separate metric with an explicit per-binding k or
total budget and must be order-invariant; do not use `**first` to impersonate the whole.
Cross-binding de-dup uses stable evidence identity (kb/snapshot/chunk).

## Consequences

- Global MRR is NA without a real runtime fusion; algorithm changes for eval never alter the
  production Runtime's ranking.
- Empty gold for a library is NA (not 0/1); a bindings timeout/unavailability is attributed,
  not dropped.
