# Wave 8 Cross-Dataset (`2WikiMultiHopQA`) Cost-Aware Tier-3 Adaptive Routing Report

## Experiment Identity & Zero-Overlap Protocol

- Dataset: `2WikiMultiHopQA (Framolfese/2WikiMultihopQA validation)` (`https://huggingface.co/datasets/Framolfese/2WikiMultihopQA/resolve/main/data/validation-00000-of-00001.parquet`, parquet SHA-256 `408e2dbb28edc6c8b9ca3ba0c94d4fc7bf17ffb923766593a3a7f546ab4cba59`).
- Splits: strictly disjoint **DEV 120** (60 2-hop + 60 4-hop `bridge_comparison`) & **Independent Test 120** (60 2-hop + 60 4-hop `bridge_comparison`).
- Zero-overlap audit (`2wiki_scope_audit.json`): `id_overlap=0`, `normalized_question_overlap=0`, `supporting_component_overlap=0`, `supporting_title_overlap=0`.
- Model: `deepseek-v4.1-flash-1214` (`T=0`, `enable_thinking=false`); Wave 8 total settled spend (DEV + Independent + Router B): **¥4.157016** (1680 physical calls, cap ¥15.00).
- Frozen router policy SHA-256: `ba8ad0b9ad8411d1153247346e1a32ced71944a9e7d0887f632098d49acfd803` (fitted strictly on DEV 120 via 5-fold CV; **zero** tuning on Independent 120; zero hop/type/answer/F1 features).

## Independent 120 Blind Test: End-to-End Performance, Coverage, Cost & Latency

| Arm | N | EM | F1 | Supp. Recall | Full Supp. Cov | Router ¥ | Decompose ¥ | Selection ¥ | Answer ¥ | Total E2E ¥ | Answer P95 (ms) | E2E P95 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 | 120 | 37.50% | 0.4984 | 85.83% | 55.00% | 0 | 0 | 0 | 0.533868 | **0.533868** | 970.9 | 1405.3 |
| R3 | 120 | 33.33% | 0.5213 | 98.75% | 96.67% | 0 | 0 | 0.239542 | 0.410680 | **0.650222** | 1186.1 | 2247.8 |
| R6b | 120 | 32.50% | 0.5208 | 97.50% | 92.50% | 0 | 0.165120 | 0.239680 | 0.411672 | **0.816472** | 1182.4 | 3835.0 |
| R_tier3_v2_A | 120 | 33.33% | 0.5212 | 97.50% | 90.83% | 0 | 0.098784 | 0.190304 | 0.445830 | **0.734918** | 1182.4 | 3667.5 |
| R_tier3_v2_B | 120 | 34.17% | 0.5248 | 98.33% | 95.00% | 0.102174 | 0.008244 | 0.149592 | 0.480200 | **0.740210** | 1184.4 | 2857.0 |

### Stratified by Hop (2-hop vs 4-hop `bridge_comparison`)

| Arm | 2-hop EM | 2-hop F1 | 2-hop Recall | 2-hop FullCov | 4-hop EM | 4-hop F1 | 4-hop Recall | 4-hop FullCov |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 | 20.00% | 0.4223 | 95.83% | 91.67% | 55.00% | 0.5746 | 75.83% | 18.33% |
| R3 | 18.33% | 0.4327 | 98.33% | 96.67% | 48.33% | 0.6098 | 99.17% | 96.67% |
| R6b | 18.33% | 0.4362 | 97.50% | 95.00% | 46.67% | 0.6054 | 97.50% | 90.00% |
| R_tier3_v2_A | 20.00% | 0.4466 | 99.17% | 98.33% | 46.67% | 0.5957 | 95.83% | 83.33% |
| R_tier3_v2_B | 18.33% | 0.4293 | 99.17% | 98.33% | 50.00% | 0.6202 | 97.50% | 91.67% |

## Real Three-Tier Routing Distribution on Independent 120

| Router | Slice | Tier 1 → R1 | Tier 2 → R3 | Tier 3 → R6b |
|---|---|---:|---:|---:|
| R_tier3_v2_A | overall | 25 (20.83%) | 20 (16.67%) | 75 (62.50%) |
| R_tier3_v2_A | 2hop | 17 (28.33%) | 19 (31.67%) | 24 (40.00%) |
| R_tier3_v2_A | 4hop | 8 (13.33%) | 1 (1.67%) | 51 (85.00%) |
| R_tier3_v2_B | overall | 48 (40.00%) | 67 (55.83%) | 5 (4.17%) |
| R_tier3_v2_B | 2hop | 34 (56.67%) | 25 (41.67%) | 1 (1.67%) |
| R_tier3_v2_B | 4hop | 14 (23.33%) | 42 (70.00%) | 4 (6.67%) |

## Strict Cost–Quality Pareto Frontier (Independent 120, E2E Cost vs F1)

| Arm | E2E Cost (¥) | F1 | EM | Supp. Recall | Pareto Optimal | Dominated By |
|---|---:|---:|---:|---:|---|---|
| R1 | ¥0.533868 | 0.4984 | 37.50% | 85.83% | **YES** | — |
| R3 | ¥0.650222 | 0.5213 | 33.33% | 98.75% | **YES** | — |
| R_tier3_v2_A | ¥0.734918 | 0.5212 | 33.33% | 97.50% | NO | R3 |
| R_tier3_v2_B | ¥0.740210 | 0.5248 | 34.17% | 98.33% | **YES** | — |
| R6b | ¥0.816472 | 0.5208 | 32.50% | 97.50% | NO | R3, R_tier3_v2_A, R_tier3_v2_B |

## Paired Grouped Bootstrap 95% CIs (5,000 resamples)

### `R_tier3_v2_A` vs `R1`, `R3`, `R6b`
#### overall
- `R_tier3_v2_A` vs `R1`: EM Δ -0.0417 CI [-0.1167, +0.0417]; F1 Δ +0.0227 CI [-0.0418, +0.0923]; Recall Δ +0.1167 CI [+0.0875, +0.1500]
- `R_tier3_v2_A` vs `R3`: EM Δ +0.0000 CI [-0.0583, +0.0583]; F1 Δ -0.0001 CI [-0.0458, +0.0475]; Recall Δ -0.0125 CI [-0.0271, +0.0021]
- `R_tier3_v2_A` vs `R6b`: EM Δ +0.0083 CI [-0.0167, +0.0417]; F1 Δ +0.0004 CI [-0.0252, +0.0257]; Recall Δ +0.0000 CI [-0.0125, +0.0146]
#### 2hop
- `R_tier3_v2_A` vs `R1`: EM Δ +0.0000 CI [-0.0500, +0.0500]; F1 Δ +0.0243 CI [-0.0110, +0.0704]; Recall Δ +0.0333 CI [+0.0000, +0.0750]
- `R_tier3_v2_A` vs `R3`: EM Δ +0.0167 CI [+0.0000, +0.0500]; F1 Δ +0.0139 CI [-0.0035, +0.0440]; Recall Δ +0.0083 CI [+0.0000, +0.0250]
- `R_tier3_v2_A` vs `R6b`: EM Δ +0.0167 CI [+0.0000, +0.0500]; F1 Δ +0.0103 CI [-0.0097, +0.0406]; Recall Δ +0.0167 CI [+0.0000, +0.0417]
#### 4hop
- `R_tier3_v2_A` vs `R1`: EM Δ -0.0833 CI [-0.2333, +0.0667]; F1 Δ +0.0212 CI [-0.1040, +0.1485]; Recall Δ +0.2000 CI [+0.1583, +0.2417]
- `R_tier3_v2_A` vs `R3`: EM Δ -0.0167 CI [-0.1333, +0.1000]; F1 Δ -0.0141 CI [-0.0992, +0.0772]; Recall Δ -0.0333 CI [-0.0583, -0.0125]
- `R_tier3_v2_A` vs `R6b`: EM Δ +0.0000 CI [-0.0500, +0.0500]; F1 Δ -0.0096 CI [-0.0553, +0.0321]; Recall Δ -0.0167 CI [-0.0333, -0.0042]
### `R_tier3_v2_B` vs `R1`, `R3`, `R6b`
#### overall
- `R_tier3_v2_B` vs `R1`: EM Δ -0.0333 CI [-0.1083, +0.0417]; F1 Δ +0.0263 CI [-0.0356, +0.0899]; Recall Δ +0.1250 CI [+0.0937, +0.1562]
- `R_tier3_v2_B` vs `R3`: EM Δ +0.0083 CI [-0.0167, +0.0417]; F1 Δ +0.0035 CI [-0.0144, +0.0248]; Recall Δ -0.0042 CI [-0.0146, +0.0083]
- `R_tier3_v2_B` vs `R6b`: EM Δ +0.0167 CI [-0.0333, +0.0667]; F1 Δ +0.0039 CI [-0.0348, +0.0431]; Recall Δ +0.0083 CI [-0.0063, +0.0250]
#### 2hop
- `R_tier3_v2_B` vs `R1`: EM Δ -0.0167 CI [-0.0667, +0.0333]; F1 Δ +0.0071 CI [-0.0412, +0.0592]; Recall Δ +0.0333 CI [+0.0000, +0.0750]
- `R_tier3_v2_B` vs `R3`: EM Δ +0.0000 CI [+0.0000, +0.0000]; F1 Δ -0.0034 CI [-0.0078, +0.0002]; Recall Δ +0.0083 CI [+0.0000, +0.0250]
- `R_tier3_v2_B` vs `R6b`: EM Δ +0.0000 CI [+0.0000, +0.0000]; F1 Δ -0.0069 CI [-0.0178, +0.0030]; Recall Δ +0.0167 CI [+0.0000, +0.0417]
#### 4hop
- `R_tier3_v2_B` vs `R1`: EM Δ -0.0500 CI [-0.1833, +0.0833]; F1 Δ +0.0456 CI [-0.0691, +0.1654]; Recall Δ +0.2167 CI [+0.1792, +0.2542]
- `R_tier3_v2_B` vs `R3`: EM Δ +0.0167 CI [-0.0333, +0.0667]; F1 Δ +0.0103 CI [-0.0250, +0.0501]; Recall Δ -0.0167 CI [-0.0333, -0.0042]
- `R_tier3_v2_B` vs `R6b`: EM Δ +0.0333 CI [-0.0667, +0.1333]; F1 Δ +0.0148 CI [-0.0601, +0.0893]; Recall Δ +0.0000 CI [-0.0208, +0.0208]

### Baselines (`R3`, `R6b`) vs `R1`

#### overall
- `R3` vs `R1`: EM Δ -0.0417 CI [-0.1167, +0.0333]; F1 Δ +0.0228 CI [-0.0432, +0.0869]; Recall Δ +0.1292 CI [+0.0958, +0.1625]
- `R6b` vs `R1`: EM Δ -0.0500 CI [-0.1333, +0.0333]; F1 Δ +0.0224 CI [-0.0464, +0.0946]; Recall Δ +0.1167 CI [+0.0854, +0.1501]
#### 2hop
- `R3` vs `R1`: EM Δ -0.0167 CI [-0.0667, +0.0333]; F1 Δ +0.0104 CI [-0.0375, +0.0594]; Recall Δ +0.0250 CI [-0.0167, +0.0667]
- `R6b` vs `R1`: EM Δ -0.0167 CI [-0.0667, +0.0333]; F1 Δ +0.0140 CI [-0.0341, +0.0649]; Recall Δ +0.0167 CI [-0.0250, +0.0583]
#### 4hop
- `R3` vs `R1`: EM Δ -0.0667 CI [-0.2167, +0.0833]; F1 Δ +0.0353 CI [-0.0869, +0.1526]; Recall Δ +0.2333 CI [+0.1958, +0.2708]
- `R6b` vs `R1`: EM Δ -0.0833 CI [-0.2333, +0.0667]; F1 Δ +0.0308 CI [-0.0978, +0.1614]; Recall Δ +0.2167 CI [+0.1792, +0.2542]

## Evidence Artifacts

- Scope audit: [`docs/reviews/evidence/exp-e50/2wiki_scope_audit.json`](evidence/exp-e50/2wiki_scope_audit.json)
- Complete persisted evidence: [`docs/reviews/evidence/exp-e50/2wiki_tier3_evidence.json`](evidence/exp-e50/2wiki_tier3_evidence.json)
