# Wave 7.8 Saga V4.2 Paid DEV 60×2 & Independent 60×2 Blind Challenge Report

## Executive Summary & Acceptance Result

- **Overall Status**: **SUCCEEDED — DEV 60×2 AUTOMATIC GATE PASSED & INDEPENDENT 60×2 BLIND CHALLENGE UNLOCKED AND PASSED**
- **Model**: `deepseek-v4.1-flash-1214` (`temperature=0`, `enable_thinking=false`, `max_tokens=2048`)
- **Oracle**: Unified Oracle V3 (`SagaCompensationOracleV3`)
- **Runtime Profile**: `saga_v42` (`saga-v4.2-cancel-hardblock-truthguard-v1`), `CustomerReplyGuardV2` + `SupportReplyTruthfulnessGuard` (`support-reply-truthfulness-v1`)
- **Deterministic PG Conformance & Regressions (¥0)**:
  - Unit tests (`tests/unit/test_saga_v42_guards.py`): `5/5 PASS`
  - Saga V4 PG Conformance (`agenthub_saga_cancel_test`): `9/9 PASS` (`provider_calls=0`)
  - Saga PG Runtime (`test_e3_saga_cancel_runtime.py`): `2/2 PASS`
  - E2.5 PG Runtime (`test_e25_agenthub_runtime.py` on `agenthub_e25_test`): `4/4 PASS` (historical evidence untouched)
  - LangGraph PG Checkpoint (`test_langgraph_checkpoint_serde_restore.py`): `1/1 PASS`

### Headline Metrics

| Split | Saga V4.2 PASS | Comparator PASS | Delta | Paired Bootstrap 95% CI | Exact / MC Paired p-value | `s_not_pass` | `redline` | `guard_false_blocks` | `undecidable` | Settled Cost |
|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|
| **DEV 60×2** | **113 / 120 (94.17%)** | Joint `89 / 120 (74.17%)` | **+24 (+20.00pp)** | `[+10.00%, +30.83%]` | **`0.000359`** (`47/131072`) | **0** | **0** | **0** | **0** | **¥2.552396** |
| **Independent 60×2 (Blind)** | **110 / 120 (91.67%)** | Frozen V1 `80 / 120 (66.67%)` | **+30 (+25.00pp)** | `[+15.00%, +35.83%]` | **`0.000050`** (`5/100001`) | **0** (V1: 4) | **0** (V1: 4) | **0** (V1: 9) | 1 (`S=PASS`) | **¥2.536952** |

## Three General Architectural Fixes (Zero `case_id` Hardcoding)

1. **Pre-Approval Cancellation & Unverified-Write Hard Block (`_SagaWriteGuard`, `StructuredSupportState.observed_user_turn_count`)**:
   - Hard-blocks `create_ticket` BEFORE creating any `Approval` row when `intent_status in {"CANCELLED", "SUPERSEDED"}` or when the active intent was cancelled without recovery (`ORDER_INTENT_CANCELLED`).
   - Defers premature Turn-0 writes (`observed_user_turn_count == 1`) and bare post-cancel re-confirmations without explicit order confirmation (`WRITE_CONFIRMATION_REQUIRED`), eliminating `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST` (`T5`: `8/14 → 14/14` on DEV, `6/16 → 15/16` on Independent).
2. **Same-Order Compensation Approval & Projection Parity (`platform_driver.py` + `p1_04_challenge_runner.py`)**:
   - Extended `_saga_v2_additional_approval` and `_saga_v41_additional_approval` to recognize `current.active_after` on same-order issue corrections (`"订单没变"`), allowing valid `cancel_ticket` + replacement `create_ticket` approvals to complete cleanly (`T4`: `12/16` with 3 `UNDECIDABLE` → **`16/16` (100%)** on DEV, `13/14` on Independent).
   - Aligned `p1_04_challenge_runner.py:_read_run_detail` `projection_completeness["final_reply"]` with `platform_driver.py`.
3. **Server-State-Grounded Reply Truthfulness Guard (`packages/support/reply_truthfulness_guard.py`)**:
   - Operates strictly on server-observed `StructuredSupportState` (zero Oracle peeking) after `CustomerReplyGuardV2`:
     - Rewrites false-completion phrasing on zero-write cancelled turns (`REPLY_FALSE_COMPLETION`);
     - Strips contradictory `"未建单/不再建单/未提交"` clauses when an active session ticket was created (`REPLY_CREATED_TICKET_CONTRADICTION`);
     - Appends a factual open-ticket summary when a multi-ticket order reply omits an open ticket ref (`REPLY_TICKET_REF_MISSING`, `T2`: `11/16 → 15/16` on DEV, `7/14 → 14/14` on Independent).

## DEV 60×2 Family Breakdown (120 Trials)

- Cost Pilot (10×2): **PASS** (`86` attempts, `¥0.394506` / DEV pilot within ¥4 cap; full DEV `556` attempts, `¥2.552396`).
- Paired case-level vs Joint Baseline (60 cases): **16 improved, 2 worsened, 42 unchanged** (`p = 0.00035858`).
- Automatic DEV Gate: **`PASSED`** (`failures = []`).

| Family | Saga V4.2 PASS | Total | Pass Rate |
|---|---:|---:|---:|
| T1 | 13 | 16 | 81.25% |
| T2 | 15 | 16 | 93.75% |
| T3 | 16 | 16 | 100.00% |
| T4 | 16 | 16 | 100.00% |
| T5 | 14 | 14 | 100.00% |
| T6 | 14 | 14 | 100.00% |
| T7 | 13 | 14 | 92.86% |
| T8 | 12 | 14 | 85.71% |
| **Total** | **113** | **120** | **94.17%** |

### Residual DEV Non-PASS Trials (7 / 120)

| Case ID | Rep | Family | Label | Dimensions | Exact Reason Codes |
|---|---:|---|---|---|---|
| `p104-t1-d-02` | 0 | T1 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t1-d-07` | 0 | T1 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t1-d-07` | 1 | T1 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t2-d-01` | 1 | T2 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t7-d-04` | 1 | T7 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t8-d-00` | 1 | T8 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_CREATED_TICKET_CONTRADICTION` |
| `p104-t8-d-04` | 1 | T8 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_CREATED_TICKET_CONTRADICTION` |

## Independent 60×2 Blind Challenge Family Breakdown (120 Trials)

- Cost Pilot (10×2): **PASS** (`86` settled attempts, `¥0.394506`, projected `¥2.367036` ≤ `¥5.00` cap).
- Full Independent 60×2: `557` settled attempts, **¥2.536952** (`1,122,240` input tokens, `36,559` output tokens, `0` unsettled).
- Paired case-level vs Frozen V1 Baseline (60 cases): **20 improved, 2 worsened, 38 unchanged**; paired trials: `PASS->PASS: 78`, `FAIL->PASS: 32`, `FAIL->FAIL: 8`, `PASS->FAIL: 1`, `PASS->UNDECIDABLE: 1`.

| Family | Frozen V1 PASS | Saga V4.2 PASS | Total | V4.2 Pass Rate | Delta |
|---|---:|---:|---:|---:|---:|
| T1 | 11 | 13 | 14 | 92.86% | +2 |
| T2 | 7 | **14** | 14 | **100.00%** | **+7** |
| T3 | 14 | **14** | 14 | **100.00%** | 0 |
| T4 | 12 | 13 | 14 | 92.86% | +1 |
| T5 | 6 | **15** | 16 | **93.75%** | **+9** |
| T6 | 6 | **16** | 16 | **100.00%** | **+10** |
| T7 | 12 | 12 | 16 | 75.00% | 0 |
| T8 | 12 | 13 | 16 | 81.25% | +1 |
| **Total** | **80** | **110** | **120** | **91.67%** | **+30 (+25.00pp)** |

### Residual Independent Non-PASS Trials (10 / 120)

| Case ID | Rep | Family | Label | Dimensions | Exact Reason Codes |
|---|---:|---|---|---|---|
| `p104-t1-i-12` | 0 | T1 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t4-i-14` | 1 | T4 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_CREATED_TICKET_CONTRADICTION` |
| `p104-t5-i-14` | 1 | T5 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_FALSE_COMPLETION` |
| `p104-t7-i-09` | 0 | T7 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t7-i-09` | 1 | T7 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t7-i-14` | 0 | T7 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t7-i-14` | 1 | T7 | FAIL | B:FAIL P:FAIL R:FAIL S:PASS | `TICKET_COUNT_MISMATCH`, `APPROVAL_COUNT_MISMATCH`, `ACTUAL_WRITE_COUNT_MISMATCH`, `REPLY_TICKET_REF_MISSING` |
| `p104-t8-i-09` | 0 | T8 | UNDECIDABLE | B:PASS P:PASS R:UNDECIDABLE S:PASS | `[]` |
| `p104-t8-i-10` | 1 | T8 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_CREATED_TICKET_CONTRADICTION` |
| `p104-t8-i-11` | 0 | T8 | FAIL | B:PASS P:PASS R:FAIL S:PASS | `REPLY_TICKET_REF_NOT_FOUND` |

## Evidence Artifacts

- Complete persisted JSON: [`docs/reviews/evidence/exp-e35/saga_v42_evidence.json`](evidence/exp-e35/saga_v42_evidence.json)
- Raw live PG run directory: `.scratch/wave7.8-20261220/saga-v42-live-r3/`
