# ADR-014: Evidence provenance is auto-derived, never user-written (D02)

- Status: Accepted (system-derived verification confirmed by product)
- Date: 2026-12-04
- Design: `docs/design/AGENTHUB_EVALUATION_DESIGN_V2.md` §2 (D02)
- Related: ADR-007 (resolved snapshot), ADR-010 (dataset reproducibility)

## Context

A single `evidence_level` enum conflates independent facts: real model inference vs mock,
real business write vs simulated, production sample vs curated, and whether the evidence is
internally consistent. Users must not be able to declare their own run "verified real".

## Decision

Model provenance as **multi-dimensional facts** derived by trusted services, then map to the
legacy level only for compatibility:

- `inference_origin` (REAL_REMOTE/REAL_LOCAL/MOCK/REPLAY/NONE/UNKNOWN/MIXED) — ModelGateway
- `data_origin` — dataset import/curation service
- `environment_origin` — EnvironmentManager / connection registry
- `execution_origin` — tool PEP / ActionRuntime / business verifier
- `evidence_integrity` (VERIFIED/INCOMPLETE/CONFLICTED/UNVERIFIED) — EvidenceVerifier
- `coverage` (planned/observed/verified per dimension)

New append-only `evaluation_evidence_records` and `evaluation_evidence_assessments` store
envelope hashes and assessment revisions. Legacy `evidence_level` becomes
`requested_evidence_level`; `verified_evidence_level` is a server-only derived projection
with **no user write path**. Historical experiments without real evidence are UNVERIFIED and
are never backfilled to a higher level. Judge/embedding calls never raise the agent's
inference-origin level.

## Consequences

- Gate adds `require_verified` (default true for new policies), `required_dimensions`,
  `min_verified_coverage`. Empty/conflicted/mixed stays UNKNOWN/MIXED, never auto-upgraded.
- A failed call still proves a real call happened but not a successful response.
- Coverage denominator is planned applicable trials; missing evidence cannot be silently
  dropped from the denominator.

## Alternatives rejected

- A single monotonic truth scale: cannot express "real model in simulated business env".
- Accepting user-supplied provider names / production-source flags: untrusted.
