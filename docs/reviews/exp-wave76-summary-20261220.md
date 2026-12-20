# Wave 7.6 冲刺总结

本轮基于研究分支 `ff950ff`，没有修改 `main`。外部模型统一使用 `deepseek-v4.1-flash-1214`，温度为 0。所有费用和指标由逐条持久化回执聚合。

## 结果总览

| 阶段 | 状态 | 样本 | 关键结果 | 费用 |
|---|---|---:|---|---:|
| 7A-bis Saga V4.1 | DETERMINISTIC_CONFORMANCE_ONLY_PAID_NOT_RUN | 9 个确定性 PG 用例 | Oracle V3 9/9 PASS，provider calls=0，付费 DEV/independent 为 NOT_RUN | ¥0 |
| 7B-bis CoT 修复 | SUCCEEDED | 52 题 × 3 臂 | R6b base F1 0.5302，R6b-cot F1 0.0192，evidence_chain 合规 0.0769 | ¥0.765434 |
| 7C-bis R_tier3 | SUCCEEDED | 120 题 × 4 臂 | Overall EM/F1 34.38%/0.4744，2-hop F1 0.5613，3-hop F1 0.3876 | ¥2.814414 |

## 7A-bis

确定性隔离 PostgreSQL conformance 覆盖 T2、T4 补偿撤单与补建、T5 取消意图边界和 T8 恢复，共 9 个用例，全部通过。T4 通过持久化 intent/order 状态续接审批，T5 取消只清理当前 action，后续回合不会为已撤回意图重新发起审批。Wave 7.6 没有为 Saga 发起新的付费验证，因此 DEV 60×2 和 independent 60×2 均为 `NOT_RUN`。

## 7B-bis

Pilot 为 10 题，费用 ¥0.148422，门禁 PASS。三臂共 156 条逐题结果。R6b-cot 仅 0.0769 的输出满足严格结构化契约，低分结果被保留，没有用解析放水。

## 7C-bis

Pilot 为 10 题，费用 ¥0.322326，门禁 PASS。正式集为 60 道 2-hop 与 60 道 3-hop，四臂各 120 条。R6b 相对 R1 的 F1 Δ 为 0.1398，95% CI 为 [0.06822644902188407, 0.2154608201722478]。R_tier3 使用 R3 冻结上下文作为路由后的执行路径，未伪造额外上下文。历史 R4.1 仅作独立 100 题的非配对参照。

## 费用与回执

本轮总物理调用 1725 次，prompt tokens 1898424，completion tokens 72738，已结算 ¥4.378752，低于 ¥20 硬上限。7C 的 context capture 与 answer generation 分开计账，避免把检索阶段费用遗漏或重复计算。

## 验证与限制

- 受影响单测 51 passed，新增 Wave 7.6 focused tests 9 passed。
- Saga V4.1 conformance 9/9 PASS，provider calls=0。
- E2.5 与 Saga 集成测试在设置 `AGENTHUB_TEST_DATABASE_URL=postgresql+asyncpg://agenthub:agenthub@127.0.0.1:5432/agenthub_saga_cancel_test` 后，Saga 2 个测试通过，E2.5 矩阵有 1 个 F3 断言失败，原因是该测试期望 `NEEDS_ATTENTION` 而实际为 `SUCCEEDED`。该失败没有被掩盖，也没有修改历史 E2.5 证据。
- Evidence coverage 在 7C 中标记为 UNAVAILABLE，因为冻结上下文没有可用于逐题判定的 relevance labels。7C 结果不宣称 evidence recall。
- Wave 7D 未启动，Wave 7.6 没有合并到 `main`。

## 证据

- [`saga_v41_evidence.json`](evidence/exp-e35/saga_v41_evidence.json)
- [`cot_fix_3hop_evidence.json`](evidence/exp-e48/cot_fix_3hop_evidence.json)
- [`tier3_router_23hop_evidence.json`](evidence/exp-e49/tier3_router_23hop_evidence.json)
- [`exp-master-budget-ledger.json`](evidence/exp-master-budget-ledger.json)
