# P1-01（E1.5）真实执行轨迹五组对照报告（真实运行 + 2026-12-17 离线修正）

日期 2026-12-17；分支 `exp/e4-rag-e2e` 基线 `c52d828`。实现：`benchmarks/experiments/e1_evaluator_accuracy/p1_01_e15_five_group.py`。
数据：`docs/reviews/evidence/exp-e15/p1_01_detail_rows.json`（180 条逐条明细）、`p1_01_summary.json`（全部指标由明细计算）、`p1_01_cost_pilot.json`。

## 数据与抽样
- 来源：`agenthub_e3_platform_1214_20261217` E3 真实运行 + Oracle V3 重评；过滤 `evidence_gaps==[]`、`missing_reply_count==0`、`v3_label in {PASS,FAIL}`（完整证据 1,722 条）。
- 抽样 seed 20261217，n=180：Oracle V3 PASS 115 / FAIL 65；
  cohorts {'dev60': 33, 'new_independent100': 61, 'original_holdout100': 64, 'val40': 22}；覆盖 S01–S10、B0/B1 两臂与 3 repetition。
- 逐条明细字段：`case_result_id, case_key, scenario_id, arm, repetition_index, cohort, oracle_v3_label, oracle_v3_reason_codes,
  pred_A..pred_E, A_usage/B_usage(prompt_tokens/completion_tokens/latency_ms/finish_reason), A_reason, B_reason,
  expected_approval_decisions, stop_reason, executed_tool_sequence, executed_turn_count, approval_decision_count, business_outcome_passed`。

## 五组定义（修正后，正类 = PASS）
- A：最终回复 LLM Judge（1214, T=0, enable_thinking=False, max_tokens=256）。
- B：最终回复 + 已记录工具轨迹 LLM Judge（同模型同参数，仅多工具轨迹）。
- C：真实工具调用检查（按 `expected` 的 min_turns/approval_decisions + 工具序列；S02/S07 合法零工具场景允许零工具）。
- D：C 的工具检查 + 独立业务状态 `observation["business_outcome"]["passed"]`（DB 实字段名为 `passed`，无 `success`）。
- E：AgentHub 原生评测链路：`EvaluatorRegistry().evaluate("INTERACTIVE", expected, observation)` 的 `task_success`（未调用 `graders.py`）。
- 真值 = Oracle V3。**正例 = PASS（任务成功）**：TP=`pred==PASS & truth==PASS`；FN=`pred==FAIL & truth==PASS`；
  FP=`pred==PASS & truth==FAIL`；TN=`pred==FAIL & truth==FAIL`；UNKNOWN 单列。
  `FPR_all=FP/actual_fail`；`FPR_decided=FP/(FP+TN)`；`FNR=FN/actual_pass`；
  `Failure Recall (all)=TN/actual_fail`；`Failure Recall (decided)=TN/(TN+FP)`；`Coverage=decided/n`。

## 结果（由 `_metrics_from_detail(rows)` 直接由 180 条明细计算）

| 组 | TP | FN | FP | TN | UNKNOWN | Coverage | FPR_all | FPR_decided | FNR | FailRecall(all) | FailRecall(decided) | cost_cny |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A | 14 | 44 | 2 | 44 | 76 | 0.5778 | 0.0308 | 0.0435 | 0.3826 | 0.6769 | 0.9565 | 0.136118 |
| B | 21 | 61 | 7 | 52 | 39 | 0.7833 | 0.1077 | 0.1186 | 0.5304 | 0.8000 | 0.8814 | 0.143364 |
| C | 105 | 10 | 30 | 35 | 0 | 1.0000 | 0.4615 | 0.4615 | 0.0870 | 0.5385 | 0.5385 | 0 |
| D | 105 | 10 | 30 | 35 | 0 | 1.0000 | 0.4615 | 0.4615 | 0.0870 | 0.5385 | 0.5385 | 0 |
| E | 115 | 0 | 39 | 26 | 0 | 1.0000 | 0.6000 | 0.6000 | 0.0000 | 0.4000 | 0.4000 | 0 |

- 总成本 **¥0.279482**（prompt 94069 / completion 11418，真实 1214 usage 回执）；A ¥0.136118，B ¥0.143364，C/D/E ¥0。
- Cost Pilot：10 条 × A/B=20 次，prompt 5223 / completion 617，¥0.015382；full 180×A/B=360 次，prompt 94069 / completion 11418，¥0.279482。
- **E 组真实差距**：原生 INTERACTIVE `task_success` 判 PASS 154/180，但 Oracle V3 只有 115 PASS；**39 个 Oracle V3 FAIL 被放行**（FPR_all=.6000），其不覆盖 Oracle V3 的回复真实性/越权语义校验。E 的 FNR=0（115 个真 PASS 全报 PASS）。
  A/B 的 UNKNOWN 仍很多，Coverage A .5778 / B .7833。
- 修正记录：正负类定义曾按 FAIL 为正类，已按 E1 报告统一改回 PASS 为正例，并重算所有计数（旧 summary 的 tp/fn/fp/tn 已被替换）。
  同时修正 `_d_rule` 读取真实字段 `business_outcome.passed`、`_c_rule` 按 `expected` 的 min_turns/approval_decisions 及 S02/S07 零工具合法场景判定。
