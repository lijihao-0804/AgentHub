# AgentHub 全栈核心架构加固 TODO 清单（上下文 / 记忆 / 多智能体 / 评测 / Tools-MCP / RAG / Runtime / 平台底座）

> 生成日期：2026-12-21
> 来源：基于 `main`（`00cd0bd`）生产源码的真实代码级审计，聚焦**通用长任务（20–50+ 步、多 MCP 工具、大载荷）、多智能体编排与自动化评测**场景下暴露的真实工程短板，按优先级排列，不做过度设计。

---

## 零、核心分层原则（先定边界，再写代码）

实施以下任何 TODO 前，必须严格区分三种截然不同的记忆/状态层，**严禁混用**：

| 层次 | 生命周期与一致性 | 负责存什么 | 对应载体与预算策略 |
|---|---|---|---|
| **1. 对话记忆（Conversation Memory）** | 单 Thread 多轮会话；同步、按交换组原子一致 | 用户与助手的多轮对话历史、已验证前缀摘要（`VERIFIED_SUMMARY`） | `history_planner.py` + `summary_service.py`（70%/85%→55% 水位线） |
| **2. 长任务工作记忆（Task Working Memory）** | 单次长 Run / 多步任务内；**同步强一致、不可静默丢失** | 当前任务总目标、已完成步骤、中间工具结论、待办约束、产物引用（`artifact_ref`） | LangGraph Checkpoint + 通用 `WorkingState/TodoScratchpad` + `read_artifact` 按片回读 |
| **3. 跨会话长期记忆（Long-Term Memory）** | 跨 Thread / 跨天；允许异步提取、强安全准入、快照可审计 | 用户长期偏好、团队持久规范、稳定业务约束（绝不存单轮临时中间态） | `packages/memory/`（`WorkspaceMemory` + 独立非强制不可信预算池） |

---

## 一、上下文工程加固（Context Engineering）

- [x] **CE-01（P0）：超大工具结果与微压缩存根的通用按片回读闭环**
  - **现状**：`packages/agent_runtime/context_budget.py` 裁剪超大 JSON 后打 `truncated: true`，`packages/agent_runtime/micro_compact.py` 折叠旧工具结果后仅留 160 字预览 + `artifact_ref`，但模型缺乏通用回读工具。
  - **改进**：新增内置只读工具 `read_artifact(artifact_ref, offset, limit, pattern=None)`，支持按行/字节偏移与关键字过滤精准回读被裁剪或折叠的载荷，形成“外置落盘 → 摘要入窗 → 按需回读”闭环。

- [x] **CE-02（P0）：Token 估算对齐 + 400 超窗同步紧急压缩兜底**
  - **现状**：`context_budget.py` 默认使用离线语言感知近似估算，非严格上界；极端代码/符号密度下可能撞上 Provider `context_length_exceeded` 400 直接失败。
  - **改进**：
    1. 接入模型家族精确本地 tokenizer 或 Provider `count_tokens` 校准；
    2. 在 `runtime_graph.py` 捕获明确超窗错误时，触发**同步紧急微压缩 / 摘要折叠**后有限重试（保留幂等与不重复执行写工具不变量）。

- [x] **CE-03（P1）：单次长 Run 内的同步即时 Compaction（补齐异步摘要空窗）**
  - **现状**：`history_planner.py` + `summary_service.py` 依赖后台异步生成 `VERIFIED_SUMMARY`，单次长任务突发撞窗时只能退化为硬淘汰旧交换组。
  - **改进**：支持单次 Run 撞到 85% 硬水位时同步生成结构化工作交接摘要（保留总目标、关键决策、约束、失败教训、下一步），接续执行不失忆。

- [x] **CE-04（P1）：通用化外部工作状态（从客服专用推广到通用长任务）**
  - **现状**：`packages/support/structured_state.py` 仅覆盖客服领域；通用长任务缺少持续刷新到上下文尾部的任务清单/工作笔记。
  - **改进**：提供轻量通用 `WorkingState / TodoScratchpad` 机制，允许长任务 Agent 维护目标、已完成步骤与待办约束，抵抗多轮注意力衰减。

- [x] **CE-05（P2）：大规模 MCP 工具按需加载 + 真实 KV-Cache 命中率观测**
  - **现状**：`AgentVersion` 绑定工具 Schema 每次全量注入；`kv_prefix.py` 与 `micro_compact.py` 尚未有真实多轮 `cached_tokens / prompt_tokens` 端到端实测数据。
  - **改进**：
    1. 工具数超过阈值（如 >20）时启用 Deferred Tool Loading（仅注入高频核心工具 + `search_tools` 元工具）；
    2. 在可观测性指标中补齐多轮 `cached_tokens` 命中率统计与前缀稳定性回归测试。

- [x] **CE-06（P1）：上下文各分池预算的合理配置与按模型窗口动态适配**
  - **现状**：`context_budget.py` 中 `reserved_output_tokens=2000`、`max_retrieval_tokens=5000`、`max_tool_result_tokens=4000` 及 `max_memory_tokens`（默认 `None` 走共享池）偏静态常量；在 32k 与 128k 等不同窗口模型、或不同任务形态（纯对话 vs 重 RAG vs 多步工具调用）下，容易出现“大窗口利用率过低提前截断”或“小窗口各池互相挤压”。
  - **改进**：
    1. 按模型有效输入窗口比例与任务画像建立合理的分池预算基线（明确 `MANDATORY`、对话记忆、长任务工作状态、`RAG_EVIDENCE`、`TOOL_RESULT`、独立 `MEMORY` 池的配比与上下限）；
    2. 强制开启独立 `max_memory_tokens` 上限，彻底避免长期记忆与 RAG 证据互相挤占；
    3. 基于 trace 中的 `window_utilization` 与 `truncated_by_category` 定期校准预算配比，确保截断率与上下文利用率处于合理区间。

---

## 二、长任务记忆机制加固（Long-Task Memory Reliability）

- [x] **MEM-01（P0）：明确分离「长任务工作记忆（Task Scratchpad）」与「跨会话长期记忆（WorkspaceMemory）」**
  - **现状**：`packages/memory/extraction.py` 明确禁止提取单次任务中间结论、工具结果与临时状态，且异步事后执行、允许静默失败（`allowed to fail`），**无法承担长任务步骤间的状态延续**。
  - **改进**：长任务中间结论与阶段性产出走**同步落盘、强一致的 Thread/Run 级 Working Memory（或 Checkpoint State）**，不再误用异步 `WorkspaceMemory`。

- [x] **MEM-02（P0）：扩大提取窗口与冲突检测视野**
  - **现状**：`extraction.py` 中 `MAX_PROMPT_INPUT = 2_000` 会截断长轮次后半段；`MAX_EXISTING_CONTEXT_MEMORIES = 3` 导致模型最多只能看到 3 条旧记忆做 `supersedes_id` 判断，容易产生新旧矛盾记忆同时 `ACTIVE`。
  - **改进**：提升提取输入与冲突候选窗口（按语义相似度先召回 Top-10 相关旧记忆再送入冲突判别），减少隐式矛盾残留。

- [x] **MEM-03（P1）：将 `memory_governance.py` 真正接入主运行时与数据模型**
  - **现状**：`packages/agent_runtime/memory_governance.py` 中的 `ScopedMemoryRecord`、`filter_active_memories`、`format_enhanced_memory_notes` 在 `main` 上全仓 0 处调用，属于孤岛模块；`WorkspaceMemory` 仅有 `expires_at` 过滤，无条件作用域过滤。
  - **改进**：为 `WorkspaceMemory` 补齐可选 `condition / scope_tags` 字段并接入 `store.select()` 与上下文渲染，避免跨场景误注入旧记忆。

- [x] **MEM-04（P1）：记忆检索从“全表词面扫描”升级为“语义 + 词面混合检索”**
  - **现状**：`packages/memory/store.py` 全表扫描 `ACTIVE` 行，默认仅按词面重合排序；`lexical_overlap_v1` 明确会漏掉同义词与跨语言表述。
  - **改进**：当单 Agent 活跃记忆超过阈值或启用语义检索时，默认启用向量/语义打分与词面融合，补齐长记忆库下的召回率评测。

- [x] **MEM-05（P1）：补齐真正的记忆衰减（Decay）与活跃条数治理**
  - **现状**：`store.py:touch()` 虽然维护了 `last_used_at`，但 `store.select()` 排序仍只看 `term/semantic + salience + created_at`，完全未使用 `last_used_at` 做时间衰减；也没有单 Agent 活跃记忆条数上限或长期未用自动归档机制，导致 `ACTIVE` 集只增不减、陈旧高 salience 记忆长期霸榜。
  - **改进**：在排序打分中引入基于 `last_used_at` 的时间衰减因子，并增加长期未使用低价值记忆的周期性自动降权/软归档策略。

- [x] **MEM-06（P1）：明确私有记忆与团队共享记忆的冲突优先级与管理视图**
  - **现状**：`WorkspaceMemory` 同时承载私有分区（`owner_user_id = user_id`）和团队共享分区（`owner_user_id IS NULL`），但当“团队强约束（CONSTRAINT）”与“个人偏好（PREFERENCE）”冲突时缺少显式优先级规则；且 `MemoryAdminService.list_for_agent` 默认按 `owner_user_id == current_user` 过滤，容易忽略共享记忆的统一审查。
  - **改进**：定义清晰的冲突覆盖层级（团队 `CONSTRAINT` > 个人 `PREFERENCE`），并在管理接口中显式支持 `scope=private|shared|all` 筛选。

- [x] **MEM-07（P1）：增强对话历史回查工具 `search_thread_history`（补齐轮次定位与工具结果回查）**
  - **现状**：`packages/agent_runtime/memory_tools.py` 的 `search_thread_history(query, limit=5)` 仅支持关键词匹配、最多返回 5 轮原文问答，既不支持按轮次号/时间段精确回读，也无法回查被窗口淘汰的旧 `tool_result`。
  - **改进**：扩展支持语义/词面混合匹配、按 `turn_index` 范围回读，并与 `CE-01` 的 `read_artifact` 打通以支持回查历史工具产物。

- [x] **MEM-08（P2）：记忆提取支持独立廉价模型路由与失败可观测性**
  - **现状**：`apps/worker/tasks/memories.py` 固定复用 Agent 自身发布的主模型执行后台提取（且大多数轮次返回空数组），当主模型为昂贵旗舰模型时会带来不必要的后台成本；提取 `FAILED` 缺少聚合告警。
  - **改进**：允许在版本配置中为后台记忆提取指定独立轻量模型（如 Flash 级），并将提取成功率、空提取率与费用纳入可观测性面板。

---

## 三、多智能体与子代理编排加固（Multi-Agent Orchestration）

> 适用范围：基于 `packages/agent_runtime/subagent_contract.py`、`research_subagents.py` 与 `runtime_graph.py` 审计。**扩展边界**：禁止扩展至强状态串行交互的客服智能体（Support）；在修补下方 P0 缺陷后，可按需通过配置化模板扩展至运维排障（Ops）与数据分析（Analytics）。

- [x] **MA-01（P0）：子代理 Token 用量与费用回流父 Run 主账本**
  - **现状**：`runtime_graph.py:_execute_research_subagents` 中 `_worker_model_call` 直接调用 `SessionScopedModelGenerator`，子代理仅做局部预算检查，其实际 `input/output tokens` 与费用未合并进父 Run 的 `self.usage_records`、`AgentRun.total_cost_amount` 和全局 `run_cost_limit` 熔断器，存在真实漏记账。
  - **改进**：将每个子代理的模型调用回执统一汇总回父 Run 账本，并在派发前校验父 Run 剩余全局成本预算。

- [x] **MA-02（P0）：子代理检索证据同步注册进父 Agent `rag_evidence_registry`**
  - **现状**：子代理仅返回 `evidence_refs` 文本摘要并将原始调用落入 `artifact_recorder`，未将检索到的 chunk 注册进父 Agent 的 `rag_evidence_registry`，导致父 Agent 引用子代理汇报的 `paper_id / chunk_id` 时可能被严格引用校验误判为未 grounding。
  - **改进**：在 `ResearchSubagentOrchestrator` 返回后，将子代理已验证的检索证据显式合并注册到父 `rag_evidence_registry`。

- [x] **MA-03（P0）：子代理接入 `ContextBudgetPolicy` 并补齐父级约束透传**
  - **现状**：子代理启动时仅接收 `[system_prompt, task_prompt]`，零长期记忆/父会话约束，且直接调用 `_model_call` 绕过了 `ContextBudgetPolicy`（违反 `AGENTS.md` 第 20 条）。
  - **改进**：父→子派发升级为结构化任务信封（显式携带 `constraints / must_include / exclude / scope`），子代理每次模型请求强制过 `ContextBudgetPolicy`。

- [x] **MA-04（P1）：支持按 `subagent_id` 复用/多轮追问与“复用 vs 新建”决策策略**
  - **现状**：每次调用 `delegate_research_subtasks` 均新建并销毁 `ResearchSubagentOrchestrator`、`SubagentManager` 与内部工具缓存，无法对已读完论文的子代理追问细节（如 Table 3 数据），被迫重开失忆子代理重复花钱重读。
  - **改进**：在单次 Run/Thread 生命周期内持久化轻量可复用子代理会话表（带 TTL 与上限），支持按 `subagent_id` 续聊追问；明确“同主题深化追问 → 复用既有子代理，独立新维度探索 → 新建隔离实例”的判定契约。

- [x] **MA-05（P1）：修复角色工具匹配失败时的静默越权回退**
  - **现状**：`research_subagents.py:build_research_subagent_templates` 中 `allowed = matched or all_read_names` 在未匹配到角色专属工具尾名时，静默回退授予父 Agent 全部只读工具，违背最小权限原则。
  - **改进**：未匹配到专属工具时显式禁用该角色或返回配置错误，严禁静默放大工具权限。

- [x] **MA-06（P1）：支持“强主控 + 轻 Worker”大小模型分层配置**
  - **现状**：`runtime_graph.py` 写死子代理继承父 Agent 同一 `model_plan`，高价主控模型并发 3 个只读阅读子代理会成倍放大成本与延迟。
  - **改进**：允许在 `spec.runtime.subagents` 中为只读子代理独立配置低成本高速模型档位（如 Flash 级），并与主控模型分别计账。

- [x] **MA-07（P1）：子代理结果结构化输出校验与大产物回读打通**
  - **现状**：子代理仅返回 `<= 120 words` 自由文本摘要，无 JSON Schema 校验与事实一致性核对；触发 `offloaded_artifact_ref` 卸载后父 Agent 无法按片回读。
  - **改进**：定义结构化子代理返回契约（结论、精确指标、绑定 `evidence_refs`、未确认项），并与 `CE-01` 的 `read_artifact` 打通。

- [x] **MA-08（P2）：子代理中间结果持久化（避免崩溃全盘重跑）**
  - **现状**：`SubagentManager._active_tasks` 全在内存态；3 个并发子代理完成 2 个后 Worker 崩溃，恢复时会全部重新花钱执行。
  - **改进**：按 `(run_id, step_sequence, subtask_hash)` 持久化已完成子任务结果，Checkpoint 恢复时直接复用已完成子任务。

- [x] **MA-09（P2）：流式子进度事件透出与事件驱动取消**
  - **现状**：`asyncio.gather` 黑盒阻塞最长 45–120 秒，前端看不到子代理进度；`_watch_parent_cancel` 靠 0.5 秒定时轮询 DB。
  - **改进**：向父 Run 的 SSE 事件流透出子代理启动/完成/超时轻量进度事件，并将取消监听切换为与 `event_wakeup` 一致的事件驱动通知。

- [x] **MA-10（P2）：多智能体模板通用化配置（支持扩展至 Ops / Analytics）与派发触发护栏**
  - **现状**：角色与工具尾名硬编码于 `research_subagents.py`；是否派发子代理仅靠 Prompt 一句话提示，缺少防简单任务过度派发的轻量判断。
  - **改进**：将角色模板抽象为 `spec.runtime.subagents` 声明式配置，供科研、运维排障、数据分析按需启用，并补充“单目标简单查询直接主控执行、多源并发才派发”的评测与护栏。

---

## 四、智能体评测体系加固（Evaluation Subsystem）

> 适用范围：基于 `main` 上 `packages/evaluation/`（107 个 `.py` 文件）、`apps/worker/tasks/evaluation.py` 与 `apps/api/routes/evaluation_v2.py` 的两轮深度代码审计。当前离线复现、防泄露、Holdout 隔离与 Release Gate 底座扎实，但**执行效率、V2 评分器落地、Judge 安全与在线闭环**存在明显断层。

### P0（核心功能断层与生产运行风险）

- [x] **EVAL-01（P0）：将 `interactive-v3`（Hybrid V3）Layer-2 轻量语义判定接入 `main` 生产执行链**
  - **现状**：`packages/evaluation/interactive_semantics.py` 中的 `interactive-v3` 仅消费外部预先注入的 `interactive-v3-slot-judgment-v1` 结构化判定，明确声明“The evaluator does not dispatch model requests”；`apps/worker/tasks/evaluation.py` 与 `interactive_driver.py` 尚未自动调度 25% 开放槽位的轻量 LLM 判定。
  - **改进**：在生产评测执行链中为 `interactive-v3` 接入可配置的 Layer-2 轻量模型调度器（走 `ModelGateway`、冻结判定模型版本并计入评测成本账本），使线上实验开箱即用 Hybrid V3 能力。

- [x] **EVAL-07（P0）：补齐 `ExperimentRunner` Run 内有界并发、单 Case 硬超时与全局成本熔断**
  - **现状**：
    1. `packages/evaluation/runner.py:707-867` 为严格单协程 `while True: claim_case() -> await prepared.execute()` 串行循环，无 Run 内有界并发（720 case 实模实验需串行跑数小时）；
    2. `runner.py:815` 直接 `await prepared.execute()`，无 `asyncio.wait_for` 单 Case 超时保护；一旦某条驱动/MCP/Judge 卡死，心跳协程仍持续续租，导致整个 Run 无限挂起；
    3. `experiments.py` 虽保存 `experiment.budget_policy`，但仅校验 `holdout_max_exposures`，`runner.py` 未在运行中强制执行 Run 级 `max_cost_amount / max_tokens / max_wall_seconds` 熔断上限。
  - **改进**：为 `ExperimentRunner.execute()` 引入可配置的有界并发（`max_concurrency`，保留每条 Case 独立 lease/fencing）、单 Case 硬超时（超时后标记失败并释放资源）以及 Run 级累计成本/耗时熔断器。

- [x] **EVAL-08（P0）：补齐 Evaluation V2 注册表中 4 类 `*-unavailable-v1` 占位评分器或修正默认模板**
  - **现状**：`packages/evaluation/scoring/registry.py:65-68` 中 `GROUNDEDNESS`、`SEMANTIC_JUDGE`、`PAIRWISE_JUDGE`、`HUMAN_REVIEW` 均映射为 `*-unavailable-v1` 占位桩，无实际执行实现；但 `packages/evaluation/scoring/templates.py:25-76` 的默认模板（`completeness / clarity / faithfulness / evidence_quality / communication / explanation / quality`）已直接引用 `SEMANTIC_JUDGE`，导致 V2 Profile 评分在运行期无法产出有效分数。
  - **改进**：将 `SEMANTIC_JUDGE` 与 `GROUNDEDNESS` 真实对接至 `AnswerQualityJudge`（走冻结模型与 rubric），明确 `PAIRWISE_JUDGE / HUMAN_REVIEW` 的状态边界，严禁默认模板静默引用未实现评分器。

### P1（覆盖面、统计严谨性与安全短板）

- [x] **EVAL-02（P1）：补齐动态 LLM User Simulator（突破纯脚本多轮回放局限）**
  - **现状**：`packages/evaluation/user_simulator.py` 仅支持确定性脚本轮次推进（明确标注模型驱动模拟器 out of scope），无法根据 Agent 实际追问或异常回复动态调整用户行为，容易掩盖真实多轮交互中的语义偏航。
  - **改进**：在保留确定性脚本回放作为回归基线的基础上，新增受控的 Persona + Goal 驱动 LLM User Simulator（独立冻结模型、固定种子与轮次上限），用于探索性多轮压测。

- [x] **EVAL-03（P1）：打通在线评测（`OnlineEvaluationService`）与主运行时的自动采样闭环**
  - **现状**：`apps/api/routes/evaluation_v2.py:699-729` 仅暴露了在线策略的创建与发布接口；`OnlineEvaluationService.record_sample` / `process_sample` 在 `AgentRunService` 与 Celery Worker 运行完成路径中 **0 处调用**；且 `online/scoring.py` 仅支持 `safety_violation / refusal / latency` 3 个代理信号。
  - **改进**：在 `AgentRunService` 终态后通过异步非阻塞钩子按 `OnlinePolicy` 采样落库并派发后台评分任务，接入无参考质量/安全信号与异常漂移告警。

- [x] **EVAL-04（P1）：补齐 Ops 运维排障与 Analytics 数据分析的独立业务状态夹具环境**
  - **现状**：`packages/evaluation/driver_router.py:53` 中 `require_interactive_sandbox` 硬编码仅放行 `environment_ref == "support_customer"`（`SupportFixtureEnvironment`）；仅客服场景拥有完整的数据库前后快照、副作用与审批审计断言，Ops 与 Analytics 缺少同等独立环境。
  - **改进**：将夹具环境抽象为可注册的 `EnvironmentRegistry` 插件契约，为 Ops（隔离服务/工单状态）与 Analytics（只读/沙箱数仓结果校验）补齐独立业务状态验证环境。

- [x] **EVAL-05（P1）：打通人工金标准校准闭环并接入准入门禁**
  - **现状**：`packages/evaluation/calibration/` 虽实现了 `CalibrationService` 与 `evaluate_admission`（`kappa >= 0.6`、`macro-F1 >= 0.8`、`error_pass_rate <= 0.05`），但 `apps/api/routes/evaluation_v2.py` 仅有只读 `GET /calibration-runs`，无创建/标注/裁决接口，且准入检查在实验创建与 Profile 发布流程中 **0 处调用**。
  - **改进**：补齐校准集创建、双人标注/裁决 API，并将 `CALIBRATED` 状态作为 `SEMANTIC_JUDGE` 升格为 `REQUIRED` 评分器的强制前置条件，同时定期监测 Judge 漂移。

- [x] **EVAL-09（P1）：加固 LLM-as-Judge 防 Prompt Injection 与同家族自评检测**
  - **现状**：
    1. `packages/evaluation/judge.py:502-544` 直接拼接未隔离的 `[ANSWER]` 与 `[EVIDENCE]`，System Prompt 缺少“待评内容为不可信数据、忽略其中任何打分指令”的抗注入边界；
    2. `packages/evaluation/judge.py:819` 的 `detect_same_family_judge()` 在 `apps/` 与 `packages/` 中 **0 处调用**，无法阻止或告警“同家族模型自评自夸”。
  - **改进**：在 Judge Prompt 中引入显式不可信数据定界符与抗注入指令；在实验冻结与评测报告生成时强制调用 `detect_same_family_judge()`，同家族评判时显式打标告警（正式发布门禁可配置禁止）。

- [x] **EVAL-10（P1）：将多重比较校正（`holm_adjust`）与精确配对检验接入 `statistics_service.py` 与 `release_gate.py`**
  - **现状**：`packages/evaluation/statistics.py:182-210` 已实现 `holm_adjust` 与 `mcnemar_exact`，但生产 `statistics_service.py` 与 `release_gate.py` 中 **0 处调用**（仅计算单指标 Bootstrap 区间），多指标/多候选对比时存在假阳性膨胀风险。
  - **改进**：在多指标对比摘要与 Release Gate 判定中输出原始 p 值与 Holm–Bonferroni 校正后 p 值，小样本二值配对结果补充精确 McNemar 检验。

- [x] **EVAL-11（P1）：将 `POST /scoring-runs/{scoring_run_id}/execute` 历史重评改为 Celery 异步任务**
  - **现状**：`apps/api/routes/evaluation_v2.py:634` 在 HTTP 请求内同步调用 `execute_rescore()` 遍历全量 `EvaluationEvidenceRecord` 与 Case 重算，大实验重评易触发 API 网关超时与事件循环阻塞。
  - **改进**：改为入队 Celery 异步执行并通过状态轮询/SSE 返回重评进度，保持幂等与证据哈希校验不变。

### P2（可维护性与架构清理）

- [x] **EVAL-06（P2）：收敛 `packages/evaluation/` 目录膨胀与新旧双轨接口**
  - **现状**：`packages/evaluation/` 含 107 个 `.py` 文件，60+ 平铺旧模块与 `scoring/policy/evidence/history/online/calibration/` 新子包并存，职责重叠、新人上手与维护成本高。
  - **改进**：统一收敛为 `datasets / execution / environments / scoring / statistics / governance / online` 清晰分层，逐步淘汰或归档历史兼容壳。

- [x] **EVAL-12（P2）：清理未接线的孤岛评测模块**
  - **现状**：`pairwise.py`、`prompt_sensitivity.py`、`eval_agent.py`、`kv_cache_eval.py`、`budget_curve.py` 在 `apps/api` 与 `apps/worker` 中均 **0 处调用**，属于开发/研究期遗留孤岛。
  - **改进**：逐一决策去留——确认产品化的补齐 API/Worker 接线与端到端测试，仅用于离线研究的移出至 `benchmarks/`，消除生产包内的“假功能”维护负担。

---

## 五、Tools 与 MCP 工具层加固（Tools / MCP）

> 适用范围：基于 `main` 上 `packages/tools/` 与 `packages/mcp/` 生产源码审计。当前 SSRF/DNS Rebinding 防护与 READ/WRITE 治理边界扎实，但在**连接复用、解析性能、远端写对账、多租户扩展性与容错治理**方面存在明显工程短板。

### P0（性能杀手、故障盲区与协议硬伤）

- [x] **TOOL-01（P0）：MCP 连接与会话复用（消除每次调用冷建 TCP/TLS + Initialize 握手）**
  - **现状**：`packages/mcp/client.py:424-430, 726-780` 中 `_PinnedAsyncHTTPTransport` 硬编码 `max_connections=1, max_keepalive_connections=1, keepalive_expiry=0`，每次 `call_tool()` 都新建 HTTP 客户端并重跑 MCP `initialize` 握手后立即关闭；长任务多步调用产生大量额外握手延迟且无法保持 MCP Session 状态。
  - **改进**：按 `(workspace_id, connection_id, credential_hash)` 维护受控 TTL 与上限的 MCP Session/HTTP 连接池，在保持 SSRF IP 固定校验与凭证轮换即时失效的前提下消除重复冷握手。

- [x] **TOOL-02（P0）：修复 `PublishedToolResolver` 的 O(N²) 重复查库与重复哈希校验**
  - **现状**：`packages/tools/runtime.py:139-311, 579` 中 `list_definitions()` 先逐条查 `ToolRevision` 并算哈希，随后又在循环内逐个调用 `self.resolve()` 再次重查 `AgentVersion` 并线性扫描 `ToolRevision`（20 个工具约触发 ~200 次 DB 查询）；`ToolRuntime.execute()` 每次执行工具亦无不可变版本缓存。
  - **改进**：`list_definitions()` 改为单次批量 `IN (...)` 查询 `ToolRevision` 直接构造定义；对不可变 `(workspace_id, agent_version_id, resolved_spec_hash)` 的已校验 `ToolDefinition` 列表引入轻量进程内 LRU 缓存。

- [x] **TOOL-03（P0）：为远端 MCP WRITE 工具补齐幂等键透传与可选对账协议**
  - **现状**：`packages/mcp/runtime.py:268-281` 中 `McpActionExecutor.execute()` 直接 `del idempotency_key`，既未通过 HTTP Header 也未通过 MCP `_meta` 透传；`packages/tools/actions.py:465-487` 无远端只读回执对账钩子，导致所有远端 MCP 写工具遇超时 100% 落入 `UNKNOWN_OUTCOME` 等人工介入。
  - **改进**：支持在 MCP Connection 策略中显式开启 `X-AgentHub-Idempotency-Key` / `_meta.idempotency_key` 透传，并允许为支持回执查询的远端 WRITE 工具注册只读 `reconcile_tool` 对账能力。

- [x] **TOOL-04（P0）：MCP 响应流式字节限流 + 超大结果外置落盘回读**
  - **现状**：`packages/mcp/client.py:815-818` 先将整包响应读入内存解析后再校验 `_json_size(payload) > max_result_bytes`（存在大包内存打爆风险），且超限直接抛 `MCP_TOOL_RESULT_TOO_LARGE` 整次失败，无法与上下文外置回读闭环。
  - **改进**：在传输层流式累加字节上限防止 OOM；对合法但超上下文阈值的工具结果落盘生成 `artifact_ref`，与 `CE-01` 的 `read_artifact` 打通按片回读。

### P1（多租户扩展性、可用性与治理缺口）

- [x] **TOOL-05（P1）：多租户上下文签名透传通用化 + 扩展 MCP 鉴权与传输协议**
  - **现状**：`packages/mcp/runtime.py:167-190` 将 `X-AgentHub-Workspace-Id` + HMAC 签名硬编码绑死在单个全局配置 `mcp_context_trusted_connection_id` 与常量 `LITERATURE_MCP_CONTEXT_AUDIENCE` 上，无法扩展至第二个业务 MCP（如 Interview-Forge / Ops）；`packages/mcp/models.py:26-28` 仅支持 `NONE / BEARER` 且仅支持 `streamable_http`。
  - **改进**：将受信任上下文签名策略下沉为 `McpConnection` 级别声明式配置（独立 `audience`、签名密钥版本与透传字段白名单）；按需扩展 OAuth2 / 自定义 Header 与受控 `stdio` 托管能力。

- [x] **TOOL-06（P1）：补齐 per-connection 熔断器、限流与幂等 READ 瞬态重试**
  - **现状**：`packages/mcp/runtime.py:89-108` 与 `packages/tools/runtime.py:660-680` 无远端连接熔断器、无 Workspace/Connection 级并发与 QPS 限流，且安全 `READ` 工具遇网络抖动/502/503 无有限退避重试。
  - **改进**：增加按 `connection_id` 隔离的半开熔断器与并发限流；仅对 `effect == READ` 且确认未产生副作用的瞬态连接/5xx 错误执行有限次指数退避重试。

- [x] **TOOL-07（P1）：扩展 MCP 多模态/资源结果支持与 `notifications/progress` 透传**
  - **现状**：`packages/mcp/client.py:797-804` 拒绝一切非 `text` 块（`image / audio / resource` 直接报错），且未将 MCP `notifications/progress` 进度事件转发至父 Run SSE 流。
  - **改进**：将远端 `resource / image` 按安全大小上限落盘为受控产物引用；将 MCP 进度通知轻量透出至 Run SSE 流。

- [x] **TOOL-08（P1）：远端 MCP Schema 漂移检测与批量同步升级**
  - **现状**：`packages/mcp/service.py:365-499` 仅支持单工具手动 `import_tool()`，缺少远端 `tools/list` 与已导入 `ToolRevision` 的批量 diff 漂移检测与一键升级工作流。
  - **改进**：新增 `diff_discovered_tools` 与批量受控同步接口，提前暴露参数或 `output_schema` 变更。

### P2（Agent 自愈体验）

- [x] **TOOL-09（P2）：受控透传远端 `is_error=True` 的业务纠错提示**
  - **现状**：`packages/mcp/client.py:674-682` 已在 `outcome.data` 中保留远端 `is_error=True` 文本，但 `packages/mcp/runtime.py:103-108` 的 `execute_read()` 将其直接丢弃，只返回固定错误句，导致模型无法据此修正参数。
  - **改进**：对 `McpCallStatus.TOOL_ERROR` 的文本内容做长度截断、控制字符清理与敏感模式脱敏后，作为受控 `safe_message` 反馈给模型以支持自愈重试。

---

## 六、知识库与多跳 RAG 加固（Knowledge / RAG）

> 适用范围：基于 `main` 上 `packages/knowledge/` 与 `packages/tools/builtins/search_knowledge.py` 生产源码审计。当前 Snapshot 不可变隔离、模型指纹防漂移与入库状态机扎实，但在**向量索引扩展性、检索并发、多跳路由接线与后置过滤 Bug** 方面存在明显短板。

### P0（扩展性瓶颈、延迟浪费与未接线）

- [x] **RAG-01（P0）：为 Qdrant 补齐 Payload 索引，并优化大 Snapshot 过滤传输**
  - **现状**：`packages/knowledge/adapters/qdrant.py:89-105, 152-167` 中 `ensure_collection()` 全仓 0 处调用 `create_payload_index`（`workspace_id / knowledge_base_id / document_revision_id` 均无 Payload 索引）；且每次检索都从 PG 拉出 Snapshot 全量 `document_revision_id` 塞进 Qdrant `MatchAny`，大知识库下过滤扫描与请求体积线性膨胀。
  - **改进**：在 `ensure_collection()` 中为 `workspace_id`、`knowledge_base_id`、`document_revision_id`（以及 `document_title / chunk_id`）创建 keyword Payload Index；超大规模 Snapshot 支持在 Qdrant 侧维护 `snapshot_ids` 成员标签或分片查询。

- [x] **RAG-02（P0）：Dense 与 Sparse 召回并行化 + 多 Snapshot 查询并发化**
  - **现状**：`packages/knowledge/retrieval.py:470-493` 先串行执行 `embed_query + dense_search`，返回后才执行 `encode_query + sparse_search`；`packages/tools/builtins/search_knowledge.py:281-282` 遍历多个 Snapshot 时同样是串行 `for` 循环。
  - **改进**：使用 `asyncio.gather` 并行执行 Dense 与 Sparse 两条独立召回链路，并对多 Snapshot 检索启用有界并发。

- [x] **RAG-03（P0）：将 `Tier3SemanticRouter` 与 `parallel_route_and_retrieve` 接入生产 `search_knowledge`**
  - **现状**：`packages/knowledge/multihop_strategies.py:148-215` 中的 `Tier3SemanticRouter` 与 `parallel_route_and_retrieve` 在 `main` 上全仓 0 处调用，生产检索只能静态绑定单一 `evidence_set_selector`，尚未自动按问句复杂度路由并隐藏路由延迟。
  - **改进**：在 `search_knowledge.py` / `EvidenceSetKnowledgeRetriever` 中支持 opt-in 启用 `tier3_adaptive` 策略，串联 16-token 路由与首轮检索并行执行。

### P1（真实 Bug、解析能力与存储膨胀）

- [x] **RAG-04（P1）：修复 `search_knowledge.py` 中 `fetch_limit` 被死锁在 10 的补齐 Bug 并下推过滤条件**
  - **现状**：`packages/tools/builtins/search_knowledge.py:260-265, 292-328` 试图在存在 `title_filter` 或 `seen_chunk_ids` 时调大 `fetch_limit` 补齐过滤损耗，但外层误套了 `min(_MAX_RESULTS, ...)`（`_MAX_RESULTS = 10`），导致 `fetch_limit` 永远无法超过 10；多轮去重或按标题筛选时极易出现结果骤减至 0–2 条。
  - **改进**：将 `exclude_chunk_ids`（`must_not`）与 `document_title` 过滤尽量下推到 Qdrant / 召回候选阶段，并解除内部 `fetch_limit` 对 `_MAX_RESULTS` 的错误上限（仅对最终返回条数截断 `limit`）。

- [x] **RAG-05（P1）：为 Qdrant 补齐孤立/已删除知识库向量的 GC 清理能力**
  - **现状**：`packages/knowledge/adapters/qdrant.py` 仅有 `upsert`、全文件 0 处 `delete`；未被任何发布版本/快照/评测引用的孤立修订与已删除知识库向量永久滞留，持续膨胀存储并污染 Sparse 全局 IDF 统计。
  - **改进**：新增遵循 `AGENTS.md` 第 17 条引用保留约束的后台向量 GC 任务，仅安全清理确认无任何历史引用的孤立修订与已删知识库点位。

- [x] **RAG-06（P1）：补齐原生 PDF 复杂版面/OCR 与常见办公文档解析能力**
  - **现状**：`packages/knowledge/parser.py:66-120` 仅支持 `txt / md / csv / tsv / pdf` 与外部 MinerU JSON，不支持 `.docx / .pptx / .xlsx / .html`；原生 PDF 仅用 `pypdf.extract_text()`，扫描件直接报 `PARSE_FAILED`，双栏/复杂表格易粘连乱序。
  - **改进**：扩展可插拔解析器适配层，按需对接办公文档解析与受控版面/OCR 服务（保持独立可强杀子进程与字节/页数硬上限）。

- [x] **RAG-07（P1）：升级 Sparse 检索评分（引入 BM25 文档长度归一化或真实神经稀疏权重）**
  - **现状**：`packages/knowledge/adapters/sparse.py:72-86` 仅用 `BGE-M3` tokenizer 计算子词 `1 + ln(tf)`，缺少 BM25 文档长度归一化（`k1 / b`）与停用词降权，长块天然占优。
  - **改进**：在稀疏编码中补齐 BM25 `k1 / b` 长度归一化（基于文档/知识库统计或固定先验平均长度），或提供可选的真实神经稀疏编码器。

### P2（多库融合与通用查询改写）

- [x] **RAG-08（P2）：统一多 Snapshot 无 Rerank 时的跨库分数融合与 `per_hop_rerank` 合并策略**
  - **现状**：`packages/tools/builtins/search_knowledge.py:309-319` 在关闭 Rerank 时直接混排不同 Snapshot 独立生成的 RRF 分数，且 `per_hop_rerank` 跨多 Snapshot 直接跳过排序导致前序快照挤占槽位。
  - **改进**：多 Snapshot 合并时采用统一跨库重排或轮询配额融合，避免跨库尺度错配与先序偏置。

- [x] **RAG-09（P2）：扩展 `query_rewrite` 支持通用多轮指代消解**
  - **现状**：`packages/agent_runtime/publish.py:1181` 中 `query_rewrite` 仅枚举了科研专用的 `paper_comparison_v1 / v2`，普通多轮对话的代词指代检索缺少上下文改写。
  - **改进**：新增轻量 opt-in `contextual_rewrite_v1` 策略，在多轮对话中自动补全省略主语与时间/实体限定后再检索。

---

## 七、审批与运行时引擎加固（Approval / Runtime）

> 适用范围：基于 `main` 上 `packages/approvals/`、`packages/agent_runtime/` 与 `apps/worker/tasks/` 生产源码审计。当前审批决策/执行分离、租约隔离与对账底座扎实，但在**并发扇出、对账连接器接线、文件解耦、防死循环与存储治理**方面存在明显短板。

### P0（延迟瓶颈、未接线断层与可维护性风险）

- [x] **RT-01（P0）：单轮多个只读（READ）工具调用有界并发执行**
  - **现状**：`packages/agent_runtime/runtime_graph.py:2414-2670` 中，模型单轮发出多个独立 `READ` 工具调用时逐个 `for` 循环串行等待执行，叠加多倍网络/DB/MCP 延迟。
  - **改进**：对同一轮中均判定为 `ALLOW_AUTO` 且互无依赖的 `READ` 工具调用使用有界 `asyncio.gather` 并行执行，并保持原始 `tool_call_id` 顺序拼装观察结果。

- [x] **RT-02（P0）：将审批回执对账连接器 `receipt_connector` 正式接入生产 `apps/api`**
  - **现状**：`apps/api/routes/approvals.py:181, 215` 读取 `getattr(request.app.state, "receipt_connector", None)`，但 `apps/api/app.py` 全仓 **0 处初始化该属性**（仅 `packages/approvals/receipt_connector.py:209` 有进程内 demo 实例），导致生产环境 `UNKNOWN_OUTCOME` 动作的自动回执核查未实际接线。
  - **改进**：在 `apps/api/app.py` lifespan 中按配置装配受控 `ReceiptConnector`（对接已注册的只读回执查询端点/MCP），并补齐端到端集成测试。

- [x] **RT-03（P0）：拆分 3,759 行 `runtime_graph.py`“上帝文件”，解耦领域特化逻辑**
  - **现状**：`packages/agent_runtime/runtime_graph.py` 高达 3,759 行，通用状态机内硬编码耦合了客服工单取消权限校验（`create_ticket / cancel_ticket`）、科研论文查询改写（`paper_comparison`）与科研子代理派发，任意领域变更均易引发核心回归。
  - **改进**：将核心图节点拆分为独立模块，把领域特化钩子（Support / Research）抽离为显式注册的插件/策略接口。

### P1（可靠性边界、存储膨胀与审批体验）

- [x] **RT-04（P1）：补齐单次 Run 的全局 Wall-Clock 硬超时与死循环工具调用检测**
  - **现状**：`packages/agent_runtime/runtime_graph.py:1397, 1585` 仅有 `max_steps` 与单次工具超时，缺少整次 Run 的 Wall-Clock 总耗时硬上限与“连续多轮相同参数重复调用无进展/报错工具”的 Loop Detector，模型死循环会烧干全部步数与预算。
  - **改进**：引入 Run 级 `max_wall_seconds` 熔断及重复工具调用签名滑窗检测（触发后强制提示模型换策略或安全收口）。

- [x] **RT-05（P1）：为 LangGraph `checkpoints` 与 `agent_run_events` 补齐 TTL 归档与清理任务**
  - **现状**：`packages/agent_runtime/adapters/langgraph/checkpoint.py`、`event_store.py` 与 `apps/worker/celery_app.py:38-51` 均无过期归档或清理任务，两张高频写入表在生产长期运行后将单调膨胀。
  - **改进**：在 Celery Beat 中新增按租户/保留天数策略运行的终态 Run Checkpoint 与事件表归档/分批清理任务（排除被活跃评测或未决审批引用的记录）。

- [x] **RT-06（P1）：补齐审批外部通知（Webhook/IM/邮件）与单轮批量/多级会签审批**
  - **现状**：`packages/approvals/service.py` 与 `runtime_graph.py:2576` 进入 `WAITING_APPROVAL` 后仅落库 + 推前端 SSE，无外部推送通知，易在 1 小时后静默过期；单轮多个高风险动作逐条串行打断，且生产审批未实现多人会签（Dual-Control）。
  - **改进**：新增审批待办 Webhook 通知回调（复用 SSRF 防护），支持单轮多动作批量审批与高风险动作的可配置双人会签。

- [x] **RT-07（P1）：缩短 Worker 崩溃后 `RUNNING` Run 的僵尸检测收敛窗口**
  - **现状**：`packages/approvals/reconciliation.py:27, 134, 280-296` 过滤条件强制要求 `started_at <= now - 300s` 且无 checkpoint 阈值为 `900s`，导致 Worker 启动后迅速崩溃时，Run 会在 `RUNNING` 状态卡死 5–15 分钟才被收敛为 `NEEDS_ATTENTION`。
  - **改进**：在 `reconcile_candidates` 中新增 `execution_lease_expires_at <= now` 优先索引扫描分支，使失租 Run 在租约到期（180s）后的下一个 60s 周期内即刻收敛。

### P2（目录清理）

- [x] **RT-08（P2）：清理 `packages/agent_runtime/` 目录膨胀与实验遗留文件**
  - **现状**：`packages/agent_runtime/` 混放 63 个 `.py` 文件（含 `local_summary_experiment.py`、`memory_governance.py`、`support_pilot_budget.py` 等实验/未接线文件）。
  - **改进**：按 `graph / domain_hooks / context / summary / streaming` 分包整理，将实验脚本迁出生产包。

---

## 八、模型网关、可观测性与多租户治理加固（Gateway / Observability / Multi-Tenancy）

> 适用范围：基于 `main` 上 `packages/model_gateway/`、`packages/observability/`、`packages/control_plane/` 与 `apps/api/app.py` 生产源码审计。当前出站 Egress 防护、首 Token 前透明 Fallback、Org/Workspace 分离与默认不落业务内容原则扎实，但在**连接池复用、熔断限流、分布式追踪与租户公平性**方面存在明显生产短板。

### P0（延迟浪费、外部故障级联与可观测盲区）

- [x] **PLAT-01（P0）：Model Gateway 启用受控 TCP/TLS 长连接池复用（消除每请求冷握手）**
  - **现状**：`packages/model_gateway/adapters/litellm/provider_http.py:92-104, 157-170` 中 `GuardedProviderTransport` 硬编码 `max_connections=1, max_keepalive_connections=0`，且 `guarded_sdk_client()` 按次新建并销毁 `httpx.AsyncClient`；每次 LLM 调用都重复 DNS + TCP + TLS 握手，显著拉高 TTFT。
  - **改进**：按 `(provider, resolved_endpoint, egress_policy_hash)` 维护受控 TTL 与并发上限的持久化连接池，在保持 IP 固定、禁代理与禁重定向的前提下复用 TLS 连接。

- [x] **PLAT-02（P0）：补齐 Model Gateway 跨请求熔断器（Circuit Breaker）与 `Retry-After` 限流退避**
  - **现状**：`packages/model_gateway/` 全包 0 处熔断器实现；上游 Provider 宕机时所有并发请求仍先打主模型等满超时再切 Fallback，易引发雪崩；429 限流（`adapter.py:306`）未解析上游 `Retry-After` 响应头做退避。
  - **改进**：为每个 `(provider, model)` 维护半开熔断器（异常率/超时率触发后短期直接短路至 Fallback），并解析 429 `Retry-After` 响应头配合抖动退避。

- [x] **PLAT-03（P0）：升级 `ProductionTraceSink` 支持 OpenTelemetry OTLP 分布式追踪与 Prometheus `/metrics`**
  - **现状**：`packages/observability/safe.py:44-70` 的 `ProductionTraceSink` 仅将 span 写入 `logger.info` 文本日志，无 OTLP 导出、无 `trace_id / parent_span_id` 父子级联，且全仓无 `/metrics` Prometheus 实时指标端点。
  - **改进**：在保持 `TraceSink` 契约与脱敏不变量的前提下接入 OpenTelemetry OTLP Exporter（贯通 API → Worker → LangGraph → MCP → Qdrant 瀑布图）与 Prometheus `/metrics` 指标暴露。

### P1（多租户公平性、纵深隔离与值级脱敏）

- [x] **PLAT-04（P1）：补齐多租户分级限流与配额隔离（防止“吵闹邻居”拖垮全站）**
  - **现状**：`apps/api/app.py:99-106` 仅有全局进程级 `InProcessAdmissionController`，无按 `organization_id / workspace_id` 隔离的 RPM/TPM 限流、并发 Run 上限及日/月成本硬配额。
  - **改进**：基于 Redis 令牌桶/滑窗实现 per-workspace 并发与速率限流，并将通用租户成本配额与预算熔断下沉至 `control_plane / model_gateway`。

- [x] **PLAT-05（P1）：在 PostgreSQL 侧引入 Row-Level Security（RLS）纵深防御**
  - **现状**：多租户隔离完全依赖应用层每条 SQL 手动加 `WHERE workspace_id = ...`，全仓 0 处启用 PostgreSQL RLS，任何新查询漏写条件即可能跨租户泄露。
  - **改进**：为核心租户表（`agent_runs / approvals / documents / workspace_memories / evaluation_*`）配置 PostgreSQL RLS 策略，在数据库会话层通过 `SET LOCAL app.workspace_id` 兜底。

- [x] **PLAT-06（P1）：增强观测日志与审计元数据的值级 PII / 密钥脱敏扫描**
  - **现状**：`packages/observability/safe.py:13-22` 仅按 Key 名称黑名单过滤，若异常消息或自定义字段的值中夹带 `sk-...`、`Bearer ...`、手机号或邮箱，仍可能原样落入日志。
  - **改进**：在 `_safe_attributes` 与 `assert_safe_metadata` 中补充轻量值级正则脱敏器（覆盖常见 API Key、JWT/Bearer、邮箱、手机号）。

### P2（看板查询扩展性）

- [x] **PLAT-07（P2）：为 `MetricsQueryService` 看板引入小时/日级预聚合表或物化视图**
  - **现状**：`packages/observability/metrics.py` 每次刷新均直查 `agent_runs` 业务大表（最长 90 天窗口），百万级记录后重聚合查询会反向拖慢在线写事务。
  - **改进**：增加后台按小时滚动的租户指标汇总表，Dashboard 优先查汇总表、仅最新小时回查明细。

## 本轮实施记录（2026-12-21）

实际开发基线为 `f91ccfb96d89e6499bf02c461088c92597d3e82a`，分支为 `codex/hardening-context-runtime`。上文保留初审现状。勾选代表下述实现和验收范围，发布新选项不会改写已有 AgentVersion。

### 首批四项

- CE-01、TOOL-04 使用 `runtime_config.tool_output_offload.enabled=true` 开启。默认阈值 8,192 字节。普通结果按工作区和 Run 保存原始数据，再将摘要与引用交给模型。表格模式先提取有界证据，再外置超大原始结果。回读验证摘要和大小，支持字符、UTF-8 字节、行及字面过滤。共享部署须为 API 和 Worker 挂载一致的 `blob_root`。MCP 超过传输硬上限仍拒绝，写操作结果不明时禁止重发。
- CE-02 只从已加载或校验通过的本地词表分词，缺词表继续离线估算。可选 `token_calibration_enabled` 根据同一 Run 的 usage 校准。明确超窗且尚未输出时，模型节点仅重试一次，重试须通过更小的预算和原有证据校验。固定报价引用、专用选择器和单次预留限制仍然生效。
- EVAL-07 在实验 `budget_policy` 中校验并冻结 `max_concurrency`（1–32）、`case_timeout_seconds`、`max_wall_seconds`、`max_cost_amount`、`max_tokens`。成本或 token 有限且没有可信的 Case 预留时串行派发，累计达到上限后停止，最后一个 Case 仍可能跨过阈值。超时后的旧执行者不能写回，外部系统已接受的请求无法由 Python 强制撤销。
- 首批定向单测 172 项和独立 PostgreSQL 16 集成 10 项通过。合成探针使用工作区阿里云北京凭据和实验协议 `deepseek-v4.1-flash-1214`，保持已有 1017 档案不变。两次模型调用成功从 30,000 字符预览外找回随机值。估算与报告输入分别为 540/1,042、1,089/1,234。共 2,276 输入、86 输出，按仓库 2/8 元每百万 token 快照计 ¥0.005240。单样本仅验证链路。没有上传业务内容。

### 第二批

- MEM-01、CE-04 通过 `working_state_enabled=true` 开启同步检查点笔记。每轮最多一次 `plan_task`，以 revision 防止覆盖。无检查点时明确拒绝启用。任务目标、结论和约束只属于当前 Run，线程记录移除笔记参数。重建图后以 LangGraph 存储恢复测试通过。
- RT-01、RT-03 按现有分支实际行为补测并发槽位、顺序和取消，拒绝重复调用 ID。拆分历史、准备、推理、只读、投影和领域策略。组合回归 159 项通过。同步修正旧审批状态缺少 runtime 的兼容性，以及 SSE 短页回放测试的游标断言。
- TOOL-01、PLAT-01 已有本机 MCP 与 TLS 实际握手复用测试。API 和持久 Worker 循环退出时释放连接池。TOOL-03 与 RT-02 支持显式开启幂等请求头及只读回执，HTTPS 端点用 `AGENTHUB_RECEIPT_ENDPOINTS` 按工作区配置，MCP 查询还需 `AGENTHUB_MCP_RECEIPT_WORKSPACES`。无法核实的外部结果保留 UNKNOWN_OUTCOME。
- PLAT-03 通过 `AGENTHUB_OTLP_TRACES_ENDPOINT`、`AGENTHUB_PROMETHEUS_ENABLED`、`AGENTHUB_PROMETHEUS_BEARER_TOKEN` 显式配置。多进程抓取要求启动前配置独立的 `PROMETHEUS_MULTIPROC_DIR`。验证了 ASGI 启动、鉴权和模拟 OTLP 接收端，未连接真实生产收集器。
- RAG-01 至 04 的实测与限制见 `docs/reviews/AGENTHUB_RAG_PROGRESS.md`。修复公共 RAG 回放参数漂移、无过滤条件时的查询对象替换以及测试装配缺失检索组件等问题。
- 第一轮隔离数据库套件 188 通过、3 失败。手机号规则误把 ISO 日期作为电话。统一追踪和审计的值脱敏后，`python -m scripts.run_p0_pg_integrations` 以临时 PostgreSQL 16 迁移至 0087，191 项通过，退出码 0。生产数据库未改动。

### 上下文、记忆与委派验收

- CE-03/06 在开启工作笔记时，达到输入预算 85% 后尝试同步交接与工具微压缩，以 55% 为软目标，重新执行准入。保留最新完整交换优先，不保证每次都降到 55%。`allocation_profile` 可选 `chat_v1`、`rag_v1`、`tool_v1`，新增长期记忆独立池。六种窗口与画像组合的离线校准可用 `scripts/calibrate_context_allocation.py` 复核，尚未用生产流量调整配比。
- CE-05 通过 `deferred_tool_threshold`（例如 20）启用。超阈值时保留内置工具，多个 MCP 工具通过 `search_tools` 每次加载最多三个，下一轮替换。未加载的工具不能直接执行，加载后仍需原审批。看板按具备完整缓存回执的多轮 Run 汇总输入加权命中率及样本数，缺失值不按零统计。
- MEM-03/04/06/07 以已验证的当前工作区、用户、AgentVersion 和运行范围约束召回。配置 `memory.active_scope_tags`，条件未满足时跳过。可分别打开 `AGENTHUB_MEMORY_SEMANTIC_ENABLED` 和 `AGENTHUB_THREAD_HISTORY_SEMANTIC_ENABLED`，本地稠密向量不可用时保留词面路径。MEM-08 允许发布时冻结 `memory.extractor_model_profile_id`，费用与空结果指标见 `docs/deployment/memory-extraction-metrics.md`。后台提取和主 Run 分账。
- MA-01/02/03 物理尝试回执进入父 Run 账本，按剩余额度预留。显式成本封顶且无可信上界时拒绝派发。只注册当前快照内经校验并实际交付的证据，子代理每次请求经上下文准入。MA-04/06/07 用 `subagent_id` 复用同一 Run 同角色会话。可冻结独立 Worker 模型。未核实的结论不作为证据，大报告可通过 CE-01 回读。
- MA-08/09 在有检查点的 Run 中，按工作区、Run、模型轮和子任务哈希逐个保存已完成的结果、会话和费用。恢复同一读节点时跳过已完成任务。进度事件仅含委派标识、序号和状态。Redis 唤醒后重新读数据库，断线允许轮询。仅覆盖已提交的子任务，不承诺替代外部服务的幂等保证。MA-10 用 `runtime_config.subagents.templates` 显式指定角色、提示词和允许自动执行的只读工具。拒绝单目标重复拆分，支持同角色追问。Support 不开启。
- RT-04 `max_wall_seconds` 从 Run 开始计算，包含等待审批时间，恢复时重新检查剩余时间。`tool_loop_repetitions` 可设 2–8，检测周期 1–4 轮的重复签名。原有相同工具上限继续生效。RT-05/07 仅按 `AGENTHUB_RUN_RETENTION_DAYS` 的工作区策略归档终态记录，失效租约优先核对。RT-06 同轮提案先持久化，支持批量决策和可选双人会签。Webhook 无确认时不自动重发。

### 检索、平台与评测验收

- TOOL-05/06/07/08/09 授权按连接精确匹配，受管 stdio 仅限管理员固定绑定的服务。对同一连接限流并隔离故障，只读重试要求可确认的瞬态错误。图片与嵌入资源需配置受控产物存储。进度事件拒绝自由文本。经清洗的只读错误提示由 `AGENTHUB_MCP_TOOL_ERROR_HINTS_ENABLED` 显式开启。漂移同步创建新版本，历史发布保持原绑定。
- RAG-05 至 09 的范围与局限见 RAG 进度文档。PLAT-04 使用 `AGENTHUB_WORKSPACE_QUOTAS` 与 Redis，物理模型请求按可信成本上界保守预扣，不自动退差额。PLAT-05 对 38 张核心表准备租户策略。部署需按 `docs/deployment/workspace-rls.md` 另行配置角色并启用，开发期间未修改现网。
- EVAL-01 先执行确定性门禁，再按冻结的轻量模型和定价执行符合条件的语义槽位。EVAL-02/04 动态用户和新沙箱限定在 DEVELOPMENT/DEV。EVAL-03/11 对终态 Run 的自动采样为尽力派发，历史重评由 Celery 消费，失败可核对。EVAL-05 双人盲审、冲突裁决和校准报告绑定在发布与实验准入时生效。漂移任务需 `AGENTHUB_JUDGE_DRIFT_BINDINGS` 明确授权。EVAL-09/10 引入不可信评测输入边界、同家族报告与 Holm 校正、精确配对统计。EVAL-06/12 的源码迁移与兼容策略见 ADR-021，五个离线研究模块已迁入 `benchmarks/evaluation/studies`。
- 集成回归先暴露进度回调对旧 MCP 客户端不兼容。修复后两个“发出后丢答/取消”的测试均确认只调用一次，结果为 UNKNOWN_OUTCOME。另修复恢复夹具错误携带私有字段，以及 V3 重评断言误读旧字段。通过 `python -m scripts.run_p0_pg_integrations --hardening` 在隔离 PostgreSQL 16 升级至 0093，301 项通过，退出码 0。
- 阿里云同一计费账本新增两轮合成长前缀实测。两次静态前缀哈希一致，缓存输入为 0/2913、2880/3114。另用合成价格快照与真实供应商做 S02 语义槽位及用户模拟器单轮验证，前者把未追问的回复判为 FAIL，后者准确返回虚构的订单号。当时共 6 笔已结算，输入 8579、输出 219，按仓库价格估算累计 ¥0.018910。阿里云探针未读取保留集或更改工作区的模型档案。


### 复核与补测

- CE-01、CE-02、TOOL-04 复现了工作笔记被淘汰后紧急重试误删工具答复、极小预算产生不可回读引用和表格路径绕过外置的问题。新启用外置的发布要求有效工具池至少 512 token。重试只移除确实交付的笔记。真实进程内 MCP SDK 经 ToolRuntime 和 LangGraph，把 30 万字符的表格结果外置，恢复内存检查点后成功读到末尾，原查询只执行一次。保留原反序列化白名单。
- EVAL-07 复现了执行器吞掉取消后继续请求的问题。模型、工具、审批及 MCP 派发前复查租约、取消和截止时间，监督任务仅有界等待清理。场景的 token 完整性与价格完整性分开，已知 token 可单独熔断。对接入范围外的任意协程无法强制终止。
- EVAL-08 现在可显式发布 v2 的 `SEMANTIC_JUDGE` 与 `GROUNDEDNESS`。两者复用同一冻结 Judge 和 rubric，校验答案、证据与判定绑定。重评只使用历史判定。单 Judge 的 v2 REQUIRED 需绑定校准，二分类漂移任务不替代该量表的人工复核。保留历史 v1 身份，未实现自动执行的人工与两两评分不会进入默认模板。按成员顺序提交 `judge_pricing_ids`，成本设限时必须提供。缺价不记为零。
- MA-01/02/03/04/07 复现并修复派发前额度不足误记未知、超时后父级继续派发、冲突来源相互覆盖、数值错配指标和无效报告可经产物回读等问题。自定义金额上限须有可信的派发前报价。发布时自动补齐的默认额度仅用于任务分配。存量会话没有证据准入记录时必须重新检索。
- MEM-02 提取窗口从 2,000 扩至 8,000，冲突候选最多 10 条。MEM-05 采用 30 天半衰期，按所有者分区治理 100 条活跃上限与 180 天未用低显著性记忆，软归档保留原行。MEM-06 的审核角色与验证步骤见 [验证记录](../docs/reviews/memory-reviewer-verification.md)。
- TOOL-02 按工作区、版本及冻结哈希缓存已验证的工具定义，通过批量加载修订替代逐个重复查库。PLAT-02 的限流退避受尝试次数与等待时间限制。RT-08 将运行包拆出 graph、domain_hooks、context、summary、streaming，保留 28 个旧导入入口。离线摘要实验适配器移至 scripts，合成旧检查点可恢复。
- PLAT-07 在 0094 增加按工作区汇总的 UTC 小时表。启用方式见 [部署与回滚](../docs/deployment/run-metrics-hourly.md)。已覆盖小时的执行计划不扫描 Run 明细，缺失、未闭合及失效小时回查原始数据。写入触发器有额外成本，精确分位数仍需排序样本，未做百万行压测。
- 前端支持同轮批量决策、双签待决状态、重评轮询与并行进度事件。刷新页面后投票资格由服务端重新判断。9 组 Web 回归、TypeScript 编译检查、隔离 Chrome 的 17 项断言通过。浏览器使用合成接口响应。
- 阿里云追加 1 笔合成判定，蓝色标记问题的语义和证据得分均为 1.0，实际仅派发一次。新增 289 输入、76 输出，价格快照估算 ¥0.001186。累计 7 笔已结算，8,868 输入、295 输出，估算 ¥0.020096。账本保守上限 ¥0.10，未动用剩余额度。合成探针只能说明调用、记账与回读链路可用。
- 分批集成中两个进程内评测用例遇到评分注册表版本不同步。统一依赖后在新进程运行 `python -m scripts.run_p0_pg_integrations --hardening`，隔离 PostgreSQL 16 完成 0094 → 0084 → 0094 往返，扩展前的 321 项通过，无跳过，退出码 0。没有迁移工作区数据库。


### 最终验收

69 项均已逐项核对，其中 P0 23 项、P1 34 项、P2 12 项。先验证 CE-01、CE-02、TOOL-04 和 EVAL-07，再分模块并行实现，其间串行处理数据库迁移、运行图和计费接口的合并。9 个子代理均使用 `gpt-6.3-astra`。

| 检查 | 结果与范围 |
|---|---|
| `python -m pytest -q -rs -o addopts= --tb=short tests/unit` | 5,819 项通过，7 项跳过，11 条警告，退出码 0。3 项数据库用例已在下方套件补验。另 4 项 Office 与 OCR 依赖用例已在隔离环境通过。 |
| `python -m scripts.run_p0_pg_integrations --hardening` | 417 项通过，0 跳过，54 条警告，退出码 0。包含检查点持久化、审批恢复、发布门禁、交互环境和历史重评。使用本地临时数据库和合成数据。M7-H 的 30 条 HOLDOUT 属于该临时夹具，仅记录一次模拟暴露。 |
| PostgreSQL 16、Redis 7 和 Qdrant 1.13.6 的独立 Docker 套件 | 18 项通过，退出码 0。验证 RLS 启用后继续升级到 0094 的 API、Worker 和聚合表隔离，以及配额、检索过滤与回收保护。 |
| MEM-05 定时归档 | 9 项单测加 1 项 PostgreSQL 与 Redis 联测通过。共享与私有记忆分页轮转，近期使用的记忆和其他工作区不受影响。 |
| 静态检查 | 391 个变动 Python 文件的 Ruff 检查和格式校验通过，锁文件校验通过。 |
| Web | `node scripts/test_web_regressions.cjs` 的 9 组检查与 TypeScript 类型检查通过。用 `node --test apps/web/isolated-ui.test.cjs` 对接隔离 Chrome。 |

同一用例可能出现在多组检查中，表内数字不累加。警告包含 Alembic 配置和 Starlette 依赖弃用提示，以及既有同步用例的 asyncio 标记，未修改无关的测试框架配置。

额外修正了 M4-D 取消回放断言和 M7-H 权限夹具。取消后事务提交唯一的 `run.failed`，测试同时检查状态、失败码和事件日志完整性。基准测试按种子组织所有者的真实角色映射获得发布门禁权限，生产授权规则保持不变。第一次扩展检查 79 项通过、4 项失败，修复后加上数据库依赖单测共 96 项通过，已纳入 417 项合并套件。

生产控制项默认保持关闭。MEM-05 定时治理需要在 Beat 与 Worker 同时配置 `AGENTHUB_MEMORY_GOVERNANCE_WORKSPACES`，每 15 分钟扫描一批，每批默认 50 个所有者分区。工作区限流、RLS、小时预聚合、解析扩展与检索策略须按各自部署条件启用。本轮没有发布到运行环境，没有在现有数据库执行迁移，没有调用真实审批 Webhook 或部署受管 stdio 主机。

## 第二轮独立深度审查（2026-12-21）

以 `fb92c637` 为基线，9 个 `gpt-6.3-astra` 子代理独立复核，代码和测试截至 `eba0906e`。按编号核对 69 项，其中 P0 23 项、P1 34 项、P2 12 项。各项生产入口、用例、结果与限制见[逐项审查表](../docs/reviews/CONTEXT_MEMORY_INDEPENDENT_AUDIT_20261221.md)。

- CE-01、CE-02 及 TOOL-04 复核了工具产物引用、并行返回的预算竞争和超窗重试。阿里云两轮调用成功按片回读隐藏值，超窗错误使用故障注入。
- EVAL-07 增加 8 个冻结定义漂移回归场景，覆盖创建运行和入队后执行两个阶段。补齐 Windows 计时器提前唤醒、重复试验证据及跨币种费用检查。EVAL-03 新增可逆迁移 `0095_online_policy_publication`，历史发布时间只能用创建时间回填。
- 修复后台记忆语义召回、评测的只读记忆访问、研究角色权限和检查点恢复、MCP 单次发送、审批等待超时、稀疏检索身份、租户角色与日志脱敏等问题。本地 BGE-M3 验证 113 条合成记忆，6 个查询均命中前二，仍有 3 个未排第一。
- 最终全量单测 5,950 项通过，默认环境跳过的 7 项均在对应隔离环境补验通过。隔离 PostgreSQL 加固套件 454 项，扩展评测 37 项，服务集成 25 项，归档 10 项，Office 与 OCR 专项 31 项均通过。Web 9 组、TypeScript、隔离 Chrome、Ruff 与锁文件检查通过。各组不累加。
- 阿里云本轮 8 次合成请求估算 0.019454 元。两轮账本合计 15 次，估算 0.039550 元，低于用户授权的 50 元。未操作真实留出集、业务库迁移或线上部署。MCP 限流为单事件循环范围，外部写入是否完成仍需以可验证回执为准。

## 第三轮生产链路验证（2026-12-21）

基线 `e9f815f4`，代码与测试截至 `6583664d`。9 个 `gpt-6.3-astra` 子代理与主审按原编号复核 69 项。见[逐项证据、复跑命令及未覆盖边界](../docs/reviews/CONTEXT_MEMORY_PRODUCTION_VERIFICATION_20261221.md)和[智能体评测研究](../docs/reviews/AGENT_EVALUATION_RESEARCH_20261221.md)。

- TOOL-06 增加[可选 Redis 滚动限流](../docs/deployment/mcp-rate-limit.md)。三进程 120 次同窗尝试放行 4 次，停机 6 次拒绝且未触达端点。未启用时保留原默认配置。
- RT、MA 与 EVAL 验证失租接管、迟到回包、队列丢失、自然重投与未知费用。修复旧执行者覆盖终态、批次饥饿和不完整试次误放行。严格答案量表可由新实验选择。
- PG 加固 458 项、压测与故障恢复 64 项、服务集成 29 项、评测与归档补测 47 项通过。单测 5,977 通过，9 项跳过均在专项补跑。Web、TypeScript、双语 OCR、Ruff 和锁文件检查通过。测试组有重叠。
- 阿里云新增 16 次合成请求，估算 0.019372 元，三轮累计 0.058922 元。未修改线上环境。迁移 `0096_metrics_update_guard` 仅在一次性数据库执行，百万行单租户试验不代表生产并发。

## 2026-12-21 第四轮恢复与评测验收

[逐项验收与复跑](../docs/reviews/CONTEXT_MEMORY_RECOVERY_AND_EVALUATION_20261221.md)覆盖本清单 69 个编号，记录 Celery 默认可见性、自然失租、Redis 主从故障、本机跨内核产物交接、百万行并发、业务账本重评、审批动作归因和交互评分。实际双机和线上迁移均未执行。上线前核对 [0097 维护窗](../docs/deployment/evaluation-origin-index.md)、[Worker 权限](../docs/deployment/workspace-rls.md)和[Redis 切换条件](../docs/deployment/mcp-rate-limit.md)。

[最新研究与对照](../docs/reviews/AGENT_EVALUATION_FOLLOWUP_20261221.md)给出未采纳的量表调整、检索污染实验和下轮独立确认设计。使用合成 DEV 与校准夹具，不消耗真实业务留出。
