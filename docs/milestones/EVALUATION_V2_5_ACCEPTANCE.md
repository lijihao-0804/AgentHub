# Evaluation V2-5 Acceptance — History & Release Governance (D06/D10)

Status: IN PROGRESS. Re-score append-only foundation done; re-gate + HOLDOUT budget next.

## Sub-stage results

| Sub-stage | Scope | Status | Evidence |
|---|---|---|---|
| V2-5a | append-only re-score (`evaluation_scoring_runs`) | **DONE** | migration 0075 `evaluation_scoring_runs` (revision + supersedes, states PENDING/COMPLETED/FAILED); `ScoringRunService.create_rescore` refuses missing evidence (`EVALUATION_RESCORE_EVIDENCE_MISSING`), increments revision, never mutates prior rows. Real-PG test. |
| V2-5b | re-gate + decision version binding | **DONE (service, real-PG)** | constraint extended to method_version (m0077); `regate_decision_identity` + `validate_gate_method_version`; `EvaluationReleaseGateService.regate` creates a NEW decision (supersedes prior, binds assessment/scoring_run, new decision_hash) without overwriting history; idempotent for identical inputs+method; `_verify_decision_hash` validates REGATE hashes. Real-PG integration: v1 unchanged, v2 supersedes, repeat returns same id. |
| V2-5c | HOLDOUT exposure budget + pre-registration | **DONE (budget)** | `evaluation_holdout_budgets` (migration 0076) + `HoldoutBudgetService`: atomic `used+amount<=max` UPDATE; exhaustion → `EVALUATION_HOLDOUT_BUDGET_EXHAUSTED`, missing config → `...NOT_CONFIGURED`. Real-PG test (2 allowed, 3rd rejected, separate cycle). Pre-registration/access-control UI next. |
| V2-5d | gate checks verified evidence + scoring revision | PARTIAL | gate `require_verified` (V2-2g) + decision columns ready; wire fixed assessment id/hash at decision creation next |

## Rules

- History is append-only; re-score/re-gate create new rows, never overwrite. Historical NULL
  method_version keeps legacy hash; unknown method rejected.
- Missing original evidence → RESCORE not allowed (no fabricated results).

## Verification

```
AGENTHUB_TEST_DATABASE_URL=... pytest tests/integration/test_eval_scoring_runs_v25.py -q
alembic upgrade head && alembic check
```
