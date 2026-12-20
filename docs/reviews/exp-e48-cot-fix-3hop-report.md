# Wave 7.6 7B-bis CoT Fix, 3-hop Report

Offline export of the completed 52-case paid run. No new model calls were made for this export.

## Frozen run

- Cases: 52 3-hop questions; arms: `R6b_base`, `R6b_cot`, `R6b_think`.
- Pilot: 10 cases, ¥0.148422, gate `PASS`.
- Total durable ledger cost: ¥0.765434; settled/locked events: 312; attempts including reserves: 624.
- Analysis is bound to the saved scores, attempts, and frozen context hashes listed in the export JSON.

## Results

| Arm | EM | F1 | Valid schema | P95 latency ms | Generation cost |
|---|---:|---:|---:|---:|---:|
| R6b_base | 0.4231 | 0.5302 | 1.0000 | 916.32 | ¥0.123300 |
| R6b_cot | 0.0192 | 0.0192 | 0.0769 | 965.72 | ¥0.136124 |
| R6b_think | 0.3269 | 0.3798 | 0.6346 | 2535.21 | ¥0.177908 |

R6b-cot retained the observed low score and strict contract compliance of **4/52 (7.69%)**; malformed or contract-invalid outputs remain failures for the strict analysis.

## Group bootstrap

The 95% intervals resample support groups with replacement, with 10,000 replicates and seed `20261220`. The paired deltas compare each variant with R6b-base on the same query.

| Contrast | EM mean delta | EM 95% CI | F1 mean delta | F1 95% CI |
|---|---:|---:|---:|---:|
| R6b_cot − R6b_base | -0.4038 | [-0.5862, -0.2414] | -0.5110 | [-0.7080, -0.3949] |
| R6b_think − R6b_base | -0.0962 | [-0.3103, 0.0000] | -0.1504 | [-0.3542, -0.0776] |

## Reproduction

```powershell
$env:PYTHONPATH='.'
& .venv/Scripts/python.exe benchmarks/experiments/e4_rag_e2e/export_wave7_6_7b_bis.py
```

## Wave 7.7 Root-Cause Audit & Post-Fix Verification (`R6b_cot`)

### Root Cause of Wave 7.6 48/52 Non-Compliance (Confirmed Engineering Bug)

1. **System-prompt contradiction bug**: In `wave7_6_7b_bis_paid_runner.py:180`, `corrected_cot_prompt()` appended the 4-key `evidence_chain` schema instruction to `messages[0]["content"]` (runtime security policy), while leaving `messages[1]["content"]` (QA output-format instruction) completely untouched:
   `Return exactly this JSON object with no other keys: {"answer":"short answer", "unanswerable":false, "cited_chunk_ids":["source ID"]}`.
2. Because `messages[1]` appeared *after* `messages[0]`, `deepseek-v4.1-flash-1214` followed `messages[1]` on 48/52 queries and emitted the 3-key JSON without `evidence_chain`. Token statistics confirm this: the 48 invalid `R6b_cot` outputs averaged **49.2** output tokens (virtually identical to `R6b_base`'s **47.6** tokens, 0 truncations), whereas the 4 valid outputs averaged **136.0** output tokens.
3. **Engineering fix**: Added `apply_cot_prompt_to_messages()` in `benchmarks/experiments/e4_rag_e2e/highhop/wave7b_cot.py` to replace the QA-format system message (`messages[1]`) cleanly without conflict, and hardened `parse_cot_response()` to strip optional markdown code fences and report explicit `failure_reason` diagnostics. Verified with unit tests (`10 passed`).

### Post-Fix Re-Run Results (Same 52 Frozen R6b Contexts, `R6b_cot` Arm Only)

- Re-run scope: exact same 52 frozen `R6b` contexts (`context_sha256` 52/52 identical to `R6b_base`); model `deepseek-v4.1-flash-1214` (`T=0`, `enable_thinking=false`); spend **¥0.161356** (cap ¥0.50).
- Schema compliance jumped from **4/52 (7.69%) → 52/52 (100.00%)** (`stripped_fence_count=0`, `failure_reasons={}`, avg output tokens **130.8**, P95 latency **1292.47 ms**).

| Arm | EM | F1 | Valid schema | P95 latency ms | Generation cost |
|---|---:|---:|---:|---:|---:|
| R6b_base (Wave 7.6 frozen) | 0.4231 | 0.5302 | 1.0000 | 916.32 | ¥0.123300 |
| R6b_cot (Wave 7.6 buggy, pre-fix) | 0.0192 | 0.0192 | 0.0769 | 965.72 | ¥0.136124 |
| **R6b_cot (Wave 7.7 fixed)** | **0.2500** | **0.3719** | **1.0000** | **1292.47** | **¥0.161356** |
| R6b_think (Wave 7.6 frozen) | 0.3269 | 0.3798 | 0.6346 | 2535.21 | ¥0.177908 |

- Paired grouped Bootstrap 95% CI (10,000 resamples, fixed `R6b_cot` − `R6b_base`):
  - EM Δ: **-0.1731**, 95% CI `[-0.3077, -0.0577]`
  - F1 Δ: **-0.1582**, 95% CI `[-0.2738, -0.0410]`
- **Conclusion**: With the prompt bug eliminated and 100% strict `evidence_chain` compliance achieved, explicit CoT (`R6b_cot`, F1 0.3719) still significantly underperforms direct `R6b_base` (F1 0.5302) on 3-hop MuSiQue under `deepseek-v4.1-flash-1214` (statistically indistinguishable from `R6b_think` at 0.3798). Direct `R6b_base` remains the clear winner.
