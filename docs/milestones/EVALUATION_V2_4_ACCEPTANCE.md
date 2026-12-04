# Evaluation V2-4 Acceptance — Judge Calibration & Budget (D05/D11)

Status: IN PROGRESS. Calibration **infrastructure** is built; requiring human-labeled
calibration data is an **external resource blocker** for judge acceptance (not for the code).

## Sub-stage results

| Sub-stage | Scope | Status | Evidence |
|---|---|---|---|
| V2-4a | Rubric versions + calibration run models | **DONE** | `evaluation_rubric_versions` + `evaluation_judge_calibration_runs` (migration 0074; DRAFT→LABELING→ADJUDICATED→CALIBRATED/REJECTED state column), immutable rubric versions |
| V2-4b | double-blind labeling + adjudication | BLOCKED (external) | requires human labelers; tables ready |
| V2-4c | Judge agreement / calibration metrics | **DONE** | `calibration/metrics.py`: agreement, Cohen's κ, macro-F1, error-pass rate (NA on empty); 4 unit tests |
| V2-4d | position / family bias tests | TODO | needs judge runs |
| V2-4e/f | CalibrationReport + judge admission gate | TODO | report_hash binding + admission rule (κ≥0.6, macro-F1≥0.8 initial) |
| V2-4g | SEMANTIC_JUDGE into profile | TODO | only after calibration; diagnostic until then |
| V2-4h | judge cost/budget | PARTIAL | reuse existing pricing/ModelCallAttempt; unified budget next |

## Blockers

- Human-labeled calibration sets (research + customer service) are required before any
  SEMANTIC_JUDGE can become a REQUIRED scorer. Until then it stays DIAGNOSTIC only.
- Judge provider credentials/cost for calibration runs are external.

## Verification

```
pytest tests/unit/test_eval_calibration_metrics_v24.py -q      # 4 pass
alembic upgrade head && alembic check
```
