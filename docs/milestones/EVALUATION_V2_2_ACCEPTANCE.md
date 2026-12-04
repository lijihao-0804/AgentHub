# Evaluation V2-2 Acceptance — Trusted Evidence (D02)

Status: IN PROGRESS. Real PostgreSQL integration + pure verifier unit tests; no mock-as-real.

## Sub-stage results

| Sub-stage | Scope | Status | Evidence |
|---|---|---|---|
| V2-2a | Evidence Record + Assessment models/migration | **DONE** | `packages/evaluation/evidence/models.py`; migration `0072` (append-only records, immutable assessment revisions); alembic check clean |
| V2-2e | EvidenceVerifier + auto-derived level | **DONE** | `verifier.py` derives inference/data/environment/execution/integrity dims; JUDGE calls never upgrade agent inference; mock agent + real judge → not REAL_PROVIDER; missing MODEL_ATTEMPT → INCOMPLETE; hash mismatch → CONFLICTED. Unit tests (5). |
| V2-2f | Coverage/completeness + server-derived verified | **DONE (core)** | `EvidenceService.assess_run` computes facts_hash/assessment_hash, revision + supersedes, coverage; `record_fact` has **no** verified-level parameter (no user write path). Integration tests (3): real model → REAL_PROVIDER, revision supersede, dedup idempotent, mock+judge not upgraded. |
| V2-2g | Release Gate `require_verified` binding | **DONE** | `release_gate._evaluate_evidence_verification` + policy keys `require_verified`/`required_dimensions`/`min_verified_coverage`; `_evaluate(assessment=...)` adds an `evidence_verification` rule (missing assessment→INCONCLUSIVE, integrity!=VERIFIED→FAIL, dimension mismatch→FAIL, coverage<min→INCONCLUSIVE). 8 unit tests + m7f/ae3 regressions green. Full gate wiring to a fixed assessment id/hash at decision creation is next (V2-5 regate). |
| V2-2h | API/UI | **DONE (read-only API)** | `GET /experiment-runs/{run_id}/evidence` and `/evidence-assessments` (EVALUATION_READ/MANAGE/workspace_read); no verified write path. UI later with platform UI phase. app import smoke ok |

## Rules enforced

- `requested_evidence_level` (user expectation) is separate from server-derived
  `verified_evidence_level`; the latter has no user write path.
- Empty/INCOMPLETE/CONFLICTED never auto-upgrades; MIXED/UNKNOWN preserved.
- Evidence envelope hashed with canonical JSON; records append-only; assessments versioned
  with `revision`/`supersedes_id`.

## Verification

```
pytest tests/unit/test_eval_evidence_verifier_v22.py -q      # 5 pass
AGENTHUB_TEST_DATABASE_URL=... pytest tests/integration/test_eval_evidence_v22.py -q  # 3 pass
alembic upgrade head && alembic check
```
