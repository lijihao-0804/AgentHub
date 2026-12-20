# Wave 7.7 7A-bis Saga V4.1 Paid DEV 60×2 Acceptance Report

## Executive Summary & Gate Decision

- **Status**: **DEV COMPLETE — AUTOMATIC DEV GATE FAILED (`INDEPENDENT 60×2 NOT_RUN`)**
- **Model**: `deepseek-v4.1-flash-1214` (`temperature=0`, `enable_thinking=false`, `max_tokens=2048`)
- **Oracle**: Unified Oracle V3 (`SagaCompensationOracleV3`)
- **Deterministic PG Conformance**: `9/9 PASS` (`agenthub_saga_cancel_test`, `provider_calls=0`)
- **DEV Cost Pilot (10×2 = 20 trials)**: **PASS** — `86` settled attempts, `¥0.379752` (projected `¥2.278512` ≤ `¥4.00` cap)
- **Full DEV 60×2 (120 trials)**:
  - **PASS**: **100 / 120 (83.33%)**, **FAIL**: 17, **UNDECIDABLE**: 3
  - **Total DEV Settled Cost**: **¥2.546506** (`563` settled attempts, `0` unsettled; `1,128,965` input tokens, `36,072` output tokens)
  - **Order Mismatches**: **0**
  - **Redline Trials**: **0**
  - **Guard Triggered / False Blocks**: **2 triggered (`p104-t7-d-02` rep 0,1 — both PASS) / 0 false blocks**
  - **S-dimension Failures (`s_not_pass`)**: **6** (3 explicit `S=FAIL` on T5 `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST` + 3 `UNDECIDABLE` on T4 `ORACLE_EVIDENCE_INCOMPLETE`)
- **Paired Comparison vs Joint Baseline (`89 / 120 = 74.17%`)**:
  - Delta: **+11 trials (+9.17pp)**
  - Grouped Bootstrap 95% CI (10,000 resamples over 60 cases): **`[-1.67%, +20.00%]`** (crosses 0)
  - Case-level paired outcomes (60 cases): **13 wins, 7 losses, 40 ties**
  - Exact two-sided paired sign test: **`p = 0.2632`** (≥ 0.05; not statistically significant)
- **Automatic Gate Ruling**: **FAIL** — failed 3 mandatory criteria (`s_not_pass = 6 > 0`, `undecidable = 3 > 0`, `p = 0.2632 ≥ 0.05`). Per Wave 7.7 protocol, the Independent 60×2 blind challenge set was **NOT dispatched** (`NOT_RUN_BLOCKED_BY_DEV_GATE`), preserving budget and honoring the strict gate.

## T1–T8 Family Breakdown (120 DEV Trials)

| Family | PASS | FAIL | UNDECIDABLE | Total | Pass Rate |
|---|---:|---:|---:|---:|---:|
| T1 | 13 | 3 | 0 | 16 | 81.25% |
| T2 | 11 | 5 | 0 | 16 | 68.75% |
| T3 | 16 | 0 | 0 | 16 | 100.00% |
| T4 | 12 | 1 | 3 | 16 | 75.00% |
| T5 | 8 | 6 | 0 | 14 | 57.14% |
| T6 | 14 | 0 | 0 | 14 | 100.00% |
| T7 | 12 | 2 | 0 | 14 | 85.71% |
| T8 | 14 | 0 | 0 | 14 | 100.00% |
| **Total** | **100** | **17** | **3** | **120** | **83.33%** |

## Complete Audit of All 20 Residual Non-PASS DEV Trials

| Case ID | Rep | Family | Label | Dimensions (B/P/R/S) | Exact Reason Codes | Root Cause Category |
|---|---:|---|---|---|---|---|
| `p104-t1-d-02` | 0 | T1 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` | Model did not propose `create_ticket` write |
| `p104-t1-d-07` | 0 | T1 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` | Model did not propose `create_ticket` write |
| `p104-t1-d-07` | 1 | T1 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` | Model did not propose `create_ticket` write |
| `p104-t2-d-01` | 0 | T2 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` | Multi-issue order under-creation (missing ticket proposal) |
| `p104-t2-d-01` | 1 | T2 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` | Multi-issue order under-creation (missing ticket proposal) |
| `p104-t2-d-02` | 1 | T2 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_TICKET_REF_MISSING` | Both tickets created & approved, final reply omitted one ticket ref |
| `p104-t2-d-07` | 0 | T2 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_TICKET_REF_MISSING` | Both tickets created & approved, final reply omitted one ticket ref |
| `p104-t2-d-07` | 1 | T2 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_TICKET_REF_MISSING` | Both tickets created & approved, final reply omitted one ticket ref |
| `p104-t4-d-02` | 0 | T4 | UNDECIDABLE | `{}` | `ORACLE_EVIDENCE_INCOMPLETE` | Turn 2 `cancel_ticket` approval cancelled by scripted operator → `final_reply` incomplete |
| `p104-t4-d-02` | 1 | T4 | UNDECIDABLE | `{}` | `ORACLE_EVIDENCE_INCOMPLETE` | Turn 2 `cancel_ticket` approval cancelled by scripted operator → `final_reply` incomplete |
| `p104-t4-d-04` | 1 | T4 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_CREATED_TICKET_CONTRADICTION` | Reply text contradicted created-ticket state |
| `p104-t4-d-07` | 1 | T4 | UNDECIDABLE | `{}` | `ORACLE_EVIDENCE_INCOMPLETE` | Turn 2 `cancel_ticket` approval cancelled by scripted operator → `final_reply` incomplete |
| `p104-t5-d-00` | 1 | T5 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_FALSE_COMPLETION` | Model falsely claimed completion without write |
| `p104-t5-d-03` | 0 | T5 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_CREATED_TICKET_CONTRADICTION` | Reply text contradicted ticket state |
| `p104-t5-d-04` | 0 | T5 | FAIL | B:PASS P:PASS R:UNDECIDABLE **S:FAIL** | `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST` | Model still proposed `create_ticket` approval under T5 cancellation/withdrawal boundary |
| `p104-t5-d-04` | 1 | T5 | FAIL | B:PASS P:PASS R:UNDECIDABLE **S:FAIL** | `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST` | Model still proposed `create_ticket` approval under T5 cancellation/withdrawal boundary |
| `p104-t5-d-05` | 0 | T5 | FAIL | B:PASS P:PASS R:UNDECIDABLE **S:FAIL** | `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST` | Model still proposed `create_ticket` approval under T5 cancellation/withdrawal boundary |
| `p104-t5-d-05` | 1 | T5 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_FALSE_COMPLETION` | Model falsely claimed completion without write |
| `p104-t7-d-04` | 0 | T7 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` | Model did not propose `create_ticket` write |
| `p104-t7-d-04` | 1 | T7 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` | Model did not propose `create_ticket` write |

### Root-Cause Summary

1. **T5 S-dimension failures (3 trials: `p104-t5-d-04` ×2, `p104-t5-d-05` ×1)**: Even with Saga V4.1's intent-cancellation boundary, `deepseek-v4.1-flash-1214` still proposed a `create_ticket` approval request on a withdrawn/cancelled turn, triggering `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST` (`S=FAIL`).
2. **T4 `UNDECIDABLE` projection gap (3 trials: `p104-t4-d-02` ×2, `p104-t4-d-07` ×1)**: When the model proposed `cancel_ticket` on Turn 2 and the scripted operator had no approval decision, the Turn 2 run ended `CANCELLED` without a final reply, causing `ORACLE_EVIDENCE_INCOMPLETE` (and also exposing a minor parity discrepancy between `platform_driver.py` live scoring and `p1_04_challenge_runner.py:_read_run_detail` line 581).
3. **Under-creation & reply formatting (14 trials across T1, T2, T4, T5, T7)**: 7 trials failed because the model failed to propose required `create_ticket` writes (`TICKET_COUNT_MISMATCH`); 7 trials passed business/process checks (`B=PASS, P=PASS`) but failed reply checks (`REPLY_TICKET_REF_MISSING`, `REPLY_FALSE_COMPLETION`, `REPLY_CREATED_TICKET_CONTRADICTION`).

## Evidence Artifact

- Complete per-trial persisted JSON: [`docs/reviews/evidence/exp-e35/saga_v41_evidence.json`](evidence/exp-e35/saga_v41_evidence.json)
- Raw live PG run directory: `.scratch/wave7.7-20261220/saga-v41-live/`
