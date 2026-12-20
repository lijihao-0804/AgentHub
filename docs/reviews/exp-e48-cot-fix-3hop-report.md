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
