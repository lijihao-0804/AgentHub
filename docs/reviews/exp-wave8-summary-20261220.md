# Wave 8 总结：阶段 A 生产合入 + 跨数据集（2WikiMultiHopQA）成本感知三级自适应路由（2026-12-20）

## 阶段 A：`main` 生产合入（¥0）

- 已将 Saga V4.2 零研究依赖的通用 opt-in 生产切片干净合入 `main`：
  - `packages/support/structured_state.py`
  - `packages/support/reply_truthfulness_guard.py`
  - 新增纯生产单测 `tests/unit/test_support_reply_truthfulness_guard.py`（5/5 PASS，零 `benchmarks/` 导入）
  - 更新 `README.md` 补充 Wave 7.8 Saga V4.2 独立 60×2 盲测（66.7% → 91.7%，+25.0pp，p=0.00005，安全红线 4→0，Guard 误拦 9→0）与 Wave 7.7 2/3-hop 均衡 120 题阶梯实证（R1 38.5% → R3 49.1% → R6b 52.4%，+13.98pp）。
- `main` 全量验证通过：全量 `tests/unit` 全绿（4,360 passed, 3 skipped）、PG 集成测试 8/8 PASS（LangGraph 1/1、Ticket Cancellation 3/3、E2.5 4/4）、Ruff 全绿。
- 已推送 `origin/main`，远端 commit SHA：**`cab4c11de89e1426b770a9a417018f68d5acc1b7`**。

---

## 阶段 B（Wave 8）：`2WikiMultiHopQA` 成本感知三级自适应路由

- **分支**：`exp/e4-rag-e2e`（基线 `2985148`，未再改动 `main`）。
- **数据集与隔离**：公开 `Framolfese/2WikiMultihopQA` validation parquet（SHA-256 `408e2dbb28edc6c8b9ca3ba0c94d4fc7bf17ffb923766593a3a7f546ab4cba59`），构建严格零重叠 DEV 120（60 道 2-hop + 60 道 4-hop `bridge_comparison`）与独立确认集 120（60 道 2-hop + 60 道 4-hop），ID / 规范化问句 / 支持段落连通组 / 支持段落标题重叠均为 **0**（[`2wiki_scope_audit.json`](evidence/exp-e50/2wiki_scope_audit.json)）。
- **费用**：Wave 8 总计 1,680 次物理调用，已结算总费用 **¥4.157016**（硬上限 ¥15.00，剩余 ¥10.842984，0 未结算）。

### DEV 120 5 折交叉验证与路由冻结（严格无泄露）

- **Router A（¥0 轻量 12 维检索+问句结构特征 + 成本感知效用拟合）**：DEV 5 折 CV F1 **0.5161**，E2E 成本 **¥0.718258**（R1 20 / R3 24 / R6b 76），在 DEV CV 上严格 Pareto 最优（F1 高于 R6b 0.5084 且便宜 9.5%，不被 R3 0.4764 支配）。
- **Router B（16-token Flash 语义复杂度路由，完整计入路由调用费用）**：DEV 上 Direct 映射（R1 48 / R3 71 / R6b 1）F1 **0.4948**、E2E 成本 **¥0.711216**，优于 Fusion 变体（CV F1 0.4863、成本 ¥0.789426）。
- 两套路由器在 DEV 冻结（SHA-256 `ba8ad0b9ad8411d1153247346e1a32ced71944a9e7d0887f632098d49acfd803`）后一次性盲测锁定独立 120 题，未改阈值。

### 独立 120 题盲测结果与 Pareto 前沿

| Arm | EM | F1 | 2-hop F1 | 4-hop F1 | Supp. Recall | Full Cov | Total E2E ¥ | E2E P95 (ms) | Pareto 最优 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `R1` | 37.50% | 0.4984 | 0.4223 | 0.5746 | 85.83% | 55.00% | ¥0.533868 | 1405.3 | **YES** |
| `R3` | 33.33% | 0.5213 | 0.4327 | 0.6098 | 98.75% | 96.67% | ¥0.650222 | 2247.8 | **YES** |
| `R_tier3_v2_A` | 33.33% | 0.5212 | **0.4466** | 0.5957 | 97.50% | 90.83% | ¥0.734918 | 3667.5 | NO（被 R3 支配） |
| **`R_tier3_v2_B`** | **34.17%** | **0.5248** | 0.4293 | **0.6202** | 98.33% | 95.00% | **¥0.740210** | **2857.0** | **YES（最高 F1）** |
| `R6b` | 32.50% | 0.5208 | 0.4362 | 0.6054 | 97.50% | 92.50% | ¥0.816472 | 3835.0 | NO（被 R3/A/B 支配） |

### 诚实结论与局限

- **`R_tier3_v2_B`（16-token Flash 语义路由）**在完全无跳数标签泄露前提下，自动将 56.67% 的 2-hop 题路由至 `R1`、76.67% 的 4-hop 题路由至 `R3/R6b`（总体 R1 40.00% / R3 55.83% / R6b 4.17%），在计入自身 ¥0.102174 路由费用后仍严格站上 **Pareto 前沿** `{R1, R3, R_tier3_v2_B}`，拿下全场最高总 F1（**0.5248**）与最高 4-hop F1（**0.6202**），比 `R6b` 便宜 9.3%、E2E P95 延迟降低 25.5%。不过其相对 `R3` 的 F1 增量（`+0.0035`，95% CI `[-0.0144, +0.0248]`）较小且跨零。
- **`R_tier3_v2_A`（¥0 轻量特征路由）**在 2-hop 取得最高 F1（0.4466），总体 F1 0.5212 优于且便宜于 `R6b`，但在仅含 10 篇候选段的 `2WikiMultiHopQA` 上（`R3` 召回率已高达 98.75%）总体被 `R3` 轻微支配（-0.0001 F1，+¥0.0847）。

## 交付与证据

- 报告：[`docs/reviews/exp-e50-2wiki-tier3-router-report.md`](exp-e50-2wiki-tier3-router-report.md)
- 隔离审计：[`docs/reviews/evidence/exp-e50/2wiki_scope_audit.json`](evidence/exp-e50/2wiki_scope_audit.json)
- 完整证据：[`docs/reviews/evidence/exp-e50/2wiki_tier3_evidence.json`](evidence/exp-e50/2wiki_tier3_evidence.json)
- 预算账本：[`docs/reviews/evidence/exp-master-budget-ledger.json`](evidence/exp-master-budget-ledger.json)
