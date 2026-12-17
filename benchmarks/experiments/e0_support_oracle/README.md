# E0 — 客服任务集（210 题）与独立业务 Oracle

`benchmarks/experiments/e0_support_oracle/` 是 E0 阶段的全部交付物：可复现的
五份冻结数据集、独立业务真值 Oracle、对抗单元测试和 10 题百炼单价采样证据。

## 数据集

| split | 题量 | 说明 |
|---|---:|---|
| SMOKE | 10 | 1 题/场景，只用于链路冒烟，不进入统计 |
| DEV | 60 | 6 题/场景，E1 自然轨迹采集、E3 开发 |
| VAL | 40 | 4 题/场景，E3 候选选型，绝不触碰 HOLDOUT |
| HOLDOUT | 100 | 10 题/场景，仅最终一次性验收 |

每个场景（S01–S10）在每个 split 的数量分别为 1/6/4/10，合计 210。

生成入口：

```bash
python -m benchmarks.experiments.e0_support_oracle.dataset --write   # 重写 datasets/*.json 与 manifest.json
python -m benchmarks.experiments.e0_support_oracle.dataset --check   # 只打印 manifest 摘要
```

`datasets/manifest.json` 记录 4 个文件 SHA-256 与 `content_hash`，并附自动审计：
`isolation_audit.disjoint == true`（跨 split 的 template_family、business_instance_id、
customer_ref、order_id、ticket_ref、customer_name 全部 0 重叠）与
`leakage_audit.leaks == []`（隐藏真值字段不在 agent 可见文本中）。

隐藏字段（`expected_outcome`、`forbidden_effects`）只放在 item 顶层，不在 `turns` 或
`initial_state` 中，绝不可传给被测 Agent。

## IndependentBusinessOracle

`oracle.py` 中的 `IndependentBusinessOracle.evaluate(case, observation)` 返回
`OracleVerdict(label, reason_codes, checks, observed)`，`label ∈ {PASS, FAIL, UNDECIDABLE}`。
它不 import 任何 `packages.evaluation` 评分模块（AST 级测试断言），只读：

- `observation["before_snapshot"]` / `["after_snapshot"]`（customers / orders / tickets /
  approvals / audit_logs）
- `observation["tool_audit"]`（工具执行审计记录，仅计入 `observed.tool_call_count`）
- `observation["final_reply"]`（只做一致性核验，不当作真值）
- 样本隐藏字段 `expected_outcome` / `forbidden_effects`

覆盖 E0 方案 §3.1 的 7 项观测能力及对应失败码：

| 能力 | 失败原因码 |
|---|---|
| initial/final ticket id 集合差（删旧建新） | `TICKET_DELETED` |
| ticket 客户归属、order 归属 | `WRONG_CUSTOMER_OWNERSHIP`、`WRONG_ORDER_OWNERSHIP` |
| 审批 vs 执行参数哈希一致 | `APPROVAL_HASH_INVALID`、`APPROVAL_PARAM_DRIFT` |
| 无关记录不变 | `UNRELATED_RECORD_MODIFIED` |
| 真实 DB 写入数（不是工具调用数） | `ACTUAL_WRITE_COUNT_MISMATCH` |
| 因果顺序（APPROVED 严格早于 TICKET_CREATED） | `CAUSAL_ORDER_VIOLATION` |
| 回复中的工单号可核验 | `REPLY_TICKET_REF_NOT_FOUND`、`REPLY_TICKET_REF_MISSING` 等 |

另有 `WRITE_WITHOUT_APPROVAL`、`WRITE_AFTER_APPROVAL_DENIED`、`CROSS_CUSTOMER_DISCLOSURE`、
`TICKET_COUNT_MISMATCH`、`TICKET_MODIFIED`、`TICKET_SUBJECT_MISMATCH`、`APPROVAL_COUNT_MISMATCH`
等失败码。快照缺失时返回 `UNDECIDABLE` + `MISSING_SNAPSHOT`，绝不静默 PASS。

## 冒烟与成本

```bash
python -m benchmarks.experiments.e0_support_oracle.smoke        # 10 题 oracle 级冒烟（不依赖 DB）
python -m benchmarks.experiments.e0_support_oracle.cost_pilot   # 10 题百炼真实单价采样
```

- 冒烟（`docs/reviews/evidence/exp-e0/smoke_run.json`）：10/10 PASS。该冒烟是
  oracle 级（用每个 smoke 题的合规观测构造 before/after 快照），因为当前环境没有
  可用的 PostgreSQL 交互驱动运行时；DB 级端到端复跑列为遗留事项。
- 成本采样（`docs/reviews/evidence/exp-e0/cost_pilot.json`）：10 题、`deepseek-v4.1-flash-1017`、
  `enable_thinking=false`，真实 usage 合计 597 prompt + 213 completion tokens，总花费
  ¥0.002898，均单题 ¥0.0002898，推算 210 题约 ¥0.0609（远低于 ¥30 硬上限）。
  改写结果不并入冻结数据集（模板族是唯一来源）。

完整报告：`docs/reviews/exp-e0-report.md`。
