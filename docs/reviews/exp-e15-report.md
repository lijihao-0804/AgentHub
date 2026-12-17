# P1-01（E1.5）真实执行轨迹五组对照报告（重做，真实运行）

日期 2026-12-17；分支 `exp/e4-rag-e2e` 基线 `c52d828` 之后；实现 commit `ae959eb`。
测试：`python -m pytest tests/unit/test_p1_01_e15_evidence.py -q` → 3 passed；`ruff check` clean。
实现：`benchmarks/experiments/e1_evaluator_accuracy/p1_01_e15_five_group.py`
数据：`docs/reviews/evidence/exp-e15/p1_01_detail_rows.json`（180 行逐条明细）、
`p1_01_summary.json`（全部指标由脚本从明细计算）、`p1_01_cost_pilot.json`。

## 数据与抽样
- 来源：`agenthub_e3_platform_1214_20261217` 的 E3 真实运行 + `oracle_v3_rescore` 的 Oracle V3 重评。
- 过滤：`evidence_gaps==[]`、`missing_reply_count==0`、`v3_label in {PASS,FAIL}`；完整证据 1,722 条。
- 抽样：seed 20261217，随机 180 条：Oracle V3 PASS 115 / FAIL 65；
  cohorts {'dev60': 33, 'new_independent100': 61, 'original_holdout100': 64, 'val40': 22}；覆盖 S01–S10 共 10 个场景、B0/B1 两臂与 3 个 repetition。
- 逐条明细字段：`case_result_id, case_key, scenario_id, arm, repetition_index, cohort, oracle_v3_label,
  oracle_v3_reason_codes, pred_A..pred_E, A_usage/B_usage(prompt_tokens/completion_tokens/latency_ms/finish_reason), A_reason, B_reason`。

## 五组定义
- A：最终回复 LLM Judge（1214，T=0，enable_thinking=False，max_tokens=256）。
- B：最终回复 + 已记录工具轨迹 LLM Judge（同模型同参数；与 A 唯一区别是加工具轨迹）。
- C：真实工具调用检查（确定性；stop_reason==goal_met 且有 executed tool sequence → PASS）。
- D：工具调用 + 独立业务状态（读取 observation.business_outcome → PASS/FAIL）。
- E：**AgentHub 原生评测链路**：`packages.evaluation.metrics.EvaluatorRegistry().evaluate("INTERACTIVE", expected, observation)` 的 `task_success`，未调用实验专用 `graders.py`。
- 真值：Oracle V3 (`oracle_v3_label`)。
- 混淆口径：TP=pred FAIL & truth FAIL；FN=pred PASS & truth FAIL；FP=pred FAIL & truth PASS；TN=pred PASS & truth PASS；UNKNOWN 独立计。
  `FPR_all=FP/(FP+TN)`（分母为全部 truth PASS）；`FPR_decided=FP/(FP+TN_decided)`；`FNR=FN/全部 truth FAIL`；
  `Failure Recall (all)=TP/全部 truth FAIL`；`Failure Recall (decided)=TP/(TP+FN)`；`Coverage=decided/n`；`UNKNOWN rate=unknown/n`。

## 结果（全部来自 summary，summary 由 `_metrics_from_detail` 从逐条明细计算）

| 组 | TP | FN | FP | TN | UNKNOWN | Coverage | FPR_all | FPR_decided | FNR | FailRecall(all) | FailRecall(decided) | cost_cny |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A | 44 | 2 | 44 | 14 | 76 | 0.5778 | 0.3826 | 0.7586 | 0.0308 | 0.6769 | 0.9565 | 0.136118 |
| B | 52 | 7 | 61 | 21 | 39 | 0.7833 | 0.5304 | 0.7439 | 0.1077 | 0.8000 | 0.8814 | 0.143364 |
| C | 38 | 27 | 33 | 82 | 0 | 1.0000 | 0.2870 | 0.2870 | 0.4154 | 0.5846 | 0.5846 | 0 |
| D | 0 | 65 | 0 | 115 | 0 | 1.0000 | 0.0000 | 0.0000 | 1.0000 | 0.0000 | 0.0000 | 0 |
| E | 26 | 39 | 0 | 115 | 0 | 1.0000 | 0.0000 | 0.0000 | 0.6000 | 0.4000 | 0.4000 | 0 |

- 总成本：**¥0.279482**；tokens prompt 94069 / completion 11418（真实 1214 usage回执）。
  - A ¥0.136118，B ¥0.143364；C/D/E ¥0。
  - 10 条 Cost Pilot（A+B 各 10）= 20 次调用，prompt 5223 / completion 617，¥0.015382，低于 ¥3 预算。
- 观察：A/B 的 UNKNOWN 比例高（0.4222/0.2167），coverage 只有 0.5778/0.7833；
  E 组 FPR_all 0 但 FNR 0.6000（只抓到 26/65 真失败）→ AgentHub 原生 INTERACTIVE 的 task_success 不覆盖 Oracle V3 的回复语义失败类别。
  D 组只依据 business_outcome 因此全判 PASS。以上是真实结果，未修饰。
- 复现命令：
  `.venv/Scripts/python.exe -m benchmarks.experiments.e1_evaluator_accuracy.p1_01_e15_five_group --pilot`
  `.venv/Scripts/python.exe -m benchmarks.experiments.e1_evaluator_accuracy.p1_01_e15_five_group`
