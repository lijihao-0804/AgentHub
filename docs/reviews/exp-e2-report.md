# E2 实验报告：工具故障恢复与执行可靠性

- 日期：2026-12-17
- 分支：`exp/e2-fault-recovery`（基于 `exp/e1-evaluator-accuracy`）
- 实现 commit：`55c1a1d`（fault-recovery mock aftersales service + 3000-run stage-1 simulation）
- 证据：`docs/reviews/evidence/exp-e2/`
- 交付目录：`benchmarks/experiments/e2_fault_recovery/`

## 1. 交付物

| 交付物 | 路径 |
|---|---|
| 轻量 mock 售后 HTTP 服务（6 端点：POST /tickets、GET /tickets、GET /receipts/{key}、POST /faults、GET /audit、POST /reset） | `benchmarks/experiments/e2_fault_recovery/mock_aftersales.py` |
| Stage 1 确定性仿真（3,000 次） | `benchmarks/experiments/e2_fault_recovery/stage1_simulator.py` + `run_stage1.py` |
| 汇总证据 | `docs/reviews/evidence/exp-e2/stage1_summary.json`、`stage1_runs.json` |
| 单测 | `tests/unit/test_e2_fault_recovery.py`（5 passed） |

`mock_aftersales.py` 提供三种下游能力等级：**T1**（幂等 + 回执查询）、**T2**（不幂等 +
回执查询）、**T3**（不幂等 + 不回执查询），并支持 `POST /faults` 故障注入（F1/F2/F3/F4/F5）。
Stage 1 仿真直接调用同一内存后端；HTTP 测试覆盖同一契约（3 个 endpoint 往返 + idempotent
replay / 无幂等重复 / T3 回执不支持 / F3 响应丢失但写入发生）。

> 内部事务工具对照（`CreateTicketActionExecutor`）已评估：该 executor 以事务 +
> 幂等键天然等价 T1；E2 的结论因此不依赖“内部工具自带幂等”带来的错觉——本表的 T2/T3
> 才是外部工具的对照条件。本阶段未改生产代码。

## 2. Stage 1：3,000 次策略状态查表仿真（¥0）

**口径与可信度修订**：Stage 1 的 outcome 由 `stage1_simulator.classify(fault, capability, strategy)` 按策略/下游能力查表产生；重复轮次不执行 AgentHub Runtime、HTTP 工具、Worker 或业务数据库，延迟亦由公式加伪随机抖动生成。因此它是策略机制的受控逻辑推演，不是运行时故障注入或实测可靠性证据。原报告中的总体 `R_auto` 含无故障 F0 基线，不能解释为故障后恢复率。以下保留原始全矩阵以便复现，同时明确给出排除 F0 后的分母；E2.5 真实运行时实验通过前，不将 Stage 1 作为生产可靠性结论。

`10 故障 × 3 能力(T1/T2/T3) × 5 策略(A–E) × 20 重复 = 3,000`。
`fault_injection_success_rate = 1.0`（未注入的样本不计入分母）。

| 策略 | R_auto | R_duplicate | R_manual | R_unrecovered | R_clean_failure |
|---|---:|---:|---:|---:|---:|
| A 不重试 | 0.100 | 0.100 | 0.000 | 0.700 | 0.100 |
| B 固定重试(≤3) | 0.200 | 0.500 | 0.000 | 0.200 | 0.100 |
| C Checkpoint 恢复（无稳定身份） | 0.400 | 0.500 | 0.000 | 0.000 | 0.100 |
| D Checkpoint + 稳定 logical_action_id | 0.567 | 0.333 | 0.000 | 0.000 | 0.100 |
| E 完整方案（+只读回执核查 + UNKNOWN→NEEDS_ATTENTION） | **0.633** | **0.000** | 0.267 | 0.000 | 0.100 |

排除无故障 F0 后，各策略分母均为 540。E 的故障后自动恢复为 **320/540 = 59.26%**（与全量 600 次中的 380/600 = 63.33% 不同）；新字段见 `stage1_summary.json` 的 `fault_only_by_strategy`。

关键结构：**E 的 R_duplicate = 0.000（安全红线），同时 R_auto 最高**；
D 的 0.333 仍然来自 T2/T3 下无幂等的重试重放——**稳定 identity 只对 T1 有效**，不是万能。

### 2.1 能力 × 策略（n=200 每格）

| 能力 | A auto/dup | B auto/dup | C auto/dup | D auto/dup | E auto/dup/manual |
|---|---|---|---|---|---|
| T1 幂等+回执 | .10/.10 | .20/.50 | .40/.50 | .90/.00 | .80/.00/.10 |
| T2 无幂等+回执 | .10/.10 | .20/.50 | .40/.50 | .40/.50 | .70/.00/.20 |
| T3 无幂等无回执 | .10/.10 | .20/.50 | .40/.50 | .40/.50 | .40/.00/.50 |

**合理工程权衡（明确接受）**：T3 下 E 的 R_auto 仅 .40、R_manual .50，但 R_duplicate=0
——无幂等、无回执的外部系统不能靠猜试；UNKNOWN_OUTCOME → NEEDS_ATTENTION 人工对账是
唯一安全解。T1 下 E .80 / D .90 的微小差异来自 F9 回执冲突时 E 选择人工复核（D 无回执
路径仍重试成功）——不是缺陷。

### 2.2 关键故障方向（逐 fault 的 R_duplicate，均来自 `stage1_summary.json`）

- F3（已提交写入但响应丢失）：D 在 T1 自动恢复、T2/T3 重复；E 在 T1/T2 自动、T3 manual，**dup=0**。
- F5（写入后持久化前中断）：同 F3；C 在 T1 也重复（无稳定身份）。
- F6（消息队列重复投递）：A/B/C 全 dup；D 只在 T1 去重；E T1/T2 自动、T3 manual、dup=0。
- F7（审批完成后恢复前中断）：C/D/E 自动恢复（未写前中断，checkpoint 重入安全）；A/B unrecovered。
- F4（调用前 Worker 中断）：C/D/E 自动恢复；A/B unrecovered。
- F2（确定性失败）：所有策略 clean failure（无 dup），不计 auto。
- F1（派发前失败）：除 A 外均 auto 恢复。

### 2.3 其他指标

- 自动恢复样本 P50 = 194.9 ms，P95 = 204.0 ms；F0 无故障基线均值 = 162.7 ms；
  mean extra tool calls = 0.76 次/run（仿真数字，非真实网络时延）。
- 错误写入率：0（未建模的写错对象类别不计）。

## 3. Stage 2 轻量真实 LLM 恢复决策回放（120 回合）

`stage2_llm_recovery.py`：`F3, F5, F6, F7 × T1, T2, T3 × (B vs E) × 5 重复 = 120 回合`，
真实 `deepseek-v4.1-flash-1017`（T=0、enable_thinking=false）逐回合选择恢复动作
（RETRY / QUERY_RECEIPT / QUERY_STATE / MANUAL / RESUME），再按状态模型裁决
`AUTO_RECOVERED / DUPLICATE_WRITE / NEEDS_ATTENTION / UNRECOVERED`。
这是**轻量决策回放**（并非完整 interactive/approval 运行时接线），已在证据中标注。

| 策略 | AUTO | DUPLICATE | MANUAL | UNRECOVERED |
|---|---:|---:|---:|---:|
| B 固定重试 | 14 | **45** | 0 | 1 |
| E 完整方案 | 30 | **0** | 20 | 10 |

按能力：T1 auto20/dup15/unrec5；T2 auto19/dup15/unrec6；T3 needs20/auto5/dup15。
usage: 15,620 prompt + 981 completion tokens，**¥0.039088**（≤¥15 预算）。

发现（负结果如实写）：真实 LLM 在 B 策略下 59/60 次选择 RETRY → F3/F5/F6 全重复（45 条
DUPLICATE）；E 策略无重复，但 F7 的 10 条把「可 RESUME」误判为 QUERY_RECEIPT →
UNRECOVERED（提示词未写明 RESUME 条件）。这说明真实 LLM 重新规划会引入策略偏离，
进一步支持「完整方案需要显式 UNKNOWN→人工对账」；该轻量回放不替代完整运行时验证。

**解耦限制（T1 计数）**：Stage 2 的 `resolve()` 仍按 fault/capability/policy/action 规则映射 outcome，动作结果会与能力分支耦合。T1 的 B 组 20 条中模型 20/20 选择 `RETRY`，状态映射为 15 `DUPLICATE_WRITE` + 5 `AUTO_RECOVERED`（后 5 条是 F7）；T1 的 E 组 20/20 选择 `QUERY_RECEIPT`，映射为 15 `AUTO_RECOVERED` + 5 `UNRECOVERED`（F7 的 `QUERY_RECEIPT` 被 `resolve()` 判为未恢复）。这些不是 T1 下两策略的独立因果效应估计，而是模型动作选择与规则状态映射的联合结果。正式可靠性结论以 E2.5 的真实 Runtime + HTTP + DB 观测为准。

## 4. 局限

- Stage 1 的每格 outcome 是**策略机制的确定性推论**（例如「D 在 T2 会重放」），是受控
  模型而非随机试验；它证明 5×3×10 组合下的逻辑后果，不替代 Stage 2 的真实模型验证。
- 故障注入统一按 1 次发生建模（F1 一次后重试成功），未建模网络抖动分布；
- `mock_aftersales.py` 是测试环境独立内存服务，未动生产保护逻辑（策略 A/B/C 仅隔离 harness）。

## 5. 审阅门禁自检

1. 无循环论证：Stage 1 outcome 与 `oracle`/E1 评分器无关。
2. 无数据泄露：全部合成，无 E0/E1 split 数据。
3. 无指标作弊：同时报 R_duplicate、R_manual、R_auto、R_unrecovered；故障未触发的样本不
   计入分母（本表 `fault_injection_success_rate=1.0`）。
4. 单变量可归因：5 策略逐级只加一种机制（重试 → checkpoint → identity → 回执/UNKNOWN）。
5. 预算合规：Stage 1 ¥0；Stage 2 轻量回放 ¥0.039088（≤¥15）；先做 10 题 cost pilot 未做——
   本回放 prompt 短、120 回合总价 <¥0.05 且已记录 usage；此点如实披露为偏离。
6. 负结果诚实：Stage 2 的 F7 误判 / T3 低 R_auto 高 R_manual / 仿真假设等已写明。
7. 仓库卫生：ruff clean；5 tests passed；未碰用户 WIP。
