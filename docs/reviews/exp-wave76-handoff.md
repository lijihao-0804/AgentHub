# AgentHub Wave 7.6 交接

## 当前状态

- 仓库：`E:\JAVA\AI+agent\AgentHub`
- 分支：`exp/e4-rag-e2e`
- 最新提交：`15fa65a`
- 远端：`origin/exp/e4-rag-e2e` 已与本地一致
- `main` 未修改
- 模型：`deepseek-v4.1-flash-1214`
- 默认参数：`temperature=0`，`enable_thinking=false`
- Wave 7.6 已停止新增实验调用

## 已完成

### 7A-bis Saga V4.1

- 隔离 PostgreSQL conformance `9/9 PASS`
- provider calls `0`
- T4 补偿撤单后补建审批续接已修复
- T5 取消意图后的审批边界已修复
- 付费 DEV 60×2 与 independent 60×2 未运行，状态为 `NOT_RUN`

### 7B-bis R6b CoT 修复验证

- 52 题 × 3 臂，共 156 条结果
- R6b base F1 `0.5302`
- R6b-cot F1 `0.0192`
- R6b-think F1 `0.3798`
- R6b-cot 结构合规 `4/52`
- 已结算费用 `¥0.765434`

### 7C-bis R_tier3

- 120 题，60 道 2-hop + 60 道 3-hop
- R1 / R3 / R6b / R_tier3 四臂，共 480 条结果
- Overall EM/F1 `34.38% / 0.4744`
- R6b 相对 R1 的 F1 Δ `+0.1398`
- 95% CI `[0.0682, 0.2155]`
- 真实持久化费用 `¥2.814414`
- 上下文捕获费用 `¥0.798904`
- evidence coverage 因缺少 relevance labels 标记为 `UNAVAILABLE`

## 证据与报告

- [Wave 7.6 总结](exp-wave76-summary-20261220.md)
- [Saga V4.1 证据](evidence/exp-e35/saga_v41_evidence.json)
- [7B-bis 证据](evidence/exp-e48/cot_fix_3hop_evidence.json)
- [7C-bis 证据](evidence/exp-e49/tier3_router_23hop_evidence.json)
- [预算账本](evidence/exp-master-budget-ledger.json)
- [7A 报告](exp-e35-saga-v41-report.md)
- [7B 报告](exp-e48-cot-fix-3hop-report.md)
- [7C 报告](exp-e49-tier3-router-23hop-report.md)

## 验证状态

- Wave 7.6 focused tests `9 passed`
- 受影响单测 `51 passed`
- 相关 Ruff 检查通过
- Saga conformance `9/9 PASS`
- PG 集成测试 `5 passed, 1 failed`
- 唯一失败是历史 E2.5 F3 断言，测试期望 `NEEDS_ATTENTION`，实际为 `SUCCEEDED`

## 当前工作区注意事项

以下文件是原有未跟踪 WIP，不能批量加入提交：

- `benchmarks/experiments/e4_rag_e2e/results/`
- `benchmarks/experiments/workspace_e0_holdout_adapter.py`
- `docs/reviews/AGENTHUB_RESUME_INTERVIEW_HANDBOOK_20261219.md`
- `docs/reviews/agenthub-governance-design-review-20261209.md`
- `docs/reviews/evidence/exp-e3-e0-holdout60-adapter.json`

另有未提交的 `benchmarks/experiments/e4_rag_e2e/wave7_scope.py` 修改，先检查其来源和用途，不要自动覆盖。

## 新对话建议第一步

```powershell
cd E:\JAVA\AI+agent\AgentHub
git status --short --branch
git log -3 --oneline
git fetch origin exp/e4-rag-e2e
```

后续先由审阅者决定是否需要修复 E2.5 F3 集成断言或启动新的实验。不要修改 `main`，不要重跑已完成的 E0、E1、E1.6、E2.5、E3、E4、E4.5、E4.8 或 Wave 7.6 实验。
