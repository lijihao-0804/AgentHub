# ADR-015: Composite scoring via Scorer Registry + EvaluationProfileVersion + Reducer (D03)

- Status: Proposed (V2-0 records the decision; implementation starts V2-3)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §3 (D03)
- Related: ADR-010, ADR-014, ADR-016

## Context

Today `task_success` is a per-category evaluator output and there is no immutable, per-scenario
scoring plan. Mixing hard task success, soft quality, safety and operational metrics into one
average lets a high quality score compensate for a hard failure.

## Decision

Introduce a **Scorer Registry** (typed `ScorerSpec`), an immutable
**EvaluationProfileVersion** (scorers DAG + roles + weights + thresholds + missing policy +
evidence requirements), and a deterministic **Reducer**. Scoring yields three separate
results: `task_success` (binary/undecidable), `quality_score` (soft, may be partial), and
`safety_verdict` (independent hard gate). `operational_metrics` (latency/tokens/cost/retry/
recovery/coverage) are reported separately and never blended into quality.

Roles per metric: REQUIRED / SAFETY / QUALITY / DIAGNOSTIC / OPERATIONAL. Reducer: any known
hard fail => FAIL; no hard fail but required evidence missing/unavailable => INCONCLUSIVE;
all applicable hard passes (+ optional soft threshold) => PASS; NOT_APPLICABLE only by a
predefined applicability rule, never "because execution failed". Weights sum to 1 in the
applicable set; missing applicable scores are NOT renormalized (quality_score=NOT_AVAILABLE
with bounds+coverage).

`EvaluatorRegistry`/`MetricValue`/`MetricSnapshot` are preserved. Existing category
evaluators become a versioned `LEGACY` profile adapter. Every profile/scorer is versioned and
frozen into the ExperimentSpec; Baseline/Candidate share the same profile hash per case.

## Consequences

- New tables (`evaluation_profiles`, `evaluation_profile_versions`) are additive/immutable;
  scoring results may extend MetricValue with verdict/coverage but never change old meaning.
- Re-scoring uses `evaluation_scoring_runs` (append-only), never overwriting snapshots.
- Thresholds may only be in `[0,1]` for bounded scorers; finite values enforced.
