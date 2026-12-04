# ADR-020: Online evaluation observes existing traffic first; no auto-rollback (D08)

- Status: Proposed (V2-0 records the decision; implementation in V2-6)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §8 (D08)
- Related: `packages/evaluation/online_experiment.py`

## Context

Online comparison is not the same service as online scoring. Production has no gold answers;
reference-based scorers cannot compute real accuracy. Enabling automatic traffic shifts or
auto-rollback on unvalidated online scores risks business impact.

## Decision

MVP observes existing production requests only (never re-executes the agent). Pipeline:
durable terminal event -> transactional outbox -> deterministic `OnlineSamplePolicy`
(immutable, `HMAC(salt, ids) mod 10000 < rate*10000`, session/thread clustered) -> redacted
trace/evidence snapshot -> **reference-free** online scorers -> windowed metrics/alert/review
queue -> reviewed DRAFT regression sample -> published DatasetVersion -> offline eval -> gate
-> authorized activation.

Serving is never blocked by online scoring; no sync Judge in request path; sensitive
workspaces default to no external Judge. Only proxy/observed quality is claimed for tasks
without independent business evidence. Alerts separate quality regression / infra error /
coverage drop / cost spike / safety incident. Rollout is manual review -> suggested rollback;
guarded A/B and auto-rollback come later with min samples, independent safety trigger,
reversible action, cooldown, approval and audit.

## Consequences

- Online reference-based scorers return NOT_APPLICABLE; oversampled strata record inclusion
  probability so they are not mistaken for population failure rate.
- Unique `(workspace_id, policy_version_id, run/session_id, score_revision)`; outbox replay is
  idempotent and never double-bills.
