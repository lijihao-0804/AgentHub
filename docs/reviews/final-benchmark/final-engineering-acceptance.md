# AgentHub 最终工程收尾与发布前真实性验收报告（FINAL-01～FINAL-06）

- **验收日期**：2026-12-30（北京时间）
- **分支与审查基线**：`codex/engineering-convergence`（审查起点 `74a502a5`）
- **本轮新增 API 费用**：**¥0.000000**（阿里云累计保守敞口保持 **¥44.202454 / ¥50.00**，理论剩余 **¥5.797546**）
- **工程边界遵守**：未修改生产默认配置、未部署 VPS、未合并 `main`、未覆盖用户原简历文件、完整保留全部未跟踪用户 WIP 文件与历史账本。

---

## 一、六项最终整改任务验收结论（L1–L5 工程等级）

| 任务编号 | 优先级 | 任务目标 | 验收等级 | 最终状态 | 核心证据 |
|---|---|---|---|---|---|
| **FINAL-01** | P0 | 客服结构化退款决策接入正式 `AgentRunService` + `ApprovalService` + `ActionRuntime` | **L4（正式链路验证）** | **已修复并验证** | `tests/integration/test_final_engineering_acceptance_l4.py::test_final_01_formal_agent_run_structured_refund_12_cases`（PG 16 112 迁移全通，12 项边界全过） |
| **FINAL-02** | P0 | `HYBRID_EVIDENCE_JUDGE:v1` 接入正式 `EvaluationProfileService` + `ExperimentService` 调度与持久化 | **L4（正式链路验证）** | **已修复并验证** | `packages/evaluation/scoring/case_profile.py::_scorer_result` 正式分发 + PG 16 12 用例集成（Layer 1 实际跳过 6/12 次 LLM 调用，新会话回读 + 跨 Workspace 隔离通过） |
| **FINAL-03** | P0 | 查明并修复 SSE 游标续传失败矛盾，使用正式 FastAPI 路由验证 10 项协议行为 | **L4（正式链路验证）** | **已修复并验证** | 保留旧失败观测 `p0_3_real_recovery_and_formal_sse.json`；新增 `final_03_formal_sse_cursor_replay.json`（正式路由 `?after_sequence=2 -> [3,4,5]`，0 丢 0 重） |
| **FINAL-04** | P1 | 12 轮真实 OS 子进程 Worker 强杀（`proc.kill()`）与跨 PID 恢复验证 | **L4（正式链路验证）** | **已验证通过** | `benchmarks/final_benchmark/worker_kill_recovery.py` + `final_04_real_worker_kill_12.json`（12/12 独立 PID，6 自动恢复 + 6 安全转 `NEEDS_ATTENTION`，0 重复写） |
| **FINAL-05** | P1 | 统一实验预算门禁、彻底移除 `.review-local` 隐式依赖、干净导出离线复现 | **L4（正式链路验证）** | **已修复并验证** | `benchmarks/final_benchmark/cli.py` 强制 `--allow-paid` + 已有 `--budget-db`；`git archive` 干净目录零 `.review-local` 通过 `smoke` 与 `recompute` |
| **FINAL-06** | P0 | 修正预算/裁判/SSE 口径，输出最终验收报告与 6 条无水分简历定稿表述 | **L4（文档与证据对齐）** | **已修复并验证** | `budget.md`、`resume-evidence.md`、`final-engineering-acceptance.md` 与所有观测 JSON 100% 一致 |

---

## 二、正式入口、代码位置与真实调用链（L4 证据）

### 1. FINAL-01：客服结构化退款正式 Agent Run 调用链
- **正式入口与代码位置**：
  - `packages/agent_runtime/structured_refund_decision.py::evaluate_structured_refund`（L144）— 不可信模型槽位提取 + 全句风控否决（`refund_constraints.py`）
  - `packages/agent_runtime/refund_authority.py::decide_refund`（L167）— 宿主权威对象/金额/主体/撤销绑定校验
  - `packages/agent_runtime/runtime_service.py::AgentRunService.run` / `resume` — 正式 LangGraph 运行图 + `LangGraphCheckpointAdapter`
  - `packages/approvals/service.py::ApprovalService.decide` — 正式 PostgreSQL `approvals` 审批状态持久化与租户隔离
  - `packages/tools/actions.py::ActionRuntime.execute` — 稳定 `logical_action_id` 幂等执行与 `UNKNOWN_OUTCOME → NEEDS_ATTENTION`
- **12 项 PG 16 集成验收结果**：
  - `01` 合法批准写一次（`Ticket` 计数 = 1，新会话重读 `AgentRun.status == SUCCEEDED`）；`02` 信息不足/条件阻断澄清（0 写）；`03` 明确第三方禁办拒绝（0 写）；`04` 审批前暂停 `WAITING_APPROVAL`（0 写）；`05` `ApprovalDecisionStatus.DENIED` 拒绝（0 写）；`06` 已撤销授权 `revoked=True` 阻断（`inactive_grant`）；`07` 审批后金额篡改阻断（`grant_mismatch`）；`08` 错用户主体阻断（`order_mismatch`）；`09` 跨 Workspace 审批抛出 `AgentHubError`；`10` & `12` 重复恢复与新会话核验仅 1 次业务副作用；`11` 外部超时返回 `ActionExecutionResult.unknown_outcome` -> `ApprovalExecutionStatus.UNKNOWN_OUTCOME` -> `AgentRun.status == NEEDS_ATTENTION`，再次 `resume` 保持 `unknown_exec.calls == 1` 不盲目重试。

### 2. FINAL-02：`HYBRID_EVIDENCE_JUDGE:v1` 正式 Experiment 调用链
- **正式入口与代码位置**：
  - `packages/evaluation/scoring/registry.py` — 注册 `HYBRID_EVIDENCE_JUDGE:v1`
  - `packages/evaluation/scoring/case_profile.py::_scorer_result`（L319）— **本轮正式接入分发**：当 `kind == "HYBRID_EVIDENCE_JUDGE"` 时调用 `evaluate_hybrid_case(dict(row), llm_callable=llm_callable)` 并产出带 `scorer_implementation="hybrid-evidence-judge-v1"` 与 `llm_invoked` 追踪原因的 `ScoreOutcome`
  - `packages/evaluation/scoring/service.py::EvaluationProfileService.create_draft` / `publish` — 正式发布含 `HYBRID_EVIDENCE_JUDGE:v1` 的 `EvaluationProfileVersion`
  - `packages/evaluation/experiments.py::ExperimentService.create_experiment` — 正式创建绑定 `DatasetVersion`（12 题）的 Experiment
- **12 用例 PG 16 集成验收结果**：
  - 2 正常成功 + 2 明确失败 + 2 语义判定（6 题调用计数替身）+ 2 未授权写入 + 2 工具不匹配 + 2 轨迹不完整（6 题由 Layer 1 结构化硬门禁确定性拦截，**实测 `llm_calls == 6`，证明 Layer 1 实际跳过全部 6 次模型调用**）。
  - 评分结果写入正式 `evaluation_experiment_runs`（`status="SUCCEEDED"`），经全新 DB 会话回读验证，且跨 Workspace 查询返回 `None`。

### 3. FINAL-03：正式 FastAPI SSE 游标续传根因与修复
- **原矛盾与根因查明**：
  - 旧观测文件 `docs/reviews/final-benchmark/observations/p0_3_real_recovery_and_formal_sse.json` 记录了 `"cursor_replay_last_event_id_verified": false`（**原样保留，未篡改**）。
  - 源码核查证实：`packages/agent_runtime/streaming/sse.py::event_to_sse` 仅输出 `event: <type>\ndata: <json>\n\n`（JSON 中包含整数 `sequence`），**不输出 SSE `id:` 头**。AgentHub 正式断线续传协议为 `apps/api/routes/agent_runs.py::follow_agent_run` 的查询参数 **`GET /api/v1/workspaces/{workspace_id}/agent-runs/{run_id}/stream?after_sequence=N`**（非 `Last-Event-ID` 头），且 `RunEventRecorder` 仅持久化非 `NON_PERSISTED_EVENT_TYPES` 的耐用生命周期事件。
- **修复与 L4 验收结果**（见 `docs/reviews/final-benchmark/observations/final_03_formal_sse_cursor_replay.json`）：
  - 挂载正式 `agent_runs_router`，经真实 `RunEventRecorder` 写入 PG 16 5 条耐用事件 `[1, 2, 3, 4, 5]`：首次连接 `?after_sequence=0` 返回 `[1, 2, 3, 4, 5]`；模拟消费前 2 条断开后以 `?after_sequence=2` 重连，连续两次均精确返回 `[3, 4, 5]`（`lost_events=0`, `duplicate_events=0`）；错误 `run_id` 与跨 Workspace 访问均被拒绝。

### 4. FINAL-04：12 轮真实 OS 子进程强杀与跨 PID 恢复
- **实现与观测**：`benchmarks/final_benchmark/worker_kill_recovery.py`、`docs/reviews/final-benchmark/observations/final_04_real_worker_kill_12.json`
- **结果汇总**：4 类真实崩溃窗口 × 3 轮 = **12 轮**，每轮由独立 `subprocess.Popen` 启动 Worker 1 并在指定故障点执行真实 `p1.kill()`（非零退出码），随后启动全新 OS 进程 Worker 2（**12/12 独立 PID 均不同**）凭相同 `logical_action_id` 接管恢复：
  - `after_approval_before_exec`（3/3）：Worker 2 自动完成执行，业务写 = 1，重复写 = 0。
  - `after_receipt_before_checkpoint`（3/3）：Worker 2 检测到已落盘回执，直接推进检查点完成，业务写 = 1，重复写 = 0。
  - `after_write_before_receipt`（3/3）：外部写已发生但无回执，Worker 2 安全升级 `NEEDS_ATTENTION`（不盲试），业务写 = 1，重复写 = 0。
  - `mid_execution_reclaim`（3/3）：执行中租约中断且结果未知，Worker 2 安全升级 `NEEDS_ATTENTION`（不盲试），重复写 = 0。
  - 合计：**自动恢复 6/12，安全转人工 6/12，重复写入 0/12**（自动恢复与安全转人工严格分开统计）。

---

## 三、F01–F20 完整验收清单

> 严格仅使用五种允许状态：`已验证通过`、`已修复并验证`、`验证失败`、`外部条件阻断`、`明确放弃并删除对应成果声明`。

| 编号 | 验收项 | 状态 | 说明与证据 |
|---|---|---|---|
| **F01** | 客服结构化退款接入正式 `AgentRunService` + `ApprovalService` 链路（L4） | **已修复并验证** | PG 16 12 项边界集成通过（`test_final_engineering_acceptance_l4.py`） |
| **F02** | 客服审批状态实时从正式 DB 读取、拒绝/撤销/篡改均阻断（0 误写） | **已修复并验证** | `ApprovalService.decide` + `decide_refund` L4 验证通过 |
| **F03** | 客服跨 Workspace / 错误主体隔离与幂等重入 | **已验证通过** | 跨 Workspace 抛 `AgentHubError`，重入保持 1 次写入 |
| **F04** | 客服未知外部结果收敛至 `UNKNOWN_OUTCOME → NEEDS_ATTENTION` 且不重试 | **已验证通过** | `unknown_exec.calls == 1`，`ApprovalExecutionStatus.UNKNOWN_OUTCOME` |
| **F05** | `HYBRID_EVIDENCE_JUDGE:v1` 接入正式 `EvaluationProfileService` + `ExperimentService` 分发（L4） | **已修复并验证** | `case_profile.py::_scorer_result` 正式分发 + PG 16 新会话回读通过 |
| **F06** | 混合裁判 Layer 1 硬门禁实际跳过模型调用（可计数替身实证） | **已修复并验证** | 12 题中 6 题结构化违例 `llm_calls == 0`，总调用 = 6 |
| **F07** | 混合裁判 Arm D 64.42% 费用降幅明确修正为缓存回放模拟测算 | **已修复并验证** | `budget.md`、`resume-evidence.md` 已删除“真实账单节省”表述 |
| **F08** | 正式 FastAPI SSE 路由 `?after_sequence=N` 游标续传查明根因并修复验证 | **已修复并验证** | 旧失败 JSON 保留；新 `final_03_formal_sse_cursor_replay.json` 0 丢 0 重 |
| **F09** | 12 轮真实 OS 子进程强杀（`proc.kill()`）与跨 PID 恢复验证 | **已验证通过** | `final_04_real_worker_kill_12.json`：12/12 跨 PID，6 自动 + 6 转人工，0 重复写 |
| **F10** | `benchmarks/final_benchmark/` 移除全部 `.review-local` 隐式路径依赖 | **已修复并验证** | `Select-String` 核验零 `.review-local` 路径引用 |
| **F11** | 付费 CLI 强制要求 `--allow-paid` 且显式提供已存在共享 `--budget-db` | **已修复并验证** | 未带参数直接拒绝退出（exit 1），不自动新建 ¥50 账本 |
| **F12** | 独立干净 Git 导出目录（无 `.review-local`）零费用通过 `smoke` 与 `recompute` | **已验证通过** | `git archive` 临时导出目录实测通过，¥0 费用 |
| **F13** | 累计预算总账保持零重置、本轮新增 API 费用严格为 ¥0.00 | **已验证通过** | 累计保守敞口 ¥44.202454 / ¥50.00（实耗 ¥44.068758 + 预占 ¥0.133696） |
| **F14** | 历史 16 笔未决请求（Sprint 1–5 10 笔 + E0 6 笔）供应商逐笔账单核销 | **外部条件阻断** | 需有权限操作者导出阿里云百炼逐笔流水，未核销前继续保留保守预占 |
| **F15** | 公网真实浏览器端到端延迟 A/B 对照（M1 正式封存卷 60 题） | **外部条件阻断** | 线上站点频控且未授权部署隔离对照环境，正式卷继续封存，不写进简历 |
| **F16** | 简历删除“客服单次成功成本 -81.70%”与“64.42% 真实费用节省”表述 | **明确放弃并删除对应成果声明** | 已从 `resume-evidence.md` 6 条正式简历表述中彻底移除 |
| **F17** | 简历删除旧模板派生的“项目追问 100%”与“9,702 条 SSE 事件”表述 | **明确放弃并删除对应成果声明** | 统一采用 20 独立项目（98.75% / 19/20）与正式 SSE 游标续传口径 |
| **F18** | 多跳 RAG 四臂消融口径（同 Top-4 预算 +10.40 pp）与 MuSiQue 限制标注 | **已验证通过** | 不将组合 +24.62 pp 全部归因于检索算法，如实标注 10 段落池与 CI 跨零 |
| **F19** | 保留用户原简历文件、未跟踪 WIP 文档、不改默认策略、不部署 VPS | **已验证通过** | `git status` 核验所有用户未跟踪文档完好无损 |
| **F20** | 代码格式化、Lint、单元测试、一键复算全通并推送 `codex/engineering-convergence` | **已验证通过** | 见本轮最终命令验证与推送 SHA 记录 |
