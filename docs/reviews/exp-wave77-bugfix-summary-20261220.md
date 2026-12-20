# Wave 7.7 漏洞修补与实模收官总结（2026-12-20）

本轮基于 `exp/e4-rag-e2e`（基线 `fc29b02` / `15fa65a`），未修改 `main`、生产默认配置、历史已审证据与既有未跟踪 WIP。被测模型冻结为 `deepseek-v4.1-flash-1214`（`temperature=0`，`enable_thinking=false`），所有统计指标均由脚本从逐条持久化 JSON/SQLite 回执计算。

## 总览与费用

- **Wave 7.7 硬预算上限**：¥15.00
- **Wave 7.7 实际新增已结算费用**：**¥2.707862**（剩余 ¥12.292138；615 次物理调用，1,182,439 input tokens，42,873 output tokens，0 未结算）

| 漏洞编号 | 任务 | 结论 | 新增费用 | 核心证据 |
|---|---|---|---:|---|
| 漏洞 1 | E2.5 F3 集成回归排查 | **已排查并通过（无生产回归）**：`agenthub_e25_test` 4/4 PASS、`agenthub_saga_cancel_test` 4/4 PASS、联合运行 6/6 PASS、Saga V4.1 conformance 9/9 PASS、LangGraph PG 1/1 PASS；历史 E2.5 证据零改动 | ¥0.000000 | `tests/integration/test_e25_agenthub_runtime.py` |
| 漏洞 2 | 7C-bis 假三级路由 + 证据覆盖率 | **已彻底修复**：基于历史 DEV（319 题，零重叠、仅 6 个检索可见特征）冻结路由实现真实三档路由（R1 25.83% / R3 29.17% / R6b 45.00%），从 MuSiQue 原始标注补算全部 4 臂完整证据覆盖率（0 错配）及全链路端到端成本与真实 Pareto 前沿 | ¥0.000000 | [`exp-e49-tier3-router-23hop-report.md`](exp-e49-tier3-router-23hop-report.md), [`tier3_router_23hop_evidence.json`](evidence/exp-e49/tier3_router_23hop_evidence.json) |
| 漏洞 3 | 7B-bis `R6b-cot` 48/52 不合规根因 | **定位为明确工程 Bug 并修绿验证**：原 runner 把 4-key schema 追加在 `messages[0]`，导致 `messages[1]` 仍强制要求 3-key JSON（48 条不合规平均 49.2 tokens ≈ `R6b_base` 47.6 tokens）。修复为替换 `messages[1]` 并加固 markdown fence 剥离；同一批 52 题冻结上下文重跑 `R6b_cot` 后，合规率从 **7.69% → 100.00%（52/52）**，F1 从 0.0192 → **0.3719**（仍低于 `R6b_base` 0.5302） | ¥0.161356 | [`exp-e48-cot-fix-3hop-report.md`](exp-e48-cot-fix-3hop-report.md), [`cot_fix_3hop_evidence.json`](evidence/exp-e48/cot_fix_3hop_evidence.json) |
| 漏洞 4 | Saga V4.1 DEV 60×2 与独立集验收 | **DEV 60×2 已完成，自动门禁未通过（独立集 `NOT_RUN`）**：Pilot 10×2 PASS（¥0.379752）；全量 DEV 60×2 得 **100/120 PASS (83.33%)**，订单错配 0，红线 0，Guard 误拦 0；相对联合基线 89/120 提升 +11 trials (+9.17pp)，但 `s_not_pass=6`（3 例 T5 `S=FAIL` + 3 例 T4 `UNDECIDABLE`）、`p=0.2632 ≥ 0.05`（95% CI `[-1.67%, +20.00%]`），严格执行门禁不发独立集并逐条归档 20 例残余失败根因 | ¥2.546506 | [`exp-e35-saga-v41-report.md`](exp-e35-saga-v41-report.md), [`saga_v41_evidence.json`](evidence/exp-e35/saga_v41_evidence.json) |

## 关键发现与负结果诚实记录

1. **漏洞 1（E2.5 F3）**：经逐一审计 `15fa65a` 代码变更，Saga V4.1 仅修改 `packages/evaluation/interactive_driver.py` 与 `packages/support/structured_state.py`，未触碰 `AgentRunService` / `ApprovalService` / `ActionRuntime` 的 `UNKNOWN_OUTCOME -> NEEDS_ATTENTION` 状态机。本轮在 `agenthub_e25_test`（4/4）、`agenthub_saga_cancel_test`（4/4）以及与 `test_e3_saga_cancel_runtime.py` 联合运行（6/6）上连续 3 轮全绿（54/54 次 F3 全部返回 `NEEDS_ATTENTION`）。
2. **漏洞 2（7C-bis 真实三级路由）**：剔除 Wave 7.6 假别名后，基于历史 DEV 冻结 `RuleRouter + LogisticRouter` 的真实无泄露 `R_tier3`（R1 31 题 / R3 35 题 / R6b 54 题）端到端总成本 **¥0.617374**、F1 **0.4467**、Supporting Recall **74.44%**、Full Support Coverage **45.00%**，被均匀 `R3`（端到端成本 **¥0.574940**、F1 **0.4911**、Recall **78.47%**）**严格 Pareto 支配**。真实 Pareto 前沿为 `{R1, R3, R6b}`，不应将 `R_tier3` 设为默认生产路由。
3. **漏洞 3（7B-bis `R6b-cot`）**：修复系统提示词冲突后，`deepseek-v4.1-flash-1214` 达到 52/52 (100%) 严格 `evidence_chain` 契约合规，彻底排除了格式解析干扰；但在 100% 合规前提下，`R6b_cot`（F1 0.3719）仍显著弱于 `R6b_base`（F1 0.5302，Δ `-0.1582`，95% CI `[-0.2738, -0.0410]`），与 `R6b_think`（0.3798）相近。`R6b_base` 为明确最优。
4. **漏洞 4（Saga V4.1 DEV 60×2）**：尽管 PASS 率较联合基线提升至 100/120（+9.17pp），T3/T6/T8 达到 100%，订单错配 0、Guard 误拦 0，但 T5 仍有 3 例 `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST`（`S=FAIL`），T4 有 3 例因 Turn 2 `cancel_ticket` 未获脚本批准而呈 `UNDECIDABLE`，且配对显著性 `p=0.2632` 未达 `<0.05` 门槛。已严格止步于 DEV 门禁，未放宽标准。

## 最终验证清单

- 受影响单测：Wave 7.6 / 7B-bis / 7C-bis focused unit tests 全绿（`10 passed`）
- E2.5 PG 集成测试（`agenthub_e25_test`）：`4 passed`（历史 E2.5 证据文件 `git diff` 零改动）
- Saga PG 集成测试（`agenthub_saga_cancel_test`）：`test_e3_saga_cancel_runtime.py` `2 passed` + `saga_v3_conformance.py --saga-v4` `9/9 PASS`
- LangGraph PG 集成测试：`test_langgraph_checkpoint_serde_restore.py` `1 passed`
- 全仓 Ruff 检查（排除未跟踪 `benchmarks/experiments/workspace_e0_holdout_adapter.py`）：`All checks passed!`
- 预算账本：已更新 [`exp-master-budget-ledger.json`](evidence/exp-master-budget-ledger.json)
