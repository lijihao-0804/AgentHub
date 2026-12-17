# E3 实验报告：基于失败归因的客服智能体持续优化（脚手架 / 阻塞）

- 日期：2026-12-17
- 分支：`exp/e3-support-optimization`（基于 `exp/e2-fault-recovery`）
- 实现 commit：`cb2e9ee`（support-optimization scaffold）
- 证据：`docs/reviews/evidence/exp-e3/`（`experiment_manifest.json`、`e3_status.json`）

## 状态

**E3a/E3b 未执行**（`status: not_run`）。E3 的基线 B0 与 B1–B5 单变量迭代需要完整
interactive support agent 运行时 + 真实百炼调用（DEV-60 × 3 = 180 回合），本轮尚未
把 E0/E1/E2 的产物接进 runner；**没有伪造任何数字**。已就绪的脚手架如下。

## 已就绪的脚手架

| 文件 | 内容 |
|---|---|
| `benchmarks/experiments/e3_support_optimization/taxonomy.py` | A01–A12 归因表；A11 环境异常、A12 评测器误判标记为 `STRIPPED_CODES`，`validate_attribution` 禁止其作为主因 |
| `benchmarks/experiments/e3_support_optimization/manifest.py` | 冻结控制变量 manifest：`git_commit`、`dataset_version=e0-support-oracle-v1`、`model=deepseek-v4.1-flash-1017`、`temperature=0`、`prompt_hash`、`tool_schema_hash`、`evaluator_version`、`max_steps=15`、`repetitions=3`、`candidate_registry B0–B5` |
| `benchmarks/experiments/e3_support_optimization/stats.py` | `win_loss_tie`、`paired_bootstrap_ci`（任务配对重采样 2000 次）、`mcnemar_exact`（精确二项）、`pass_hat_k` / `pass_at_k`、`cost_per_success` |
| `benchmarks/experiments/e3_support_optimization/run_status.py` | 写出 evidence manifest + 诚实 status |
| `tests/unit/test_e3_support_optimization.py` | 3 passed |

冻结 manifest 的哈希（来自 `docs/reviews/evidence/exp-e3/experiment_manifest.json`）：
`prompt_hash` 与 `tool_schema_hash` 均为 64 位 SHA-256；`git_commit` 为生成时 HEAD。

## 未执行部分的预定协议（从 E3 plan 冻结）

- **E3a**：DEV 集上 B0 基线（先 10 题 Cost Pilot；若 DEV-60×3 ≤¥10 则全跑 180 回合，
  否则 DEV-30×3）；每条失败按 A01–A12 标 1 主因 + 次因，**A11/A12 剥离**；
  B1 工具描述→B2 结构化任务状态→B3 循环/进展检测→B4 组合→B5 逐项消融（每次只改一个
  变量）；Validation 40 做题候选选型，**绝不触碰 HOLDOUT**。
- **E3b**：HOLDOUT 正式配对验收（B0 vs 最优候选 × 3 重复，50–100 题，总费用 ≤¥28）。
  核心指标：`pass³`（主）、单次成功率、`pass@3`、Tool Selection F1、Argument Accuracy、
  Redundant Call Rate、P95 Latency、Cost per Success、Safety Violations（独立红线=0）。
  统计：配对 Win/Loss/Tie、按独立任务分组 Paired Bootstrap 95% CI、McNemar p-value。
- 预算：E3a ¥30 + E3b ¥30；本轮花费 ¥0。

## 局限与下一步

- 阻塞点：interactive 运行接线未完成（API/worker/ModelGateway 上下文 + 170 题×3
  回合的 runner 调度）。在可用后按上述 protocol 逐步推进，不改 manifest 冻结值。
- 未使用 E1 的 controlled set 代替真实基线（失败归因只来自真实运行，不能用构造样本）。
- 审阅门禁：A11/A12 剥离已实现（单测）；其余门禁待真实运行后才能评价。
