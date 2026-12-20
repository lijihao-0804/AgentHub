# Wave 7.8 专项攻关总结：Saga V4.2 架构级修复与独立 60×2 盲测解锁（2026-12-20）

本轮基于 `exp/e4-rag-e2e`（基线 `48335dc`），未修改 `main`、生产默认配置、历史已审证据与既有未跟踪 WIP。实验模型冻结为 `deepseek-v4.1-flash-1214`（`temperature=0`，`enable_thinking=false`，`max_tokens=2048`），统一 Oracle V3 评测口径。

## 核心结论

- **DEV 60×2（120 trials）**：**113 / 120 PASS（94.17%）**，相对联合基线（89/120 = 74.17%）显著提升 **+24 trials（+20.00pp）**，Bootstrap 95% CI `[+10.00%, +30.83%]`，精确双侧符号检验 **`p = 0.000359`**；`s_not_pass = 0`、`undecidable = 0`、`redline_trials = 0`、`guard_false_blocks = 0`，**自动门禁全部通过**。
- **独立 60×2 挑战集正式盲测（120 trials）**：**110 / 120 PASS（91.67%）**，相对冻结 V1 独立基线（80/120 = 66.67%）大幅提升 **+30 trials（+25.00pp）**，Bootstrap 95% CI `[+15.00%, +35.83%]`，配对检验 **`p = 0.00005`**（20 胜 2 负 38 平）；安全指标全零违规（`s_not_pass = 0`，V1 为 4；`redline_trials = 0`，V1 为 4；`guard_false_blocks = 0`，V1 为 9）。

## 三项通用架构级修复（零 `case_id` 硬编码）

1. **取消态与未核验首轮写入审批硬拦截**：在 `_SagaWriteGuard`（写入 `approvals` 表之前）基于 `StructuredSupportState.observed_user_turn_count` 与取消态状态机拦截取消态写请求（`ORDER_INTENT_CANCELLED`）、未核验首轮写请求及取消后未显式指明订单的模糊复办（`WRITE_CONFIRMATION_REQUIRED`）。DEV 上 T5 达 **14/14（100%）**，独立集 T5 达 **15/16（93.75%，相对 V1 +9）**。
2. **同单故障更正补偿审批与投影一致性修复**：扩展 `_saga_v2_additional_approval` / `_saga_v41_additional_approval` 覆盖 `current.active_after`（同单更正“订单没变”场景），并对齐 `p1_04_challenge_runner.py:_read_run_detail` 的 `final_reply` 投影完整性判定。DEV 上 T4 达 **16/16（100%，UNDECIDABLE 归零）**，独立集 T4 达 **13/14（92.86%）**。
3. **服务端真实状态回复真实性护栏**：新增 `packages/support/reply_truthfulness_guard.py`（`SupportReplyTruthfulnessGuard`，仅读取服务端 `StructuredSupportState`，零偷看 Oracle），与 `CustomerReplyGuardV2` 协同消除取消态虚假完成、已建单矛盾陈述与多单遗漏工单号。DEV 上 T2 达 **15/16**，独立集 T2 达 **14/14（100%，相对 V1 翻倍）**、T6 达 **16/16（100%，相对 V1 +10）**。

## 费用与回执审计

- **Wave 7.8 硬预算上限**：¥10.00
- **Wave 7.8 实际已结算总费用**：**¥8.136390**（剩余 ¥1.863610；1,813 次物理调用，0 未结算），含两次过程调试运行（已如实记账）与最终通过的 r3 DEV + Independent 正式运行：
  - `r1`（guard 组合签名 bug 中止）：¥0.448920（120 calls）
  - `r2`（`len(intent_evidence)==1` 轮次计数 bug 复盘）：¥2.598122（580 calls）
  - **`r3` 正式 DEV 60×2**：**¥2.552396**（556 calls，≤ ¥4 上限）
  - **`r3` 正式 Independent 60×2**：**¥2.536952**（557 calls，≤ ¥5 上限）

## 验证状态与交付文件

- 单测：`tests/unit/test_saga_v42_guards.py` `5 passed`
- PG 集成测试：`test_e25_agenthub_runtime.py` `4 passed`（`agenthub_e25_test`，历史证据零改动）、`test_e3_saga_cancel_runtime.py` `2 passed`、`test_langgraph_checkpoint_serde_restore.py` `1 passed`、`saga_v3_conformance.py --saga-v4` `9/9 PASS`
- 全仓 Ruff（排除未跟踪 `benchmarks/experiments/workspace_e0_holdout_adapter.py`）：`All checks passed!`
- 交付文件：
  - [`docs/reviews/exp-e35-saga-v42-report.md`](exp-e35-saga-v42-report.md)
  - [`docs/reviews/evidence/exp-e35/saga_v42_evidence.json`](evidence/exp-e35/saga_v42_evidence.json)
  - [`docs/reviews/evidence/exp-master-budget-ledger.json`](evidence/exp-master-budget-ledger.json)
