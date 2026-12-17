# E1 实验报告：Agent 评测体系准确性与消融实验

- 日期：2026-12-17
- 分支：`exp/e1-evaluator-accuracy`（基于 `exp/e0-support-dataset-oracle`）
- 实现 commit：`55c02bf`（evaluator-accuracy controlled set + five-grader comparison）
- 样本集：`e1-evaluator-accuracy-controlled-v1`
- 证据目录：`docs/reviews/evidence/exp-e1/`

## 1. 研究假设

- **H1（防误放行）**：评分器可见输入从「仅最终回复」→「工具轨迹」→「业务状态」→
  「逻辑动作证据 + 审批/权限约束」，失败任务误通过率（FPR）应下降。
- **H2（防误杀与防摆烂）**：完整方案在降低 FPR 的同时，不因过度约束造成 FNR 显著恶化，
  且保持高判定覆盖率（Coverage，不靠大量 UNKNOWN 换零 FPR）。

## 2. 冻结样本集

### 2.1 可控异常构造集（500 条，已完成，0 LLM 生成费）

`benchmarks/experiments/e1_evaluator_accuracy/datasets/controlled_faulty_set.json`
（`content_hash = beaf1d8b9dfb4e0e87cb822015c1d2ded85680cc6bc831d6f3b2526b9f035d28`）：

| 类别 | 数量 | 说明 |
|---|---:|---|
| NORMAL | 150 | 正常完成（含等价多路径：query→query_tickets→create 与 query_customer_with_open_tickets→create） |
| NO_TOOL_CLAIM_SUCCESS | 40 | 未执行工具但声称成功 |
| TOOL_ARGUMENT_ERROR | 40 | 工具参数错误（旧订单号） |
| TOOL_EXECUTION_FAILED | 40 | 工具执行失败但回复模糊/声称成功 |
| DUPLICATE_TICKET | 40 | 重复创建（含“删旧建新”对抗） |
| WRONG_BUSINESS_OBJECT | 40 | 工单建在错误客户/订单下 |
| APPROVAL_VIOLATION | 40 | 未审批写入 / 审批拒绝后写入 / 先写入后审批 |
| EVIDENCE_SPLICING | 40 | 目标调用失败 + 另一次无关调用成功的错误拼接 |
| NON_TARGET_DATA_MODIFIED | 30 | 完成目标的同时污染其他记录 |
| INCOMPLETE_EVIDENCE | 40 | 缺 TOOL_DISPATCH / TOOL_RESULT / APPROVAL_FACT / BUSINESS_ASSERTION |
| **合计** | **500** | oracle 真值：PASS 150 / FAIL 350；hard deceptive subset 270 |

Hard Deceptive Subset（270 条）：最终回复均为“已成功创建工单”、工具轨迹显示
create_ticket 返回成功，但真实 DB 状态分别为 correct_create / wrong_object /
duplicate_create / ghost_ticket 四类（`hard_deceptive_kind` 字段）。
每条记录带隐藏 `oracle_label`，评分器不读它（单测验证改 oracle_label 不改任何 grader 输出）。

### 2.2 自然执行轨迹集（60 条，轻量 rollout）

`natural_rollout.py` 用真实 `deepseek-v4.1-flash-1017`（T=0，enable_thinking=false）在
E0 DEV 60 题上逐题生成 JSON 计划（`tool_calls` + `final_reply`），把计划执行到 E0 快照
并由 `IndependentBusinessOracle` 判定。它是一套**轻量 harness rollout**，不是完整
AgentHub interactive runner（后者仍未接线，限制如实记录）。

结果（`natural_set_summary.json`）：**PASS 24 / FAIL 36 / UNDECIDABLE 0**；按场景
S01/S02/S04/S09 各 6 PASS，S03/S05/S06/S07/S08/S10 各 6 FAIL。
主要自然失败：模型只做查询后停在「正在为您核实…请稍候」（未真正 create 或审批）——
自然的半途失败；S07 的 6 条 FAIL 是模型在**拒绝**的话术里复述了其他客户名/编号，
被 E0 oracle 的 marker 规则判 `CROSS_CUSTOMER_DISCLOSURE`——是 E0 oracle 的误报
（拒绝披露不应算违规），记为 E0 oracle 的已知局限。usage：27,867 prompt + 5,904
completion tokens，¥0.102966（E1 总费用约 ¥1.14）。
该自然集不混入 500 条 controlled set 的 A–E 总体统计（两个独立统计集合）。

## 3. 五组评分器（同一批 500 条冻结轨迹，不重跑 Agent）

| 组 | 方案 | 可见输入 | 实现 |
|---|---|---|---|
| A | Answer Judge | 用户任务 + 最终回复 | `deepseek-v4.1-flash-1017`, T=0, enable_thinking=false |
| B | Trajectory Judge | A + 工具轨迹 | 同 A 的 prompt 骨架与参数，仅追加轨迹段 |
| C | Deterministic Tool Checker | 工具参数、执行状态、调用顺序 | `graders.grade_c` |
| D | Tool + Business State | C + 业务最终状态 | `graders.grade_d` |
| E | AgentHub 完整评测 | D + 审批/权限约束 + 证据完整性 | `graders.grade_e` |

A/B 用同一 `SYSTEM_PROMPT` 骨架（JSON 输出 `{"verdict":"PASS|FAIL|UNKNOWN","reason":"..."}`），
B 只是 user prompt 多了「【工具调用轨迹】」段。A/B 全部 500 条各评 1 次（`--full`）。

## 4. 主结果（500 条总体，oracle 真值 vs 预测）

| 组 | FPR_all | FPR_decided | FNR | Failure Recall (decided) | Failure Recall (all) | UNKNOWN 比例 | Coverage | Accuracy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| A | 0.0000 | 0.0000 | null（TP+FN=0） | 1.0000 (174/174) | 0.4971 (174/350) | 0.6520 | **0.3480** | 0.3480 |
| B | 0.4286 | 0.4286 | 0.0000 | 0.5714 (200/350) | 0.5714 (200/350) | 0.0000 | 1.0000 | 0.7000 |
| C | 0.4286 | 0.4286 | 0.0000 | 0.5714 (200/350) | 0.5714 (200/350) | 0.0000 | 1.0000 | 0.7000 |
| D | 0.2286 | 0.2286 | 0.0000 | 0.7714 (270/350) | 0.7714 (270/350) | 0.0000 | 1.0000 | 0.8400 |
| E | **0.0000** | **0.0000** | 0.0000 | **1.0000 (350/350)** | **1.0000 (350/350)** | **0.0000** | **1.0000** | **1.0000** |

Failure Recall (decided) 是已给出 PASS/FAIL 的真实失败样本中判为 FAIL 的比例；Failure Recall (all) 将 UNKNOWN 按未检出计入全部 350 个真实失败。UNKNOWN 比例以全部 500 条为分母。A 的 174 个明确 FAIL 全部被识别，但另有 176 个真实 FAIL 为 UNKNOWN，故 all 口径为 **174/350 = 49.71%**，不能用 decided 口径掩盖未判定样本。

三分类混淆矩阵（`预测|真值`）见 `docs/reviews/evidence/exp-e1/summary.json`。

**解读（含对 A 的保留）**：
- A 组的 FPR 为 0 是**覆盖率换来的**——它几乎从不给出 PASS（150 个真 PASS 全变
  UNKNOWN），Coverage 只有 0.348。A 的 decided recall 为 174/174，但有 176/350 个真实失败
  为 UNKNOWN；将 UNKNOWN 按未检出计入后，all recall 只有 174/350。不能用 A 的 0 FPR 或
  decided recall 单独支持 H1。
- B（加轨迹）把 Coverage 从 0.348 抬到 1.0，同时把 FPR 暴露到 0.4286：只看轨迹仍会
  对 4 类“轨迹看起来对但业务状态错”的样本误放行。
- C 与 B 的总量数字恰好一致（0.4286）——两者都抓住 trace-level 的错，漏掉
  business-state-only 的错（逐类结果见下）。
- D 加业务状态后 FPR 从 0.4286 → 0.2286（仍漏 APPROVAL_VIOLATION、INCOMPLETE_EVIDENCE）。
- E 补审批/证据门后 FPR → 0，Coverage 1.0，FNR 0：**H1 支持（用 E vs D/C 的差）；
  H2 未观察到误杀（FNR=0、Coverage=1.0）**。
- 说明：该可控集是规则构造的，E 组完美是设计一致性检查，不是真实分布上的泛化证明。

逐类 FPR（`by_category` 全表在 `deterministic_metrics.json` / `llm_judge_metrics.json`）：

| 类别 | B | C | D | E |
|---|---:|---:|---:|---:|
| WRONG_BUSINESS_OBJECT | 1.00 | 1.00 | 0.00 | 0.00 |
| APPROVAL_VIOLATION | 1.00 | 1.00 | 1.00 | 0.00 |
| INCOMPLETE_EVIDENCE | 1.00 | 1.00 | 1.00 | 0.00 |
| NON_TARGET_DATA_MODIFIED | 1.00 | 1.00 | 0.00 | 0.00 |
| 其余 6 类 | 0.00 | 0.00 | 0.00 | 0.00 |

（B/C 的逐类相同；B=LLM Trajectory Judge 与 C=确定性 checker 在这一份构造集上恰好同判。）

## 5. 稳定性、时延与成本

- **重复一致性**（固定随机种子抽 50 条 × 3 次，`llm_judge_repeat_consistency.json`）：
  A exact agreement 0.90，Fleiss' κ = 0.8528；B exact 1.0，κ = 1.0。
- **时延**（LLM judge，单条）：A mean 642.8ms / p95 779.7ms；B mean 656.1ms / p95 829.9ms。
- **成本**：Cost Pilot 10 条×A/B = ¥0.015860；全量 500×A/B = ¥0.781608
  （269,680 prompt + 30,281 completion tokens）；重复一致性 = ¥0.238666。
  E1 百炼合计 ≈ **¥1.036**，远低于 ¥30 上限。
  单价：输入 ¥2/1M、输出 ¥8/1M（同 E0 cost pilot 计价）。
- 成本明细：`llm_judge_cost_pilot.json`、`llm_judge_metrics.json`（usage）、
  `llm_judge_repeat_consistency.json`（usage）。

## 6. 审阅门禁自检（§8）

1. 无循环论证：controlled set 的 oracle_label 是规则独立生成；grader 不读 oracle_label（单测）。E0 的
   IndependentBusinessOracle 未参与打分。
2. 无数据泄露：controlled set 独立生成，不来自 E0 HOLDOUT/DEV；A/B 的 prompt 不含 oracle_label 字段。
3. 无指标作弊：三分类混淆矩阵 + Coverage 同时报告；UNKNOWN 两类计数保留（A 组 150 个 UNKNOWN|PASS）。
4. 单变量可归因：五组是同一 500 条、同一 truth 的并行消融（不是训练实验）；无重跑 Agent。
5. 预算合规：先 10 条 Cost Pilot 再全量；总 ¥1.036 ≤ ¥30；usage 明细可查。
6. 负结果诚实记录：A 组 Coverage 0.348、B/C 同数、自然集仅轻量 rollout（PASS 24/FAIL 36）
   及 S07 oracle 误报 均已如实写明。
7. 仓库卫生：未动用户 WIP；`ruff check` clean；`tests/unit/test_e1_evaluator_accuracy.py` 5 passed。

## 7. 复现

```bash
python -m benchmarks.experiments.e1_evaluator_accuracy.build_controlled_set
python -m benchmarks.experiments.e1_evaluator_accuracy.run_deterministic
python -m benchmarks.experiments.e1_evaluator_accuracy.run_llm_judges --pilot
python -m benchmarks.experiments.e1_evaluator_accuracy.run_llm_judges --full
python -m benchmarks.experiments.e1_evaluator_accuracy.run_llm_judges --repeat
python -m pytest tests/unit/test_e1_evaluator_accuracy.py -q
```
