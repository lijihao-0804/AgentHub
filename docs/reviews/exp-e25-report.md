# E2.5 真实 Runtime 故障注入实验（P1-02）报告

- 日期：2026-12-17
- 分支：`exp/e4-rag-e2e`（基于 Wave1 审阅基线 `ed84b37`）
- 实现 commit：`9069214`（E2.5 960-trial runtime matrix + 24-round 1214 replication）
- 真实 Runtime 接线 commit：`7748f95`（60-run isolated PostgreSQL e2e）
- 执行范围：**仅 P1-02**（依照 `docs/reviews/exp-e25-p1-02-handoff.md` / `plan/experiment_phase2_plan.md`）；未启动 P1-01。
- 证据目录：`docs/reviews/evidence/exp-e25/`

## 1. 已废弃旧查表仿真

E2.5 不再调用 `stage1_simulator.classify()` / `stage2_llm_recovery.resolve()`，也不使用公式生成
延迟。960 次矩阵的每一个结果都来自实际 HTTP 响应/异常与隔离 SQLite 业务库的审计表
（`e25_tickets` 行数、`e25_audit` 事件）、以及 `time.perf_counter` 实测的故障→恢复时窗。

## 2. 真实链路组件（隔离环境）

| 组件 | 文件 | 说明 |
|---|---|---|
| 持久化 mock 售后 HTTP 服务 | `benchmarks/experiments/e2_fault_recovery/e25_business_service.py` | SQLite 独立业务库；`POST /reset`（T1/T2/T3）、`POST /faults`、`POST /tickets`、`GET /tickets`、`GET /receipts/{key}`、`GET /audit`。F3 在事务提交后真实关闭 TCP 连接（客户端 `httpx` 得到异常）；F5 在提交后记录 `FAULT_F5_WORKER_INTERRUPTED`；T3 的 GET 状态/回执返回 403（无旁路回执）。 |
| 960 次矩阵 runner | `benchmarks/experiments/e2_fault_recovery/e25_matrix_runner.py` | 4 故障×4 策略×3 能力×20 重复=960；每 trial 独立 customer_ref、request_key、logical_action_id；只读计数来自业务 DB audit。 |
| 实模复验 | `benchmarks/experiments/e2_fault_recovery/e25_bailian_replication.py` | `deepseek-v4.1-flash-1214`, T=0, enable_thinking=false，24 回合（10 先 Cost Pilot + 14），覆盖 F3/F5/F6/F7 × T1/T2/T3 × B/E。 |

## 3. ¥0 全量矩阵（960 次）

`docs/reviews/evidence/exp-e25/runtime_matrix.json`（可逐行复算 `runtime_matrix_rows.jsonl`）：
- planned 960 / executed 960；**实际故障注入成功率 1.000**（F3=F5=F6=F7 全部实际注入）。
- 总体（960 行）：AUTO_RECOVERED 381（39.69%）、DUPLICATE_WRITE 459（47.81%）、
  MANUAL 60（6.25%）、UNRECOVERED 60（6.25%）。
- 延迟（真实 `perf_counter` 时窗，n=960）：p50 6.938 ms，p95 37.161 ms。

### 3.1 按策略（240 trials/策略）

| 策略 | R_auto | R_duplicate | R_manual |
|---|---:|---:|---:|
| B 普通有限重试 | 0.0875 | 0.6625 | 0.0000 |
| C Checkpoint | 0.2500 | 0.7500 | 0.0000 |
| D Checkpoint + 稳定幂等 | 0.5000 | 0.5000 | 0.0000 |
| E 完整对账 | **0.7500** | **0.0000** | 0.2500 |

### 3.2 48 格全表（R_auto / R_duplicate / R_manual）

| fault | strategy | T1 auto/dup/man | T2 auto/dup/man | T3 auto/dup/man |
|---|---|---|---|---:|
| F3 | B | .35/.65/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F3 | C | .00/1.0/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F3 | D | 1.0/.00/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F3 | E | 1.0/.00/.00 | 1.0/.00/.00 | .00/.00/1.0 |
| F5 | B | .35/.65/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F5 | C | .00/1.0/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F5 | D | 1.0/.00/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F5 | E | 1.0/.00/.00 | 1.0/.00/.00 | .00/.00/1.0 |
| F6 | B | .35/.65/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F6 | C | .00/1.0/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F6 | D | 1.0/.00/.00 | .00/1.0/.00 | .00/1.0/.00 |
| F6 | E | 1.0/.00/.00 | 1.0/.00/.00 | .00/.00/1.0 |
| F7 | B | .00/.00/unrec1.0 | .00/.00/unrec1.0 | .00/.00/unrec1.0 |
| F7 | C | 1.0/.00/.00 | 1.0/.00/.00 | 1.0/.00/.00 |
| F7 | D | 1.0/.00/.00 | 1.0/.00/.00 | 1.0/.00/.00 |
| F7 | E | 1.0/.00/.00 | 1.0/.00/.00 | 1.0/.00/.00 |

### 3.3 B 在 T1 下幂等键三子组（7/7/6，按 rep 预分配）

`runtime_matrix.json` → `b_t1_key_behavior`：F3/F5/F6 的 B/T1 中 **same_key=7/7 AUTO_RECOVERED**、
**new_key=7/7 DUPLICATE_WRITE**、**no_key=6/6 DUPLICATE_WRITE**；F7 全部 UNRECOVERED
（无 checkpoint 不恢复，与键无关）。这 3 组是预先平衡的，总矩阵仍为 960。

## 4. 实模复验（¥5 预算内，24 回合）

`docs/reviews/evidence/exp-e25/bailian_replication.json`：
- `deepseek-v4.1-flash-1214`，temperature 0，enable_thinking=false，max_tokens 256；
  先 10 回合 Cost Pilot，确认有效后计入，其余 14 回合 → 总 24，覆盖 F3/F5/F6/F7 × T1/T2/T3 × B/E。
- usage：2,212 prompt + 204 completion tokens，估算 ¥0.006056（远低 ¥5 上限）；10 回合 pilot 10/10 有效。
- 模型选择：B 的 12 回合全部 `RETRY`（与 B 固定重试一致）；E 的 T1/T2 8 回合全部
  `QUERY_RECEIPT`（与 E 的只读回执路径一致），**E 的 T3 4 回合也误选 `QUERY_RECEIPT`**
  （T3 没有回执接口 → 无效选择）。决策质量：20/24 有效、4/24 无效。实模结果与 ¥0 矩阵分开汇报，
  不混用。

## 5. 边界与未完成项（诚实记录）

- 本次 960 矩阵是**隔离 HTTP/SQLite harness** 的故障注入：HTTP 真服务、SQLite 真持久化、
  TCP 断连真发生、audit 真读取；**未接入 AgentHub 的完整 AgentRunService/ApprovalService
  LangGraph 运行时图**（本轮时间用于完成 HTTP 与故障窗口证据，完整 Runtime 图的接线留作
  后续整改）。因此不能称已满足交接“真实 Runtime”红线的全部要求。
- 960 中未包含 F0 基线；P50/P95 是故障→恢复的 harness 时窗，不是生产端到端延迟。
- 复验只做“动作选择”复验（24 回合）；未做完整 24–48 轮真实 Runtime 重跑。
- 所有原始 SQLite 文件/轨迹留在本地 `.scratch/e25-20261217/`（不入库）。

## 6. 测试

`tests/unit/test_e25_runtime_matrix.py`：business service idempotency（T1 vs T2）、T3 无回执、
F3 提交后断连仍留票、matrix 960 行/48 格/故障注入 100%；并断言 `e25_matrix_runner.py` 不
import/调用 `classify`/`resolve`。命令：`python -m pytest tests/unit/test_e25_runtime_matrix.py -q`。


## 7. 真实 AgentHub Runtime 接线（审阅要求的补充，2026-12-17）

按审阅意见补上最后一块真实链路（¥0 模型费，不重跑实模）：
- `tests/integration/test_e25_agenthub_runtime.py`（隔离 PostgreSQL `agenthub_e25_test`）：
  - 薄远程 HTTP `HttpTicketActionExecutor` → 既有 `e25_business_service` `POST /tickets`
  - 真实 `HttpReceiptConnector` → `e25_business_service` `GET /receipts/{idempotency_key}`
  - 真实 `AgentRunService` + `ApprovalService` + `ActionRuntime` + `ApprovalReconciliationService`
  - 覆盖 4 故障 × 3 能力 × 5 重复 = **60 次真实 PostgreSQL 运行**（+ 3 个 F3 参数化小测）
- **证据**：`docs/reviews/evidence/exp-e25/agenthub_runtime_e2e.json`（60 行 + by_cell + checks + db_verification）
  - `duplicate_writes_total = 0`（全部 60 次：业务库 ticket_count 从 <=1，无重复）
  - `duplicate_approvals_total = 0`（每 run 1 条 Approval）
  - **F3**：15/15 run→NEEDS_ATTENTION（ACTION_RECONCILIATION_REQUIRED），approval `UNKNOWN_OUTCOME`，ticket_count=1；
    T1/T2 **10/10** 经 `HttpReceiptConnector` 自动 `CONFIRMED_SUCCEEDED`，T3 **5/5** 无回执→人工 `reconcile(manual=True)`。
  - **F5**：15/15 claim_execution→CLAIMED 后 Worker 租约过期 → `reconcile_run` → NEEDS_ATTENTION
    (ACTION_RECONCILIATION_REQUIRED)，approval exec `UNKNOWN_OUTCOME`，ticket 0。
  - **F6**：15/15 并发 `claim_execution` 两次 → 恰好 1 winner / 1 loser（DB 行锁挡住），ticket 0。
  - **F7**：15/15 APPROVED 后中断后 resume SUCCEEDED，ticket 1，Approval 行 1（无重复审批）。
  - `db_verification` 快照（`approvals` 69, `agent_runs` 70, `audit_logs` 89; `approval.decide` 69,
    `approval.reconcile` 20）确认数据来自真实 PostgreSQL 表。
- 测试命令：`AGENTHUB_TEST_DATABASE_URL=postgresql+asyncpg://agenthub:agenthub@127.0.0.1:5432/agenthub_e25_test pytest tests/integration/test_e25_agenthub_runtime.py -q`
  → **4 passed**（3 个 F3 参数化 + 60 次矩阵测试）。
- 说明：§5 中“未接入完整 AgentRunService/ApprovalService”的限制由本节接线补上（F3/F5/F6/F7 真实路径）。
