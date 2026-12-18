# E4.7 按跳重排与配额融合实验

E4.6 发现，历史 3/4-hop 诊断批的候选池已接近完整覆盖，可见证据覆盖仍卡在 15%。本轮测试按单跳子问题重排能否保留更多桥接证据，并在固定生成模型下提高答案质量。对照见 [E4.6 迭代检索](exp-e46-iterative-retrieval-report.md)。

## 对照设计

| 实验臂 | 送入生成阶段的证据构造 |
| ---- | ---- |
| R1 | 原问题重排后的 Top-5 |
| R3 | 原问题重排后做互补证据选择 |
| R5 | 生成检索改写，迭代检索后做互补证据选择 |
| R6a | 子问题分别重排，轮询去重后取 Top-5 |
| R6b | 子问题分别重排，轮询去重后取 Top-12，再做互补证据选择 |

R6a 与 R6b 共享一次 1214 拆题和本地 Qwen3-Reranker-0.6B 排序。拆题输出须为包含 2–4 项的 JSON 列表，解析无效时回退原问题。拆题上限 256，答案生成与互补选择上限 1024，温度 0、关闭思考。每批先跑 10 题 Cost Pilot。

历史诊断批用于比较 E4.6 同一组 3/4-hop 问题上的证据漏斗。确认批排除历史题 ID、单跳子题 ID 和支持段落连通组。隔离后可用新题仅覆盖 2-hop，因此高跳突破的结果仅能由历史诊断支撑，隔离确认只检验 2-hop。

<!-- E4.7 R6 FORMAL RESULTS: BEGIN -->
## R6 正式确认：拆题后逐跳重排（离线重算）

正式 run `wave4-r6-20261218` 状态为 **SUCCEEDED**；本报告只使用已保存的逐题记录和冻结 E4.6 基线离线重算，没有新增模型调用。原 runner
summary 保持原样，校正分析写入单独的 evidence `summary.json`。

账本来自原 run summary：640 次已结算调用，prompt/completion tokens 730132/21186，占用 ¥1.629752。逐项费用明细由主控
exporter 单独导出。

历史诊断集 `60` 题，hop 分布 `{"3": 40, "4": 20}`；新独立确认集 `40` 题，hop 分布 `{"2": 40}`。独立集全部是 2-hop，因此仅支持
2-hop 的样本外确认，不据此声称 3/4-hop 泛化。

所有均值和 P95 的区间均为按支持段落连通组进行的 95% cluster bootstrap percentile CI。raw pool 对历史 E4.6 行明确映射其已保存的
`pool_evidence_recall` / `pool_complete_evidence`；映射受 60 题、420/420 检查通过的 pool provenance 支持。缺失的
fused-shortlist 指标保留为 `null`，不从可见证据覆盖倒推。

R6a/R6b 拆题与逐跳 GPU 排序为共享阶段。逐臂成本按共享拆题费用各分摊一半；物理账单只计一次。R6b standalone P95
使用逐题实测且补回共用拆题/排序预处理时长；whole-case P95 是原始整题计时，覆盖配对运行过程。

### 历史诊断总体（E4.6 同批 3/4-hop）

| Arm (n) | F1, 95% CI | EM, 95% CI | Visible recall, 95% CI | Raw pool recall, 95% CI | Fused shortlist recall, 95% CI | Model-visible complete evidence | Standalone P95 ms, 95% CI | Whole-case P95 ms, 95% CI | Allocated cost/question, 95% CI | Shared decompose cost/question |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 (60) | 21.0% [8.2, 39.4] | 13.3% [3.6, 28.6] | 64.0% [55.4, 73.0] | 98.5% [96.7, 100.0] | — | 13.3% [2.0, 32.2] | 3559 [3341, 3612] | — | ¥0.00420 [¥0.00405, ¥0.00443] | — |
| R3 (60) | 25.4% [7.8, 44.4] | 16.7% [0.0, 36.0] | 69.6% [66.0, 74.8] | 98.5% [96.7, 100.0] | — | 15.0% [6.4, 29.2] | 4124 [4010, 4334] | — | ¥0.00540 [¥0.00521, ¥0.00567] | — |
| R5 (60) | 27.1% [8.1, 47.7] | 18.3% [0.0, 40.0] | 69.0% [64.9, 74.6] | 99.6% [98.9, 100.0] | — | 15.0% [6.4, 29.2] | 5284 [5145, 9547] | — | ¥0.00675 [¥0.00647, ¥0.00717] | — |
| R6a (60) | 21.4% [7.4, 37.8] | 13.3% [0.0, 29.5] | 70.1% [62.0, 77.3] | 98.5% [96.7, 100.0] | 70.1% [61.9, 77.1] | 23.3% [8.2, 41.2] | 4190 [3983, 5233] | 5453 [5327, 6433] | ¥0.00503 [¥0.00484, ¥0.00529] | ¥0.00151 |
| R6b (60) | 27.2% [9.7, 46.4] | 18.3% [2.0, 38.2] | 73.2% [66.1, 82.9] | 98.5% [96.7, 100.0] | 90.1% [85.6, 94.8] | 26.7% [7.7, 53.6] | 4676 [4600, 5343] | 5453 [5327, 6433] | ¥0.00627 [¥0.00599, ¥0.00658] | ¥0.00151 |

- R1 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 60}`; missing `0`.
- R3 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 60}`; missing `0`.
- R5 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 60}`; missing `0`.
- R6a raw-pool recall source counts: `{"current_trial": 60}`; missing `0`.
- R6b raw-pool recall source counts: `{"current_trial": 60}`; missing `0`.

### 历史诊断 3-hop

| Arm (n) | F1, 95% CI | EM, 95% CI | Visible recall, 95% CI | Raw pool recall, 95% CI | Fused shortlist recall, 95% CI | Model-visible complete evidence | Standalone P95 ms, 95% CI | Whole-case P95 ms, 95% CI | Allocated cost/question, 95% CI | Shared decompose cost/question |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 (40) | 20.8% [4.6, 46.2] | 12.5% [0.0, 37.5] | 69.2% [61.4, 76.5] | 98.3% [95.7, 100.0] | — | 20.0% [3.9, 45.7] | 3559 [3347, 4030] | — | ¥0.00429 [¥0.00413, ¥0.00452] | — |
| R3 (40) | 20.1% [3.7, 46.0] | 10.0% [0.0, 33.3] | 70.0% [65.0, 76.5] | 98.3% [95.7, 100.0] | — | 17.5% [5.3, 38.5] | 4075 [3810, 4334] | — | ¥0.00542 [¥0.00518, ¥0.00580] | — |
| R5 (40) | 19.3% [3.8, 44.3] | 10.0% [0.0, 33.3] | 69.2% [63.7, 76.0] | 100.0% [100.0, 100.0] | — | 17.5% [5.3, 38.5] | 5284 [5211, 9547] | — | ¥0.00685 [¥0.00648, ¥0.00739] | — |
| R6a (40) | 18.9% [3.5, 43.8] | 10.0% [0.0, 33.3] | 73.3% [61.5, 81.9] | 98.3% [95.6, 100.0] | 73.3% [61.3, 81.7] | 32.5% [11.5, 54.3] | 3998 [3787, 5233] | 5448 [5041, 6433] | ¥0.00512 [¥0.00488, ¥0.00544] | ¥0.00154 |
| R6b (40) | 20.1% [4.7, 45.6] | 10.0% [0.0, 33.3] | 71.7% [62.4, 84.4] | 98.3% [95.6, 100.0] | 88.3% [83.3, 95.2] | 22.5% [0.0, 57.6] | 4653 [4246, 5343] | 5448 [5041, 6433] | ¥0.00623 [¥0.00590, ¥0.00664] | ¥0.00154 |

- R1 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 40}`; missing `0`.
- R3 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 40}`; missing `0`.
- R5 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 40}`; missing `0`.
- R6a raw-pool recall source counts: `{"current_trial": 40}`; missing `0`.
- R6b raw-pool recall source counts: `{"current_trial": 40}`; missing `0`.

### 历史诊断 4-hop

| Arm (n) | F1, 95% CI | EM, 95% CI | Visible recall, 95% CI | Raw pool recall, 95% CI | Fused shortlist recall, 95% CI | Model-visible complete evidence | Standalone P95 ms, 95% CI | Whole-case P95 ms, 95% CI | Allocated cost/question, 95% CI | Shared decompose cost/question |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 (20) | 21.3% [0.0, 45.4] | 15.0% [0.0, 21.7] | 53.8% [43.8, 71.2] | 98.8% [97.9, 100.0] | — | 0.0% [0.0, 0.0] | 3341 [1754, 3551] | — | ¥0.00401 [¥0.00375, ¥0.00447] | — |
| R3 (20) | 35.9% [0.0, 51.8] | 30.0% [0.0, 50.0] | 68.8% [62.5, 78.1] | 98.8% [97.9, 100.0] | — | 10.0% [0.0, 20.0] | 4201 [2863, 4580] | — | ¥0.00535 [¥0.00491, ¥0.00577] | — |
| R5 (20) | 42.7% [0.0, 60.9] | 35.0% [0.0, 58.3] | 68.8% [62.5, 78.1] | 98.8% [97.9, 100.0] | — | 10.0% [0.0, 20.0] | 5145 [3835, 5892] | — | ¥0.00654 [¥0.00595, ¥0.00721] | — |
| R6a (20) | 26.3% [0.0, 35.3] | 20.0% [0.0, 33.3] | 63.7% [56.2, 68.8] | 98.8% [97.9, 100.0] | 63.7% [56.2, 68.8] | 5.0% [0.0, 8.3] | 4191 [3932, 4217] | 5453 [4944, 5466] | ¥0.00486 [¥0.00458, ¥0.00528] | ¥0.00146 |
| R6b (20) | 41.4% [0.0, 55.2] | 35.0% [0.0, 51.4] | 76.2% [68.8, 95.0] | 98.8% [97.9, 100.0] | 93.8% [90.0, 100.0] | 35.0% [0.0, 80.0] | 4676 [4371, 4890] | 5453 [4944, 5466] | ¥0.00633 [¥0.00598, ¥0.00686] | ¥0.00146 |

- R1 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 20}`; missing `0`.
- R3 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 20}`; missing `0`.
- R5 raw-pool recall source counts: `{"verified_e46_baseline_pool_metric": 20}`; missing `0`.
- R6a raw-pool recall source counts: `{"current_trial": 20}`; missing `0`.
- R6b raw-pool recall source counts: `{"current_trial": 20}`; missing `0`.

### 全新独立确认（仅 2-hop）

| Arm (n) | F1, 95% CI | EM, 95% CI | Visible recall, 95% CI | Raw pool recall, 95% CI | Fused shortlist recall, 95% CI | Model-visible complete evidence | Standalone P95 ms, 95% CI | Whole-case P95 ms, 95% CI | Allocated cost/question, 95% CI | Shared decompose cost/question |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 (40) | 35.9% [23.0, 49.1] | 22.5% [10.0, 35.0] | 71.2% [62.5, 80.0] | 100.0% [100.0, 100.0] | 100.0% [100.0, 100.0] | 45.0% [30.0, 60.0] | 1560 [1451, 1613] | 9610 [9071, 11344] | ¥0.00389 [¥0.00377, ¥0.00401] | ¥0.00000 |
| R3 (40) | 50.0% [37.4, 62.7] | 32.5% [17.5, 47.5] | 81.2% [72.5, 88.8] | 100.0% [100.0, 100.0] | 100.0% [100.0, 100.0] | 65.0% [50.0, 80.0] | 2063 [1988, 2225] | 9610 [9071, 11344] | ¥0.00447 [¥0.00423, ¥0.00473] | ¥0.00000 |
| R5 (40) | 50.7% [37.6, 63.6] | 32.5% [17.5, 47.5] | 81.2% [72.5, 88.8] | 100.0% [100.0, 100.0] | 100.0% [100.0, 100.0] | 65.0% [50.0, 80.0] | 3601 [3431, 5612] | 9610 [9071, 11344] | ¥0.00570 [¥0.00539, ¥0.00603] | ¥0.00000 |
| R6a (40) | 49.2% [35.2, 63.4] | 35.0% [20.0, 50.0] | 91.2% [85.0, 96.2] | 100.0% [100.0, 100.0] | 91.2% [85.0, 96.2] | 82.5% [70.0, 92.5] | 3917 [3598, 4046] | 9610 [9071, 11344] | ¥0.00458 [¥0.00444, ¥0.00473] | ¥0.00134 |
| R6b (40) | 53.3% [39.7, 66.6] | 37.5% [22.5, 52.5] | 86.2% [78.8, 92.5] | 100.0% [100.0, 100.0] | 97.5% [93.8, 100.0] | 72.5% [57.5, 85.0] | 4423 [4256, 4904] | 9610 [9071, 11344] | ¥0.00515 [¥0.00493, ¥0.00538] | ¥0.00134 |

- R1 raw-pool recall source counts: `{"current_trial": 40}`; missing `0`.
- R3 raw-pool recall source counts: `{"current_trial": 40}`; missing `0`.
- R5 raw-pool recall source counts: `{"current_trial": 40}`; missing `0`.
- R6a raw-pool recall source counts: `{"current_trial": 40}`; missing `0`.
- R6b raw-pool recall source counts: `{"current_trial": 40}`; missing `0`.

#### 配对 F1 差异（R6 对照臂）

| Cohort | Pair | Δ F1 | Group bootstrap 95% CI | Pairs | Support groups |
|---|---|---:|---:|---:|---:|
| historical_diagnosis | R6a-R1 | 0.0039 | [-0.0779, 0.0755] | 60 | 15 |
| historical_diagnosis | R6a-R3 | -0.0400 | [-0.0970, 0.0020] | 60 | 15 |
| historical_diagnosis | R6a-R5 | -0.0567 | [-0.1429, -0.0005] | 60 | 15 |
| historical_diagnosis | R6b-R1 | 0.0623 | [-0.0198, 0.1807] | 60 | 15 |
| historical_diagnosis | R6b-R3 | 0.0185 | [-0.0122, 0.0704] | 60 | 15 |
| historical_diagnosis | R6b-R5 | 0.0017 | [-0.0369, 0.0503] | 60 | 15 |
| fresh_confirmation | R6a-R1 | 0.1332 | [0.0154, 0.2542] | 40 | 40 |
| fresh_confirmation | R6a-R3 | -0.0076 | [-0.1242, 0.1113] | 40 | 40 |
| fresh_confirmation | R6a-R5 | -0.0151 | [-0.1245, 0.0955] | 40 | 40 |
| fresh_confirmation | R6b-R1 | 0.1738 | [0.0468, 0.3049] | 40 | 40 |
| fresh_confirmation | R6b-R3 | 0.0330 | [-0.0284, 0.1082] | 40 | 40 |
| fresh_confirmation | R6b-R5 | 0.0256 | [-0.0244, 0.0896] | 40 | 40 |

#### 证据文件

- `docs/reviews/evidence/exp-e47/scope.json`
- `docs/reviews/evidence/exp-e47/manifest.json`
- `docs/reviews/evidence/exp-e47/pool_provenance.json`
- `docs/reviews/evidence/exp-e47/summary.json`
- `docs/reviews/evidence/exp-e47/historical_diagnosis_trials.json`
- `docs/reviews/evidence/exp-e47/fresh_confirmation_trials.json`

<!-- E4.7 R6 FORMAL RESULTS: END -->

## 结论与边界

历史高跳诊断的 R6b 可见完整证据由 R3 的 15% 提升至 26.67%，但两臂 F1 差的 CI 跨零。R6a 相对 R5 的历史 F1 配对差为 −0.0567，CI [−0.1429,−0.0005]，保留这一退化结果。新隔离 2-hop 中，两种 R6 均显著优于 R1，R6b 相对 R3 不显著。R6a 在新集的完整证据覆盖 82.5% 高于 R6b 的 72.5%，但 F1 49.2% 低于 R6b 的 53.3%，表明证据入选与答案生成之间仍有差距。独立确认集只包含 2-hop，不能据此建立高跳泛化结论。

归档入口 [冻结范围](evidence/exp-e47/scope.json) · [正式 manifest](evidence/exp-e47/manifest.json) · [候选池核验](evidence/exp-e47/pool_provenance.json) · [离线重算汇总](evidence/exp-e47/summary.json) · [历史逐题](evidence/exp-e47/historical_diagnosis_trials.json) · [隔离逐题](evidence/exp-e47/fresh_confirmation_trials.json) · [逐笔成本](evidence/exp-e47/billing.json)。
