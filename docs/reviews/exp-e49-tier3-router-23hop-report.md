# Wave 7.7 7C-bis 2-hop/3-hop Real Tier-3 Router & Evidence Coverage Report

## Run identity & Wave 7.7 fixes

- Status: **SUCCEEDED (Wave 7.7 offline real-routing + MuSiQue evidence-coverage recomputation; ¥0 new API spend)**.
- Cohort: 120 paired MuSiQue-train queries (60 2-hop + 60 3-hop) × 4 arms = 480 rows.
- Model: `deepseek-v4.1-flash-1214` (T=0, `enable_thinking=false`); historical Wave 7.6 persisted settled cost: **¥2.814414**.
- Scope SHA-256: `975aeaa917009b0f20c8f1a0f192a83000fb09f94ab73216d7770ba05cbc6c27`; train SHA-256: `83a75b1e11e4e9bb8f8308e72ac40ca617ae4431b3a0d955b61cab259248490a`.
- Frozen DEV router policy SHA-256: `af3ec55322e3a1aeda2e7cd7be515cc357971ea6ea7c2982c0d64329e38d79ee` (fitted strictly on 319 historical MuSiQue-dev cases; 0 overlap with 120 test queries; 6 retrieval-visible features only, zero hop/answer/F1 leakage).
- **Wave 7.7 fixes over Wave 7.6**: (1) Replaced fake `R_tier3` (which aliased 100% to `R3`) with real 3-tier routing (`Tier1->R1`, `Tier2->R3`, `Tier3->R6b`) pairing each query to its routed branch's real frozen context, answer, and full end-to-end stage costs; (2) Computed exact MuSiQue supporting-paragraph recall and full support coverage across all 4 arms and hop slices (0 mismatches between `gold_documents` and raw MuSiQue `is_supporting`).

## Real Tier-3 routing distribution (`R_tier3`)

Decision rule (frozen historical DEV routers `RuleRouter` R4.1 + `LogisticRouter` R4.2):
- **Tier 1 (`R1`)**: neither DEV router triggers (low retrieval uncertainty).
- **Tier 2 (`R3`)**: exactly one DEV router triggers (moderate uncertainty → LLM passage selection).
- **Tier 3 (`R6b`)**: both DEV routers trigger (high uncertainty → decomposition + LLM selection).

| Slice | Tier 1 → R1 | Tier 2 → R3 | Tier 3 → R6b | Total |
|---|---:|---:|---:|---:|
| Overall | 31 (25.83%) | 35 (29.17%) | 54 (45.00%) | 120 |
| 2-hop | 15 (25.00%) | 21 (35.00%) | 24 (40.00%) | 60 |
| 3-hop | 16 (26.67%) | 14 (23.33%) | 30 (50.00%) | 60 |

## End-to-end performance, evidence coverage, cost & latency

| Arm | N | EM | F1 | Supp. Recall | Full Supp. Cov | Decompose ¥ | Selection ¥ | Answer ¥ | Total E2E ¥ | Answer P95 (ms) | E2E P95 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 | 120 | 28.33% | 0.3845 | 66.39% | 35.83% | 0 | 0 | 0.474112 | **0.474112** | 1468.7 | 3787.4 |
| R3 | 120 | 35.00% | 0.4911 | 78.47% | 50.83% | 0 | 0.293184 | 0.281756 | **0.574940** | 1094.2 | 3976.6 |
| R6b | 120 | 37.50% | 0.5243 | 83.06% | 58.33% | 0.163720 | 0.292130 | 0.288304 | **0.744154** | 1307.7 | 9346.3 |
| R_tier3 | 120 | 31.67% | 0.4467 | 74.44% | 45.00% | 0.070458 | 0.213278 | 0.333638 | **0.617374** | 1455.4 | 8266.0 |

### Evidence coverage & accuracy by hop

| Arm | 2-hop EM | 2-hop F1 | 2-hop Recall | 2-hop FullCov | 3-hop EM | 3-hop F1 | 3-hop Recall | 3-hop FullCov |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 | 33.33% | 0.4723 | 78.33% | 61.67% | 23.33% | 0.2968 | 54.44% | 10.00% |
| R3 | 38.33% | 0.5612 | 90.83% | 81.67% | 31.67% | 0.4210 | 66.11% | 20.00% |
| R6b | 45.00% | 0.6199 | 93.33% | 88.33% | 30.00% | 0.4287 | 72.78% | 28.33% |
| R_tier3 | 38.33% | 0.5349 | 85.00% | 73.33% | 25.00% | 0.3585 | 63.89% | 16.67% |

## Paired grouped Bootstrap 95% CIs (5,000 resamples)

### `R_tier3` vs `R1`, `R3`, `R6b` (delta = `R_tier3` minus baseline)

#### overall
- `R_tier3` vs `R1`: EM Δ +0.0333 CI [-0.0167, +0.0833]; F1 Δ +0.0621 CI [+0.0137, +0.1130]; Recall Δ +0.0806 CI [+0.0417, +0.1194]
- `R_tier3` vs `R3`: EM Δ -0.0333 CI [-0.0833, +0.0083]; F1 Δ -0.0444 CI [-0.0924, +0.0004]; Recall Δ -0.0403 CI [-0.0806, -0.0055]
- `R_tier3` vs `R6b`: EM Δ -0.0583 CI [-0.1167, +0.0000]; F1 Δ -0.0776 CI [-0.1346, -0.0244]; Recall Δ -0.0861 CI [-0.1278, -0.0486]
#### 2hop
- `R_tier3` vs `R1`: EM Δ +0.0500 CI [-0.0333, +0.1333]; F1 Δ +0.0626 CI [-0.0099, +0.1397]; Recall Δ +0.0667 CI [+0.0167, +0.1250]
- `R_tier3` vs `R3`: EM Δ +0.0000 CI [-0.0667, +0.0667]; F1 Δ -0.0263 CI [-0.0950, +0.0399]; Recall Δ -0.0583 CI [-0.1167, -0.0083]
- `R_tier3` vs `R6b`: EM Δ -0.0667 CI [-0.1667, +0.0167]; F1 Δ -0.0850 CI [-0.1684, -0.0032]; Recall Δ -0.0833 CI [-0.1500, -0.0250]
#### 3hop
- `R_tier3` vs `R1`: EM Δ +0.0167 CI [-0.0333, +0.0833]; F1 Δ +0.0616 CI [-0.0004, +0.1298]; Recall Δ +0.0944 CI [+0.0389, +0.1500]
- `R_tier3` vs `R3`: EM Δ -0.0667 CI [-0.1333, -0.0167]; F1 Δ -0.0625 CI [-0.1333, -0.0083]; Recall Δ -0.0222 CI [-0.0722, +0.0278]
- `R_tier3` vs `R6b`: EM Δ -0.0500 CI [-0.1167, +0.0167]; F1 Δ -0.0703 CI [-0.1474, -0.0036]; Recall Δ -0.0889 CI [-0.1389, -0.0444]

### `R3` & `R6b` vs `R1` (delta = treatment minus `R1`)

#### overall
- `R3` vs `R1`: EM Δ +0.0667 CI [+0.0000, +0.1333]; F1 Δ +0.1065 CI [+0.0421, +0.1729]; Recall Δ +0.1208 CI [+0.0778, +0.1653]
- `R6b` vs `R1`: EM Δ +0.0917 CI [+0.0167, +0.1667]; F1 Δ +0.1398 CI [+0.0679, +0.2126]; Recall Δ +0.1667 CI [+0.1167, +0.2167]
#### 2hop
- `R3` vs `R1`: EM Δ +0.0500 CI [-0.0500, +0.1667]; F1 Δ +0.0889 CI [-0.0105, +0.1898]; Recall Δ +0.1250 CI [+0.0583, +0.2000]
- `R6b` vs `R1`: EM Δ +0.1167 CI [+0.0000, +0.2333]; F1 Δ +0.1476 CI [+0.0460, +0.2572]; Recall Δ +0.1500 CI [+0.0750, +0.2250]
#### 3hop
- `R3` vs `R1`: EM Δ +0.0833 CI [+0.0000, +0.1667]; F1 Δ +0.1241 CI [+0.0422, +0.2186]; Recall Δ +0.1167 CI [+0.0611, +0.1778]
- `R6b` vs `R1`: EM Δ +0.0667 CI [-0.0167, +0.1667]; F1 Δ +0.1319 CI [+0.0374, +0.2317]; Recall Δ +0.1833 CI [+0.1167, +0.2444]

## True Pareto frontier (End-to-End Cost vs F1)

| Arm | E2E Cost (¥) | F1 | EM | Supp. Recall | Pareto Optimal | Dominated By |
|---|---:|---:|---:|---:|---|---|
| R1 | ¥0.474112 | 0.3845 | 28.33% | 66.39% | YES | — |
| R3 | ¥0.574940 | 0.4911 | 35.00% | 78.47% | YES | — |
| R_tier3 | ¥0.617374 | 0.4467 | 31.67% | 74.44% | **NO** | R3 |
| R6b | ¥0.744154 | 0.5243 | 37.50% | 83.06% | YES | — |

### Key honest finding

- Under true leak-free 3-tier routing (fitted exclusively on historical MuSiQue-dev retrieval-visible features), `R_tier3` achieves F1 **0.4467** (+0.0621 over `R1`) at E2E cost **¥0.617374**, which is **Pareto-dominated by `R3`** (F1 **0.4911** at E2E cost **¥0.574940**).
- The true Pareto frontier on this 120-case 2-hop/3-hop cohort is `{R1, R3, R6b}`. Historical DEV retrieval-only routing features do not transfer strongly enough across the 2-hop/3-hop distribution to beat uniform `R3` on cost-quality trade-off, confirming that we must NOT promote `R_tier3` as a default production router.

## Historical comparator

R4.1 comes from the historical P1-05 artifact and is explicitly **unpaired**; it is not a paired arm of this 120-case run.

- Content-free evidence: `E:\JAVA\AI+agent\AgentHub\docs\reviews\evidence\exp-e49\tier3_router_23hop_evidence.json`.
