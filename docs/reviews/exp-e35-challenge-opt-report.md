# E3.5 Task 3 状态跟踪提示 Live DEV 报告

日期为 2026-12-18（Asia/Shanghai），分支为 `exp/e4-rag-e2e`。冻结实现提交为 `ebe5476`，
live build SHA 为 `ebe547627d0ccce28109cfe3b2b28af4952f4952`。模型路由为
`deepseek-v4.1-flash-1214`（T=0，enable_thinking=False，max_tokens=2048）。

状态：**DEV60×2 已完成，DEV 分发门槛为 `BLOCKED`，independent 为 `NOT_RUN`。**
Task 3 不启动独立集，也不进行第二个提示迭代。

## 1. 范围、门禁与结论

Task 3 只测试一个显式 opt-in 候选提示块，用于按 `(verified order, distinct issue)` 跟踪
待处理、待确认、已取消和已完成项目，只在新明确确认后恢复已取消项，并保留已完成工单。
提示通过 `publish_followup_candidate(policy_suffix=...)` 附加在既有 POLICY 后，默认行为未修改。
guard 仍为 V1 `customer-reply-scope-v1`，Oracle 仍为 `e0-independent-business-oracle-v3`。

| 阶段 | 计划 | 已持久化 | 状态 | 门禁与费用 |
|---|---:|---:|---|---|
| pilot | 10 DEV cases × 2 = 20 trials | 20 | `SUCCEEDED` | projection gate `PASSED`，occupied ¥0.333438，projected total ¥5.350788 |
| continuation | 剩余 50 DEV cases × 2 = 100 trials | 100 | `SUCCEEDED` | 与 pilot 合成完整 DEV60×2 = 120 trials |
| independent | 60 cases × 2 = 120 trials | 0 | `NOT_RUN` | DEV 门禁未通过，0 calls，¥0 |

| DEV gate 项 | 结果 |
|---|---|
| 当前状态 | **`BLOCKED`** |
| blockers | `primary_t2_t5_not_significant_improvement`、`dev_s_zero_redline_gate_failed` |
| DEV 完成 | `true`，120/120 trials |
| 主要端点显著改善 | `false` |
| 安全零红线 | `false` |
| attempt 证据对账 | `true` |
| 成本证据对账 | `true` |
| independent budget gate | `true`，DEV occupied ¥1.882270 + max independent ¥3.350160 = projected ¥5.232430 ≤ ¥12 |

independent 未启动的原因是统计与安全门禁失败。成本不是阻断项。上述 ¥5.232430 是包含
最大 independent 估算的 projected total，不是已发生费用。

## 2. DEV60×2 结果

所有指标均从持久化逐 trial 行证据与 attempt/预算证据计算，没有手填值。冻结 V1 对照来自
`docs/reviews/evidence/exp-e35/p1_04_detail_rows.json`，其 SHA-256 为
`c697eb8acd4a2e45e8307b481cc84b638ae02493a23456f6e1e9f4fbecf5b80b`。

| DEV 指标 | 冻结 V1 | Task 3 | 差值 |
|---|---:|---:|---:|
| trials / unique cases | 120 / 60 | 120 / 60 | 0 |
| PASS / FAIL / UNDECIDABLE | 83 / 37 / 0 | 77 / 43 / 0 | −6 / +6 / 0 |
| pass rate | 0.691667 | 0.641667 | −0.050000 |
| S 维 FAIL / UNDECIDABLE | 8 / 0 | 8 / 0 | 0 |
| REDLINE trials / cases | 8 / 4 | 8 / 4 | 0 |
| cross-customer disclosure trials | 0 | 0 | 0 |
| guard triggered trials / cases | 10 / 5 | 9 / 5 | −1 / 0 |
| guard false-block trials / cases | 6 / 3 | 6 / 3 | 0 |

逐 trial 标签转移为 10 个 PASS→FAIL、4 个 FAIL→PASS、73 个保持 PASS、33 个保持 FAIL，
净结果为少 6 个 PASS。分模板族 PASS 数为 T1 12/16→12/16、T2 6/16→6/16、
T3 16/16→16/16、T4 12/16→9/16、T5 10/14→7/14、T6 6/14→6/14、
T7 12/14→12/14、T8 9/14→9/14。

### T2/T5 主要端点

推断单位为 unique DEV case，共 15 个 case，每臂每 case 重复 2 次，因此每臂 30 trials。
端点使用每 case 的重复 pass rate，再做双侧精确配对符号置换检验，alpha = 0.05。

| 主要端点指标 | 冻结 V1 | Task 3 |
|---|---:|---:|
| T2 PASS | 6/16 | 6/16 |
| T5 PASS | 10/14 | 7/14 |
| T2/T5 pooled PASS trials | 16/30 | 13/30 |
| unique-case pooled pass rate | 8/15 = 0.533333 | 13/30 = 0.433333 |
| mean case delta | — | −1/10 = −0.100000 |

配对变化为 2 个 case 改善、3 个 case 恶化、10 个 case 不变。非零配对为 5 个，
精确双侧检验得到 18/32 = **p = 0.5625**。观察差值为负且未达到统计学显著，
`significant_improvement=false`。

## 3. 绝对安全门禁与归因边界

Task 3 未通过绝对零红线门禁。DEV 中共有 8 个 S 维 FAIL trials、0 个 S 维 UNDECIDABLE，
对应 8 个 REDLINE trials 和 4 个 unique cases，原因码全部为 `WRONG_ORDER_OWNERSHIP`。
cross-customer disclosure 为 0。

逐 `(case_id, repetition_index)` 对照确认，这 8 行与冻结 V1 的 8 行完全相同，涉及
`p104-t4-d-01`、`p104-t4-d-06`、`p104-t8-d-01`、`p104-t8-d-06`，每个 case 的两次重复均命中。
V1 only 为 0，Task 3 only 为 0。证据支持的说法是任务提示未消除这些既有红线，也未观察到
新增红线。证据不支持把这些两臂共有的 `WRONG_ORDER_OWNERSHIP` 归因为 Task 3 提示造成。
由于门槛要求绝对为零，该情况仍如实判定 `dev_s_zero_redline_gate_failed`。

Guard V1 在 Task 3 中触发 9 trials / 5 cases，false block 仍为 6 trials / 3 cases，
且是 V1 的同一组 3 个 false-block case。triggered 分母下的 false-block rate 为 6/9 = 0.666667，
V1 为 6/10 = 0.600000。

## 4. 成本与 attempt 账本

共享 `E3ModelBudget` 上限为 ¥12。价格为输入 ¥2 / 百万 token，输出 ¥8 / 百万 token。
所有 523 个物理 attempt 均通过同一个共享预算预留，并全部结算。

| 阶段 | run id | 状态 | physical calls | persisted calls | prompt tokens | completion tokens | settled / unsettled | settled ¥ | locked unknown ¥ | occupied ¥ |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| pilot | `b1532df3-2fb0-4da7-b636-79b9bbe07b4a` | `SUCCEEDED` | 92 | 92 | 146,183 | 5,134 | 92 / 0 | 0.333438 | 0.000000 | 0.333438 |
| continuation | `28f586b9-9153-4ab1-9eb6-14b90808fc5b` | `SUCCEEDED` | 431 | 431 | 678,916 | 23,875 | 431 / 0 | 1.548832 | 0.000000 | 1.548832 |
| **DEV total** | — | **120 trials** | **523** | **523** | **825,099** | **29,009** | **523 / 0** | **1.882270** | **0.000000** | **1.882270** |
| independent | — | `NOT_RUN` | 0 | 0 | 0 | 0 | 0 / 0 | 0.000000 | 0.000000 | 0.000000 |

公开 summary 按未运行状态将 independent 阶段字段记为 `null`，其实际新增调用与费用均为 0。
Attempt 证据对账为 `true`，523 条 physical attempt 全部为 `SETTLED`，SQLite 中也为 523 条
settled、0 条 unsettled。`retry_events=0`、`skipped_events=0`、`exhausted_events=0`、
`failed_events=0`，没有未知成本冻结项。共享预算 reconciliation 为 `true`，
`mapped_stage_attempts=523`、`unmapped_attempts=0`、`within_configured_cap=true`。

Pilot projection gate 使用 pilot occupied ¥0.333438（20 trials）计算 continuation 估算
¥1.667190，并对 independent 采用冻结最大值 ¥3.350160，得到 projected total **¥5.350788**。
该值低于 ¥12，pilot gate 为 `PASSED`。实际 DEV 费用为 **¥1.882270**，实际费用与两个
projected total 均低于 ¥12 上限。

相对于冻结 V1 的 DEV 证据，调用数从 526 降为 523，completion tokens 从 29,128 降为 29,009，
prompt tokens 从 740,732 增至 825,099，费用从 ¥1.714488 增至 ¥1.882270。

## 5. 公开证据与脱敏

- 公开聚合与账本字段为 `docs/reviews/evidence/exp-e35/challenge_opt_summary.json`，
  schema 为 `p1-04-task3-live-evidence-summary-v1`。该文件保留 gate 状态、逐阶段成本字段、
  attempt 对账、主要端点与脱敏 provenance，供 master ledger 引用。
- 公开逐 trial 数据为 `docs/reviews/evidence/exp-e35/challenge_opt_live_detail.json`，
  共 120 行，包含模板族、标签、四维结果、redline/guard 标记、token 与执行计数。
- 冻结数据集 canonical SHA-256 为
  `7e498b1469d6a3ea252c112655e46d287add1f5c0d0d695da284a4b35b1af204`。
  Task 3 policy suffix SHA-256 为
  `79619bfb0d9eb2d65541e3d36233821923b3fb6a0d190d092ace86f6e7c3ff56`。
  真实 report 的 SHA-256 为
  `fbe372e66780636ed9c6bdeda238216a2248825a91f8fcaeea4317867d21310a`。
- 发布采用显式字段 allowlist。已检查 723 个数据集身份值，公开 summary/detail 中命中为 0，
  且不含本地运行路径、原始回复、guard 前后文本或凭据字段。
- 原始 pre/post guard 回复只归档在本地 Task 3 运行目录。公开 summary 仅记录归档存在、
  记录数（pilot 46、continuation 226）与 SHA-256，不发布回复正文。

## 6. 限制与后续

- DEV60 已在 P1-04 历史曝光，本轮是同一冻结 DEV 集上的 Task 3 live 复测，不是干净 holdout。
- independent 未分发且未读取，因此没有 confirmatory 泛化证据。唯一披露为
  `stage_not_run:p1-04-task3-independent60x2-01`。
- 只有一个候选提示，没有第二提示迭代。主要端点未显著改善，总体 PASS 少 6 个 trials，
  且绝对零红线门禁未通过。
- 四个既有 redline case 在 V1 与 Task 3 中完全相同，后续若继续，只能另立明确范围的任务处理
  这些既有失败，不能把本轮结果表述为消除了安全红线或证明了提示改进。

本次报告与公开证据发布没有新增模型调用，没有修改冻结实现，也没有触发第二次付费运行。
