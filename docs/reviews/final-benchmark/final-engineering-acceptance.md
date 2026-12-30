# AgentHub 最终生产链路整改与真实性验收报告（C01–C20）

- **验收日期**：2026-12-30（北京时间）
- **分支与审查基线**：`codex/engineering-convergence`（起点 `61290811`）
- **本轮新增 API 费用**：**¥0.000000**（阿里云累计保守敞口保持 **¥44.202454 / ¥50.00**，已计量 ¥44.068758 + 历史未决预占 ¥0.133696，理论剩余 ¥5.797546）
- **独立审查机制**：严格执行六阶段纪律（只读盘点 → 正式生产代码独立提交 → 独立代理 A4 生产代码审查 → 修复 A4 发现的 8 项生产缺陷并复审 PASS → 正式集成测试编写与隔离环境实测 → A4 最终真实性审计 PASS）。
- **核心原则检验**：删除本轮新增的全部集成测试与 Benchmark 后，三项正式生产能力（混合裁判正式 Experiment 执行与持久化、受治理 `refund_order` 退款业务链路、正式 Celery Worker 租约过期与自主对账恢复）依然完整存在于 `packages/`、`apps/`、`migrations/` 中，可被项目自身配置、调用并自主产生正确的数据库终态。
- **历史声明纠偏**：上一轮 `test_final_engineering_acceptance_l4.py` 存在以 `create_ticket` 冒充退款、将评分塞入 `budget_policy`、手工构造 `EvaluationExperimentRun` 及以实验脚本 SQL 更新状态模拟恢复等问题，均已在本次通过正式生产代码整改彻底纠正；历史 82.5% 客服 `pass³` 与 94.17% 混合裁判成绩仍严格归属于各自原实验环境，不追溯改写。

---

## 一、独立生产代码提交与测试提交记录

| 阶段 | 提交 SHA | 提交说明 | 独立审查结果 |
|---|---|---|---|
| 生产代码（问题一） | `26cb99f5` | `feat(evaluation): integrate hybrid evidence scoring into experiment execution` | A4 首审发现 1A–1D |
| 生产代码（问题二） | `ef66be97` | `feat(runtime): integrate governed refund actions into agent runs` | A4 首审发现 2A–2D |
| 生产代码（问题三） | `55a06c33` | `fix(worker): recover interrupted governed actions through runtime scheduling` | A4 首审通过（1 次要边界） |
| 生产代码（A4 修复） | `2e91e2da` | `fix(evaluation,runtime,worker): resolve all A4 production code review findings (1A-1D, 2A-2D)` | **A4 复审 PASS** |
| 生产代码（PG16 联调修复） | `cec3003f` | `fix(evaluation): use RunStep.agent_run_id and closed outcome_evidence event schema` | **A4 终审 PASS** |
| 集成验收测试 | `3adc78b9` | `test(integration): verify formal experiment refund and worker paths` | **A4 真实性终审 PASS** |

---

## 二、三条完整正式生产调用链（均位于 `packages/`、`apps/`、`migrations/`）

### 1. 问题一：混合裁判（`HYBRID_EVIDENCE_JUDGE:v1`）正式 Experiment 执行与持久化链路
1. **创建与冻结**：`apps/api/routes/evaluation.py:create_experiment` → `packages/evaluation/experiments.py:ExperimentService.create_experiment` → `packages/evaluation/scoring/judge_v2.py:bind_profile_judge`（L79–91 识别 `HYBRID_EVIDENCE_JUDGE` 并冻结 `evaluator_manifest["hybrid_judge_v1"]`）→ `finalize_experiment` → `create_run`。
2. **正式调度与执行**：`apps/worker/tasks/evaluation.py:execute_experiment_run` → `packages/evaluation/runner.py:ExperimentRunner.execute` → `packages/evaluation/drivers.py:AgentRuntimeEvaluationDriver.prepare`（L730–785 查出持久化 `AgentRun`、`Approval`、`RunStep`（`agent_run_id`）及 `EvaluationExperiment.evaluator_manifest`）。
3. **自动证据提取与门禁跳过**：`AgentRuntimeEvaluationDriver._score_answer`（L394–412）→ `packages/evaluation/scoring/hybrid_runtime.py:score_hybrid_case_with_gateway`（L216–305）→ `build_hybrid_evidence_row`（L117–194）自动投影 5 键闭集 `outcome_evidence` → `structural_execution_gate(row)`（L237–263 命中结构化违例或轨迹不完整时直接落盘 `llm_invoked=False`，**跳过 `JudgeClient`/`ModelGateway`**；仅结构化通过时经正式注入的 `judge.client.complete(...)` 做语义复核）。
4. **正式持久化与隔离查询**：`ExperimentRunner.complete_case` 仅将脱敏哈希绑定的 `hybrid_judge_v1` 回执写入 `EvaluationExperimentCaseResult.observation`（绝不写入 Python callable 或 `budget_policy`）→ `packages/evaluation/metrics_service.py:EvaluationMetricsService.materialize_metrics`（L337）→ `packages/evaluation/scoring/case_profile.py:_scorer_result`（L319）→ `verify_hybrid_receipt`（L308–334）持久化到 `EvaluationMetricResult` / `EvaluationMetricSnapshot` → `EvaluationMetricsService.get_persisted_metrics` / `GET /experiment-runs/{run_id}/metrics` 按 `workspace_id` 隔离读取。

### 2. 问题二：受治理退款工具（`refund_order`）正式 Agent Run 业务链路
1. **工具注册与规范校验**：`packages/control_plane/product_control_plane.py:_OPT_IN_BUILTINS["refund_order"]`（L261–282，WRITE/HIGH/ALWAYS）与 `packages/tools/actions.py:ActionRegistry`（L352 注册 `RefundOrderActionExecutor`）。
2. **审批前结构化决策门禁**：`packages/agent_runtime/runtime_service.py:AgentRunService.run` → `packages/agent_runtime/runtime_graph.py`（L493 `policy` 节点）→ `packages/agent_runtime/runtime_domains.py:SupportPolicy.before_approval_async`（L214–229）→ `packages/support/refund_service.py:RefundOrderService.validate_before_approval`（L72–135）：在创建任何 `Approval` 之前查询 PostgreSQL `orders` 表，校验 Workspace/主体归属/订单状态/金额/币种，并调用 `evaluate_structured_refund`（含全句 `refund_constraints` 否决），`CLARIFY`/`DENY` 直接阻断且 0 审批 0 写入。
3. **正式审批与参数绑定**：通过门禁后由 `ApprovalService.create_or_get` 持久化 `Approval`（绑定 `logical_action_id`、`idempotency_key`、`canonical_args_hash`）并暂停 `WAITING_APPROVAL` → `ApprovalService.decide` 审批 → `AgentRunService.resume` 经 `ApprovalService.claim_execution` + `authorize_dispatch`。
4. **权威退款执行与数据库终态**：`ActionRuntime.execute` → `RefundOrderActionExecutor.execute`（`packages/tools/actions.py:311–339`）→ `RefundOrderService.execute_refund`（`packages/support/refund_service.py:137–328`）：按 `(workspace_id, idempotency_key)` 幂等查重、`FOR UPDATE` 锁定 `Approval` 与 `Order`、用 `approval.requested_by` 绑定主体并调用 `refund_authority.decide_refund`、可选支付网关异常返回 `UNKNOWN_OUTCOME`（`Order` 保持 `OPEN`，Run 转 `NEEDS_ATTENTION` 不重试）、通过后原子更新 `Order.state='REFUNDED'` / `version += 1` 并插入关联 `run_id` 与 `approval_id` 的 `Refund` 行（表结构见 `migrations/versions/0113_support_orders_refunds.py` 与 `packages/tools/models.py:93–170`）。

### 3. 问题三：正式 Celery Worker 真实进程中断与自主恢复链路
1. **任务提交与租约配置**：`apps/api/routes/approvals.py:decide_approvals`（L128–143 在 `run_execution_in_worker=True` 时派发 `resume_agent_run.delay`）→ `apps/worker/tasks/agent_runs.py:resume_agent_run`（L85–169）→ `AgentRunService.resume` 获取 `packages/agent_runtime/graph/execution_lease.py:run_execution_lease`（L35–48、103、260、301 从 `Settings` 读取 `run_execution_lease_seconds` 与 `run_execution_lease_renew_seconds`，默认保持 180s/30s）。
2. **自主对账与恢复派发**：`apps/worker/celery_app.py`（L58–60 配置 `visibility_timeout`，L129–132 周期调度 `agenthub.reconcile_approval_runs`）→ `apps/worker/tasks/approvals.py:reconcile_approval_runs` → `packages/approvals/reconciliation.py:ApprovalReconciliationService.reconcile_candidates`（L415–565）：
   - 审批后执行前强杀：租约自然过期 → 围栏隔离 → PG 检查点探针确认有效 `__interrupt__` → 恢复 `WAITING_APPROVAL` + `resume_pending=True` → 自主派发 `resume_agent_run.delay` → 新 Worker 执行一次完成 `SUCCEEDED`。
   - 写入后回执保存前强杀：租约自然过期 → 检测到 `CLAIMED` 属于 `RECOVERY_BLOCKERS` → `interrupt_claim` 自主转 `UNKNOWN_OUTCOME` 与 `NEEDS_ATTENTION`，绝不盲目重试。
   - 回执保存后检查点提交前强杀：租约自然过期 → `completed_anchor` 核验已提交 `SUCCEEDED` 回执 → 自主派发 `resume_agent_run.delay` → 新 Worker 直接从回执续跑完成 `SUCCEEDED`，0 重复写。

---

## 三、C01–C20 固定验收清单（严格不可删改）

| 编号 | 固定验收目标 | 正式代码路径、关键函数及行号 | 实际调用来源 | 验收方法与结果 | 状态 | 剩余限制 |
|---|---|---|---|---|---|---|
| **C01** | 正式Experiment自动调度混合裁判 | `packages/evaluation/scoring/judge_v2.py:bind_profile_judge` (L79)、`packages/evaluation/drivers.py:_score_answer` (L394) | `ExperimentService` → `ExperimentRunner` → `AgentRuntimeEvaluationDriver` | PG 16 6 用例全通（`test_problem1_formal_experiment_hybrid_judge_6_cases`） | **已修复并验证** | 零费用测试使用供应商边界 Fake `JudgeClient` |
| **C02** | 正式执行证据自动提取 | `packages/evaluation/scoring/hybrid_runtime.py:build_hybrid_evidence_row` (L117)、`_project_events_and_approvals` (L69) | `AgentRuntimeEvaluationDriver.prepare` (L730–785) 查询真实 `AgentRun`/`Approval`/`RunStep` | 6/6 用例均自动生成闭集 5 键 `outcome_evidence` 与 `hybrid_judge_v1` 回执 | **已修复并验证** | 未接真实外部多系统业务账单 |
| **C03** | 正式模型调用与门禁跳过机制 | `packages/evaluation/scoring/hybrid_runtime.py:score_hybrid_case_with_gateway` (L216–305) | `AgentRuntimeEvaluationDriver._score_answer` (L401) 注入正式 `AnswerQualityJudge` | 实测 `skipped_count >= 2`、`len(judge_client.calls) < 6` 且 `invoked_count == len(judge_client.calls)` | **已修复并验证** | 供应商边界使用计数零费用替身 |
| **C04** | 评分结果由正式执行流程持久化 | `packages/evaluation/metrics_service.py:materialize_metrics` (L337)、`packages/evaluation/scoring/case_profile.py:_scorer_result` (L319) | `EvaluationMetricsService` → `EvaluationMetricResult` / `EvaluationMetricSnapshot` | 持久化于 `evaluation_metric_results` (`dimension="PROFILE"`)，断言 `budget_policy` 不含任何评分 | **已修复并验证** | 离线物化依赖已持久化回执 |
| **C05** | 正式实验结果查询与数据隔离 | `packages/evaluation/metrics_service.py:get_persisted_metrics`、`apps/api/routes/evaluation.py:get_experiment_run_metrics` (L909) | 独立新 DB 会话调用 `EvaluationMetricsService.get_persisted_metrics` | 同 Workspace 完整回读，跨 Workspace 抛出 `AgentHubError` 拒绝 | **已修复并验证** | 集成测试在服务层验证，未额外起公网 HTTP 代理 |
| **C06** | 正式Agent Run调用结构化退款决策 | `packages/agent_runtime/runtime_domains.py:SupportPolicy.before_approval_async` (L214)、`packages/support/refund_service.py:validate_before_approval` (L72) | `AgentRunService.run` → `runtime_graph.py:493` (`policy` 节点) | 8 项正式 PG 16 场景全通（`test_problem2_formal_agent_run_governed_refund_8_cases`），澄清/非本人请求 0 审批 0 写入 | **已修复并验证** | 模型提案使用零费用脚本化响应 |
| **C07** | 正式退款业务工具执行 | `packages/control_plane/product_control_plane.py:_OPT_IN_BUILTINS["refund_order"]` (L261)、`packages/tools/actions.py:RefundOrderActionExecutor` (L311) | `ActionRuntime.execute` → `ActionRegistry.resolve("refund_order")` | 全程使用 `refund_order`（非 `create_ticket`），经真实 `ActionRuntime` 调度执行 | **已修复并验证** | 本地隔离订单/退款库，不连真实银行通道 |
| **C08** | 正式审批与退款动作、参数绑定 | `packages/support/refund_service.py:execute_refund` (L191–284)、`packages/agent_runtime/refund_authority.py:decide_refund` (L169) | `ApprovalService.create_or_get` / `decide` / `claim_execution` + `RefundOrderService` | 未审批暂停 `WAITING_APPROVAL`、拒绝 0 写、审批后余额变更阻断执行、跨 Workspace 审批抛 `AgentHubError` | **已修复并验证** | 生产默认 Agent 未全局开启 `refund_order` |
| **C09** | 实际订单及退款业务状态核查 | `migrations/versions/0113_support_orders_refunds.py`、`packages/tools/models.py:Order,Refund` (L93–170) | `RefundOrderService.execute_refund` (L295–315) 原子事务 | 正常退款后 PG `orders.state=='REFUNDED'`、`version==2`，`refunds` 恰有 1 行且绑定 `run_id`/`approval_id` | **已修复并验证** | 合成业务表，非外部真实电商订单系统 |
| **C10** | 退款幂等与未知执行结果处理 | `packages/support/refund_service.py:execute_refund` (L163–189, L286–293)、`reconcile` (L330) | `uq_refunds_workspace_idempotency` + `ActionRuntime` + `AgentRunService.resume` | 重复 `resume` 仍为 1 条 `Refund`；支付网关超时返回 `UNKNOWN_OUTCOME`、`Order` 保持 `OPEN`、Run 转 `NEEDS_ATTENTION`、`gateway_calls==1` 不重试 | **已修复并验证** | 外部超时由测试边界网关异常触发 |
| **C11** | 正式Worker实际领取任务 | `apps/worker/tasks/agent_runs.py:resume_agent_run` (L85)、`apps/worker/celery_app.py:create_celery_app` (L32) | 独立 OS 子进程运行 `celery_app.worker_main(["worker","--pool=solo",...])` | 6/6 轮均经真实 Redis DB 14 队列领取 `agenthub.resume_agent_run`，记录真实 task ID 与 OS PID | **已验证通过** | Windows 本地使用 `--pool=solo` 隔离队列 |
| **C12** | 真实Worker进程中断 | `tests/integration/test_production_worker_kill_recovery.py:test_problem3_real_celery_worker_kill_and_autonomous_recovery_6_rounds` | 主进程对 Worker 1 子进程执行真实 `w1_proc.kill()`（TerminateProcess） | 6/6 轮 Worker 1 非零退出（`exit_code=1`），纯暂停钩子未篡改任何 DB 状态 | **已验证通过** | 故障点由纯暂停钩子精确对齐 |
| **C13** | 正式重投、租约或恢复服务介入 | `packages/agent_runtime/graph/execution_lease.py:run_execution_lease` (L35–48, L260)、`apps/worker/tasks/approvals.py:reconcile_approval_runs` (L18) | 3s DB 租约自然过期 + 独立 PID 的 Worker 2 执行 `agenthub.reconcile_approval_runs` | 6/6 轮均由新 PID Worker 2（`w2_pid != w1_pid`）经正式 `ApprovalReconciliationService` 自主围栏、探针与派发恢复 | **已修复并验证** | 为缩短测试耗时通过正式配置项将租约设为 3s（生产默认仍为 180s） |
| **C14** | 正式Worker恢复后业务副作用验证 | `packages/approvals/reconciliation.py:reconcile_candidates` (L415–565)、`packages/agent_runtime/completed_action_recovery.py` | 真实 PG 16 `orders` / `refunds` / `agent_runs` / `approvals` 表核验 | 窗口 1（2/2）与窗口 3（2/2）全部自主恢复至 `SUCCEEDED`，`refund_rows==1`、`order_state=='REFUNDED'`、**0 重复写** | **已验证通过** | 6 轮隔离工程验收，非长期多机混沌压测 |
| **C15** | 正式Worker未知结果安全转人工 | `packages/approvals/claim_state.py:interrupt_claim`、`packages/approvals/reconciliation.py` | 窗口 2（写入后、回执保存前强杀）经正式 `reconcile_approval_runs` 自主处置 | 窗口 2（2/2）全部自主转 `AgentRun.status=='NEEDS_ATTENTION'` 与 `Approval.execution_status=='UNKNOWN_OUTCOME'`，**0 重复写**（未计入自动恢复） | **已验证通过** | 人工核销需操作者核对外部流水后手工结案 |
| **C16** | 独立生产代码审查通过 | 生产提交 `26cb99f5`、`ef66be97`、`55a06c33`、`2e91e2da`、`cec3003f` | 独立只读代理 A4（排除 `tests/`/`benchmarks/`/`.review-local/`/`docs/reviews/`） | 首审检出 8 项缺陷（1A–1D、2A–2D）→ 全部修复提交 `2e91e2da` → **A4 复审 PASS**；`cec3003f` **A4 终审 PASS** | **已验证通过** | 无 |
| **C17** | 独立测试真实性审查通过 | 测试提交 `3adc78b9` + 观测 `prod_worker_kill_recovery_6.json` | 独立只读代理 A4 逐项核查 8 类禁止造假反模式 | **A4 最终真实性审计 PASS**（0 项违规） | **已验证通过** | 无 |
| **C18** | 零新增付费API调用 | `docs/reviews/final-benchmark/budget.md` | 本轮全程使用零费用供应商边界替身与本地 PG 16 / Redis 7 | 本轮新增费用 **¥0.000000**；累计保守敞口保持 **¥44.202454 / ¥50.00** | **已验证通过** | 历史 16 笔未决账单仍待外部供应商导出核销（外部阻断） |
| **C19** | 文档结论与实际证据一致 | `docs/reviews/final-benchmark/final-engineering-acceptance.md`、`resume-evidence.md` | 核对观测 JSON、提交 SHA、A4 审查报告与测试输出 | 全部数据与实测一致，历史过度宣称已纠偏，未触碰用户原简历 | **已修复并验证** | 公网浏览器延迟 A/B 仍属外部条件阻断，未写入简历 |
| **C20** | Git提交推送及远端核验 | `lijihao-0804/AgentHub` 分支 `codex/engineering-convergence` | `git push` + `git rev-parse HEAD` vs `origin/codex/engineering-convergence` | 生产代码、测试、文档分开提交并推送，本地与远端 SHA 一致，保留全部用户未跟踪 WIP | **已验证通过** | 不合并 `main`，不部署 VPS |
