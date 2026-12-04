# ADR-017: Judge calibration is a prerequisite for required semantic scorers (D05)

- Status: Proposed (V2-0 records the decision; implementation in V2-4)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §5 (D05)
- Related: ADR-015

## Context

`FrozenJudgeProfile`/`FrozenJudgeEnsemble` exist, but multiple judges agreeing is not
evidence of correctness. A semantic judge used as a REQUIRED gate without human-calibrated
validation can silently pass or fail a release.

## Decision

A semantic judge may be a REQUIRED scorer only after a versioned **JudgeCalibrationRun**
binds judge config/rubric/domain/language/profile, human-label version, and method version,
with a separate calibration-dev vs calibration-holdout split and at least sampled double
blind labeling + adjudication. Reported metrics: accuracy, macro-F1, error-pass rate, Cohen/
weighted κ, Spearman, MAE, CI, judge disagreement, position/family bias, unknown rate.
Initial gate proposal: κ≥0.6, macro-F1≥0.8 (thresholds must be approved after calibration,
not treated as universal). Until calibrated, SEMANTIC_JUDGE is DIAGNOSTIC only.

Pairwise judging randomizes and swaps positions; flips of conclusion => position-unstable,
not a hard verdict. Judge text/tool output is untrusted data, structurally delimited; judges
have no business-write tools and no agent credentials.

## Consequences

- New `rubric_versions`, `judge_calibration_runs`, review/adjudication tables; new scoring
  instances freeze `calibration_report_id/hash`.
- Judge token/cost/latency/attempt tracked separately with atomic budget reservation.
