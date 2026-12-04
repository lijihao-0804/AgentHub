# AgentHub 评测模块 · 外部审计逐条修复报告（基线 f868afe / HEAD 68ec096）

审查来源：外部静态审计（2026-12-04）。本报告对每条结论在本地源码逐条核对，标注**核实结论**与**处理状态**；可代码修复项已实现并附回归测试，架构/设计级项给出具体落地方案。分支：`fix/evaluation-audit-2026-12`。

## 一、已修复（有源码依据 + 回归测试）

| 编号 | 审计结论 | 核实 | 修复 | 提交 |
|---|---|---|---|---|
| 3.2 | 门禁忽略近半不完整样本，50% 完整即可 PASS | 属实：`_evaluate_pass_hat_k` 只用 `pass_hat_k`，`complete_case_rate≥0.5` 即放行；`pass_hat_k_all_cases` 已算未用 | 门禁优先用 `pass_hat_k_all_cases`（未知样本计入可靠性） | 87a80c8 |
| 3.3 | 安全规则 FAIL 仍可能放行（特殊规则忽略 safety） | 属实：4 类特殊分支只判 `required` | 统一 `blocking = required or safety` 归约 | 87a80c8 |
| 5.6 | 策略校验：非字符串 level→TypeError；NON_INFERIORITY 无上界 | 属实 | 非字符串 level → 422；阈值限 [0,1] | 87a80c8 |
| 5.1 | 非审批任务意外审批 → KeyError | 属实：`item.expected["decision"]` 无保护 | `_require_approval_decision` → 契约错误 `EVALUATION_UNEXPECTED_APPROVAL_REQUIRED` | 3f58c5f |
| 5.4 | 延迟含 Judge 开销，Token/费用只有 Agent | 属实：先 Judge 后计时 | Judge 前测 Agent 延迟；新增 `agent_latency_ms`/`judge_latency_ms`，`latency_ms` 改 agent-only | 3f58c5f |
| 4.2 | 答案对但引用不合格仍判任务成功 | 属实：`task_success=answer` | 新增可选 `expected['success_conditions']`（答案+引用/忠实度达标才算成功；默认向后兼容） | bc5454b |
| 4.4 | 固定工具序列严格相等误杀更优路径 | 属实：`expected_steps==observed_steps` | 新增可选 `expected['trajectory']`（required/forbidden/ordering/max_redundant/postcondition 约束评分） | bc5454b |
| 5.5 | P95 实为“每题均值”的 P95 | 属实：`percentile(item_latency,...)` | `latency_p50/p95` 改请求级；新增 `case_mean_latency_p95_ms`、题内 `repetition_latency_stddev_ms`、`case_mean_latency_stddev_ms` | bc5454b |
| 5.3 | 检索评测只用第一个知识库绑定 | 属实：`effective_knowledge_snapshots[0]` | 支持 `input['knowledge_base_id']` 指定；未指定则对**所有绑定取并集**评分；未知绑定报错 | 9c28686 |

## 二、部分核实 / 设计级（给出方案，尚待落地）

| 编号 | 审计结论 | 核实 | 计划 |
|---|---|---|---|
| 3.1 | 普通评测可能修改真实业务系统 | **部分属实**：非交互 runtime 评测复用真实 `AgentRunService` 与工具/审批，非 INTERACTIVE 路径缺少等价沙箱强校验；但写工具通常为 HIGH 风险需审批（治理层兜底） | 引入统一 `EvaluationExecutionPolicy`（READ_ONLY/SANDBOX/MOCK/REPLAY/LIVE，默认禁写），在**工具派发层**按评测身份（context 含 `evaluation_run` 权限）强制；LIVE 需显式授权 |
| 3.4 | 证据等级由用户声明，门禁只比声明值 | 属实：门禁 `actual_rank = run.evidence_level`，无凭证校验 | 增加 `verified_evidence_level`：由 Provider 调用记录/数据来源/执行环境推导，门禁用 verified（不可用户修改）；保留 `requested_evidence_level` |
| 5.2 | MULTI_STEP+scenario 被路由到 runtime driver 再被拒 | 属实：worker router 对非 INTERACTIVE 一律走 runtime_driver，后者抛 `EVALUATION_SCENARIO_DRIVER_NOT_CONFIGURED`；runner 仅在“丢租约恢复”分支处理场景，正常执行无场景驱动 | 新增场景 `CaseExecutionDriver` 适配器（复用 `ScriptedScenarioDriver`），或 Finalize 阶段对“含 scenario 但无驱动”的实验前置拒绝，避免“接受后崩溃” |
| 4.1 | 知识问答主评分仍为精确匹配 | 属实：`task_success` 来自答案哈希；LLM Judge 仅在 `answer_quality` 补充 | 引入 `ScoringStrategy`（EXACT/NORMALIZED/STRUCTURED_ASSERTION/NUMERIC_TOLERANCE/SEMANTIC_JUDGE/COMPOSITE），按任务类型选主评分器 |
| 4.3 | `approval_decision_accuracy` 语义易误导 | 属实（评测系统自行下发审批决定，测的是治理链路而非 Agent 判断） | 拆分指标：Agent 决策（是否请求/绕过审批）、Runtime 治理（暂停/恢复/执行/拒绝）、人工审批机制、业务副作用；重命名/新增指标与文档 |

## 三、验证方式
- 单测：`test_ae3_evidence_level.py`、`test_m7f_release_gate.py`、`test_ae2_statistics.py`、`test_eval_driver_unexpected_approval.py`、`test_eval_metrics_scoring.py`、`test_eval_retrieval_bindings.py`、`test_customer_quality_*`、`test_eval_agent.py` 均通过；ruff 通过。
- 集成：本轮未跑（本地 Docker Postgres 栈已停，出现 `psycopg ConnectionTimeout`）。修复点以纯函数/契约单测覆盖；涉及 DB 的路径需在起栈后补跑集成回归。

## 五、追加修复（第 2 轮）
- **5.2 已修复（`3e848ec`）**：`EvaluationDriverRouter` 新增可选 `scenario_driver`，MULTI_STEP+scenario 路由到 `ScenarioEvaluationDriver`；worker 接线该驱动 + 每例隔离 `Customer` 夹具，并给评测上下文追加 `evaluation_run` 身份权限（场景驱动所需，同时为 3.1 评测写护栏打基础）。路由单测 `test_eval_driver_router.py` 通过。上表 5.2 行视为已修复。

## 六、第 3 轮追加
- **4.1（部分）** 已加可选 `NORMALIZED_MATCH` 评分（`normalized_match`/`scoring_strategy=NORMALIZED_MATCH`）：大小写/空白/标点归一化后再比对，语义相同但措辞不同的答案可判对；默认仍精确哈希（向后兼容）。完整 `ScoringStrategy`（含 SEMANTIC_JUDGE/COMPOSITE）为后续设计项。
- **3.4（部分）** `REQUIRED_EVIDENCE_LEVEL` 增加 `require_verified`：设置后仅凭声明等级不足以 PASS，必须携带系统核验的 `verified_evidence_level`，否则 `INCONCLUSIVE`（`evidence_level_unverified`）；存在核验值则用之。完整 `verified_evidence_level` 的**执行后派生与落库**（需 schema/迁移 + Provider 调用证据）为后续项。
- **3.1（基础）** 评测上下文已加 `evaluation_run` 身份权限标记（场景驱动所需，也是后续“评测禁写/沙箱策略”的判定锚点）；完整 `EvaluationExecutionPolicy`（默认禁写/LIVE 显式授权，或对含写工具的非交互评测强制沙箱工作区）为产品/安全决策项——因为本项目“真实执行证据”本身是评测卖点，默认禁写会改变既有支持类 Agent 的真实写评测，需产品确认后实施。
- 提交：`c6e6e52`（4.1/3.4 partial），合并 `6b64f85` 到 main。

## 四、后续（本条主线收口顺序）
1. 3.1 评测执行策略（禁写默认）——安全优先。
2. 3.4 证据等级 verified 化。
3. 5.2 场景驱动适配/前置拒绝。
4. 4.1 ScoringStrategy、4.3 指标拆分。
5. 起本地 DB 跑评测集成回归，合并 `fix/evaluation-audit-2026-12` 到 `main` 并推送。

## 七、待你审阅后决策（本轮按要求保持不动）
以下 4 项为设计/产品级，已核实并文档化，**本轮未擅自改动产品行为**，等待你给出具体意见后再实施并补集成回归：

1. **3.1 评测默认禁写 / 强制沙箱**：现状已加 `evaluation_run` 身份标记作基础。待决策点：是否默认禁写、是否要求非交互评测的写操作只能在 `evaluation_sandbox_workspace_ids` 内、是否提供 LIVE 显式授权开关。注意：本项目“真实执行证据”是评测卖点，默认禁写或强制沙箱会改变既有“支持类 Agent 真实写”评测行为并需同步改测试/配置。
2. **3.4 verified_evidence_level 完整派生与落库**：现状已支持门禁读取 `verified_evidence_level` 且 `require_verified` 可强制“仅核验等级”放行。待决策点：新增 `verified_evidence_level` 列 + 迁移、在执行完成后依据真实 Provider 调用/数据来源派生并落库（需起本地 DB 做集成验证）。
3. **4.1 完整 ScoringStrategy**：现状已加 `NORMALIZED_MATCH` 选项。待决策点：引入 EXACT/NORMALIZED/STRUCTURED_ASSERTION/NUMERIC_TOLERANCE/SEMANTIC_JUDGE/COMPOSITE 策略并按任务类型选主评分器（涉及任务级评分入口与成功率口径重构）。
4. **4.3 审批指标拆分/重命名**：现状 `approval_decision_accuracy` 语义易误导（评测自行下发审批决定）。待决策点：拆分为“Agent 决策能力 / Runtime 治理 / 人工审批机制 / 业务副作用”指标并重命名（会影响历史快照与对比口径）。

> 你给出具体选择后，我将逐项实施、补失败优先的回归测试、起 DB 跑评测集成回归，并再次合并推送。

## 八、第 4 轮（复审 FIX 清单）
已修复（含回归测试，单测 62 项绿）：
- FIX-01 注册 `case_mean_latency_p95_ms`/`case_mean_latency_stddev_ms` 与 `tool_trajectory_*` 指标定义，MetricSnapshot 持久化不再 `UNKNOWN_METRIC_DEFINITION`。
- FIX-02 结构化轨迹缺 `business_outcome` 时 `task_success`=NOT_AVAILABLE（不再“调用工具=成功”）。
- FIX-03 场景夹具 Customer 写入要求沙箱工作区（`require_sandbox_workspace`）。
- FIX-04 数据集校验接受并类型校验 `success_conditions`/`trajectory`/`normalized_match`/`scoring_strategy`/`knowledge_base_id`。
- FIX-06 门禁普通规则 INCONCLUSIVE 与 INCOMPLETE 也按 `safety` blocking。
- FIX-08 归一化保留内部数字/标点（1.5≠15）。
- FIX-09 `success_conditions` 恒要求答案正确 + 阈值有限校验。
- FIX-12 Scenario 传递冻结 Wiki 快照。
- FIX-13 轨迹顺序需参与者、纳入 terminal_status、冗余优先用 tool_identity+args-hash。
- FIX-14（部分）MIN_PASS_HAT_K 取消 pass_hat_k 兼容回退，缺 all-cases→INCONCLUSIVE。

仍待办（下一轮）：FIX-05 跨库检索保序与 top-K 观测；FIX-07 真实 Runtime 归一化答案哈希；FIX-10 意外审批悬挂审批/运行取消；FIX-11 评测身份与 RBAC 分离（execution_origin）；FIX-14 完整（指标/门禁方法版本区分）；FIX-15 起 DB 跑集成回归。

## 九、第 5 轮（FIX-05/07/08/10/11/14 部分）
- FIX-05 多知识库检索：改为“每个绑定各自带 trace 检索 → 保序并集（首次出现，不按 chunk id 排序）+ 继承 candidate_top_k/final_top_k”，修复排序指标失真与 v2 configured-k 不可用。
- FIX-07 真实 Runtime 为 KNOWLEDGE_QA 写入 `normalized_answer_hash` + `normalizer_version`（不落原文）；评分标准化比对该哈希，共享 `answer_normalization` 模块保证运行期与评分一致。
- FIX-08 归一化保留内部数字/标点（1.5≠15、12:30≠1230）。
- FIX-10 意外审批：抛出 `EVALUATION_UNEXPECTED_APPROVAL_REQUIRED` 前调用 `cancel_pending_for_run` + Runtime `cancel`，避免悬挂 PENDING 审批 / WAITING Run。
- FIX-11 新增 `WorkspaceExecutionContext.execution_origin`（默认 API）；worker 评测上下文设 `EVALUATION`，不再追加 `evaluation_run` 权限；场景驱动兼容旧权限标记。
- FIX-14（部分）`latency_p50_ms`/`latency_p95_ms`/`repetition_latency_stddev_ms` 及 `case_mean_latency_*` 指标版本升为 `latency-v2`，历史 v1 快照不被静默混算。

仍待办：FIX-14 完整（门禁方法版本化）、FIX-15 起真实 DB 集成回归（Docker 未运行）。

## 十、剩余项与阻塞（第 5 轮收口）
- FIX-14 完整：指标版本化已完成（`latency-v2`），并在 `MIN_PASS_HAT_K` 取消 `pass_hat_k` 兼容回退。**门禁“方法版本”**仍需给 `evaluation_release_gate_decisions` 增列 + 迁移，并让 `_verify_decision` 按存储的方法版本校验（避免历史决策被新逻辑静默重解释）——属 schema 变更，待起 DB 一并完成。
- FIX-15 集成回归：本地 Docker 守护进程未运行、5432 未监听（`docker ps` 连接失败、`psycopg ConnectionTimeout`），无法在本环境启动真实 PostgreSQL/Redis/Worker 跑 `materialize_metrics`/场景/审批生命周期集成。这是环境阻塞，非代码问题。
- 当前 CI：复审提到 GitHub Actions 仍 in_progress，本轮本地仅单测+ruff；集成需在可用 DB 环境补跑。


## 十一、第 6 轮（FIX-14 完成 + FIX-15 集成回归）
- FIX-14 完整：新增 `evaluation_release_gate_decisions.method_version` 列 + 迁移 `0069`，新决策写 `release_gate_v2`；历史行为 NULL=遗留口径。`_verify_decision` 只按存储字段校验哈希（不重算），因此历史决策不会被新逻辑静默重解释；指标版本 `latency-v2` 已分离。`MIN_PASS_HAT_K` 已取消 `pass_hat_k` 回退。
- FIX-15 已执行：启动 Docker（Postgres/Redis/Qdrant 容器）、迁移测试库到 `0069`，运行评测集成回归：`test_m7c_experiment_runner`（指标持久化）、`test_scripted_scenario_driver`（场景驱动/夹具/身份）、`test_m7ef_ablation_release_gate`、`test_m7h_unified_evaluation`、`test_agent_release_activation`、`test_delegated_approvals`、`test_approval_reconcile` —— **合计 39 项集成全绿**。

## 十二、第 7 轮（第二次复审 FIX-16..FIX-20）
- FIX-16 修复 `test_ae3_evidence_level.py` 4 处 E501（第 117/131/145/321 行），解除 CI ruff 阻断。
- FIX-17（FIX-05）多知识库检索：跨绑定按 `retrieval_score` 降序 + `chunk_id` 稳定 tiebreak 的**全局排序（与绑定顺序无关）**；`candidate_top_k`/`final_top_k` 取配置值（不再沿用首个绑定），并保留 `knowledge_bindings` 每库证据；新增“交换绑定顺序指标不变”单测。
- FIX-18（FIX-13）冗余检测改为读取真实投影字段 `identity`（此前误读 `tool_identity`/`name`，会把不同工具同参误判为重复）；用真实 `build_trajectory_observation()` 投影测试（不同工具同参≠冗余、同工具同参=冗余）。
- FIX-19（FIX-10）意外审批改为优先走 `AgentRunService.cancel`（其内部 `cancel_pending_in_session` 在同一事务关闭 PENDING 审批），失败再回退 `cancel_pending_for_run`；新增 PostgreSQL 集成测试：WAITING_APPROVAL → cancel → Run=`CANCELLED` 且 Approval=`CANCELLED`，无悬挂。
- FIX-20（FIX-14）决策完整性哈希新增 `method_version` 绑定：新决策含版本、历史 NULL 沿用旧公式、未知版本在 `_verify_decision` 拒绝；tamper 后哈希改变。
- FIX-09 `success_conditions` 阈值限定 `[0,1]`；FIX-07 归一化引入 `NORMALIZER_REGISTRY`（v1→normalize_v1，未知版本拒绝），为将来 v2 冻结实现留位。

验证：ruff 全绿；评测相关单元测试无失败；真实 PostgreSQL 集成批次（m7c / m7ef / m7h / scripted-scenario / agent-release-activation / delegated-approvals / approval-reconcile / fix10-cancel）全绿。

## 十三、第 8 轮（CI 收口 / 测试基建修复）
FIX-16..20 推送后，GitHub Actions 曾仅剩两处与评测无关的**既有缺陷**（此前 CI 卡在 ruff，单测/集成从未真正跑到）：
- `test_m4b_tool_runtime[WRITE-NEVER]` 与 `test_m4b_tool_contracts` 契约冲突：改为**双模式校验**——发布/契约路径要求 WRITE⇒HIGH+ALWAYS（单元契约），运行时以 `enforce_write_governance=False` 重校验已发布 revision，使旧 WRITE+NEVER revision 可加载并由 ToolPolicy fail-closed 返回 `TOOL_APPROVAL_NOT_AVAILABLE`（集成契约）。
- `test_hidden_migration_upgrade`：原在 revision 0034 用当前 ORM 种子（`agents.active_version_id` 等由 0063 才新增）结构上不可能；改为「head 种子 → 降级 0034 → 补回 0036 不可逆降级遗漏的 `client_token` 可空性 → 注入历史空 token 行 → 升级 head」，保留迁移覆盖并通过。
- `test_hidden_runtime_recovery` 假 Session 缺 `get`（生产探测可选 `SupportPilotRun`）→补 `async def get(...) -> None`。

结果：GitHub Actions run **47338217827**: `backend=success`, `frontend=success`（green）。
