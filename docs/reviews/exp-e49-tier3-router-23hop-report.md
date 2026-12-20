# Wave 7.6 7C 23-hop Tier3 Router Report

## Run identity

- Status: **SUCCEEDED**; 120 cases × 4 arms = 480 score rows.
- Model: `deepseek-v4.1-flash-1214`; settled persisted cost: **¥2.814414**; formal runner subtotal: ¥1.541928; attempts: 1135.
- Scope SHA-256: `975aeaa917009b0f20c8f1a0f192a83000fb09f94ab73216d7770ba05cbc6c27`; train SHA-256: `83a75b1e11e4e9bb8f8308e72ac40ca617ae4431b3a0d955b61cab259248490a`.
- Pilot gate: **PASS**, 10 cases, ¥0.322326.

## Answer metrics

| Slice | N | EM | F1 | Valid JSON |
|---|---:|---:|---:|---:|
| Overall | 480 | 34.38% | 0.4744 | 100.00% |
| 2-hop | 240 | 40.00% | 0.5613 | 100.00% |
| 3-hop | 240 | 28.75% | 0.3876 | 100.00% |

### By arm

| Arm | N | EM | F1 | Route share |
|---|---:|---:|---:|---:|
| R1 | 120 | 28.33% | 0.3845 | 25.00% |
| R3 | 120 | 35.00% | 0.4911 | 25.00% |
| R6b | 120 | 37.50% | 0.5243 | 25.00% |
| R_tier3 | 120 | 36.67% | 0.4979 | 25.00% |

## Paired grouped bootstrap CIs

5,000 deterministic resamples of query groups; delta is treatment minus R1.

### overall
- R3: EM Δ 0.0667 CI [0.0, 0.13333333333333333]; F1 Δ 0.1065 CI [0.040976553276947825, 0.17621961806418177]
- R6b: EM Δ 0.0917 CI [0.016666666666666666, 0.16687499999999697]; F1 Δ 0.1398 CI [0.06822644902188407, 0.2154608201722478]
- R_tier3: EM Δ 0.0833 CI [0.016666666666666666, 0.15]; F1 Δ 0.1133 CI [0.048285269775159484, 0.1840080895051768]
### 2hop
- R3: EM Δ 0.0500 CI [-0.06666666666666667, 0.15]; F1 Δ 0.0889 CI [-0.0066276383212807155, 0.18946133883817706]
- R6b: EM Δ 0.1167 CI [-0.016666666666666666, 0.23333333333333334]; F1 Δ 0.1476 CI [0.0389231629232242, 0.25890041818203574]
- R_tier3: EM Δ 0.1000 CI [0.0, 0.2]; F1 Δ 0.1197 CI [0.026683502717091717, 0.21286707558110318]
### 3hop
- R3: EM Δ 0.0833 CI [0.0, 0.16666666666666666]; F1 Δ 0.1241 CI [0.03930171495171495, 0.21433715728715708]
- R6b: EM Δ 0.0667 CI [-0.016666666666666666, 0.16666666666666666]; F1 Δ 0.1319 CI [0.03454923687423687, 0.231975018037518]
- R_tier3: EM Δ 0.0667 CI [-0.016666666666666666, 0.16666666666666666]; F1 Δ 0.1069 CI [0.012927489177489176, 0.20760589965589962]

## Calls, cost and latency

- Score rows: 480; settled attempt rows: 1028; summary attempts: 1135.
- Answer P95 latency: 1300.02 ms; settled-attempt P95: 1111.23 ms.
- Route answer costs: {'R1': '0.474112', 'R3': '0.281756', 'R6b': '0.288304', 'R_tier3': '0.281028'}.
- Evidence coverage: unavailable because no frozen relevance labels were supplied.

## Historical comparator

R4.1 comes from the historical P1-05 artifact and is explicitly **unpaired**; it is not a paired arm of this 120-case run.

- Content-free evidence: `E:\JAVA\AI+agent\AgentHub\docs\reviews\evidence\exp-e49\tier3_router_23hop_evidence.json`.
