# 客服 Agent 门禁零费用验收

2026 年 12 月 2 日。源基线 `47056564768512bcc409606def92a6f84cacdd59`，产品代码 `71bc1e3`，数据库迁移 `0063_agent_release_gate`。验证在原仓库进行，使用独立 PostgreSQL 16 数据库 `agenthub_gate_pilot_test`、Redis 7 和 Qdrant 1.13.6。测试进程使用确定性模型和合成客服数据。

## 已验证的行为

- 使用真实发布 API 发布 v2 后，门禁 Agent 的同步会话和 SSE 仍选 v1，显式版本入口可运行 v2。未启用门禁的 Agent 继续使用最新发布版本。
- 同一 Workspace 内选定策略的 HOLDOUT 通过时，授权人可切换到 v2。错误策略即使通过也无法用来切换。跨 Workspace、普通成员、候选版本不符、快照不匹配、旧基线、FAIL 和 INCONCLUSIVE 均拒绝。
- 两个并发切换中只有一个成功。重放同一操作只保留一条审计。注入提交失败后，生效版本和切换记录均未改变。审计记录关联门禁决定和操作者。
- 回切后新回合用 v1，历史 Run 和相同 client token 的重试继续使用原版本。Turn 已写入、Run 尚未创建的恢复窗口也保留原版本。
- 反馈经过审阅后导入 DEV，数据集条目保留 feedback ID 和原 Run ID。实际 Worker 测试覆盖了独立审批、工单与隔离夹具清理。审批和 checkpoint 回归验证了拒绝、故障恢复及避免重复写入。

## 验证记录

| 检查 | 结果 |
| --- | --- |
| `alembic upgrade head`、显式 checkpoint 初始化、`alembic check` | 退出码 0 |
| 定向 pytest，含真实 PostgreSQL、确定性 Celery Worker、预算账本和 API | 111 项通过，退出码 0 |
| 改动 Python 文件 Ruff、`git diff --check` | 退出码 0 |
| Web TypeScript、`scripts/test_web_regressions.cjs` | 退出码 0 |
| DEV 和 HOLDOUT 源校验，含模拟器实例化和策略输入检查 | 8 / 24 条，HOLDOUT 每组 6 条，退出码 0 |

完整 pytest 参数保存在 `.scratch/gate-pilot-complete-job-spec-20261202.json`。退出状态、stdout 和 stderr 保存在 `.scratch/gate-pilot-complete-validation-20261202/`。第一次组合测试因数据库名未带显式隔离标记，预算测试拒绝启用夹具。换到明确独立的测试库后通过。定向门禁测试也发现现有 `MIN_VALUE` / `MAX_VALUE` 规则校验对不可变集合调用 `add`，已修复并通过重跑。

## 正式评测止点

合成用例和判定协议已完成[本地预登记](../../benchmarks/evaluation/experiments/support_release_pilot_20261202/README.md)。零费用测试中的 HOLDOUT 使用独立确定性夹具。预登记的正式 HOLDOUT 尚未发布为数据集版本或创建评测 Run，因而没有正式 gate 决议或试点生效切换。

正式 Worker 目前只对带 `max_cost_cny` 的交互评测条目做费用准入，且该路径拒绝带审批脚本的条目。普通客服入口和正式 Worker 尚未共同受一个持久化的总额与阶段派发闸门控制。现有账本的单用例并发、超额拒绝及未知费用保留测试已通过。百炼 API 调用数为 **0**，已花费 **¥0.00**，剩余额度 **¥30.00**，其中预检与 DEV ¥6、HOLDOUT ¥18、预留 ¥6。
