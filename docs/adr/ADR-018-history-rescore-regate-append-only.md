# ADR-018: Historical re-score / re-gate are append-only (D06)

- Status: Proposed (V2-0 records the decision; implementation in V2-5)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §6 (D06)
- Related: ADR-015, ADR-014; FIX-14/20 (`method_version`, `release_gate_v2`)

## Context

Changing a scorer/profile or gate method must not mutate historical results. The current
`release_gate_decisions.method_version` (release_gate_v2) and FIX-14/20 hash binding are the
foundation; re-scoring/gating must build on them, not re-fix them.

## Decision

Distinguish three operations, none overwriting history:

- REEXECUTE: new ExperimentRun (new agent execution).
- RESCORE: new `evaluation_scoring_runs` from saved legal evidence + a new profile (new
  MetricSnapshot revision).
- REGATE: new gate decision from a fixed comparison/assessment + new gate policy/method
  (`supersedes_decision_id` links, never replaces).

Gate decision identity includes comparison_id, policy_version_id, gate_method_version,
evidence_assessment_id/hash, scoring_revision; same inputs+method are idempotent; a new
method may add a new decision for the same comparison. Historical rows (NULL method_version)
retain the legacy hash formula; unknown method versions are rejected. If/where a row is
marked v2 but not bound under the new hash schema, identify it explicitly (schema_version/
migration) rather than assuming all v2 use the new algorithm.

## Consequences

- Old decisions remain viewable but do not automatically authorize a new activation.
- Missing original evidence => the re-score is NOT_AVAILABLE; never fabricate real calls or
  bypass redaction to re-score.
