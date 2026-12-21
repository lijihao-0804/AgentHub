# 上下文与记忆加固第二轮独立审查

后续进展见[第三轮生产链路验证](CONTEXT_MEMORY_PRODUCTION_VERIFICATION_20261221.md)。下文保留第二轮时点的证据和限制。跨进程 MCP 限流、故障恢复、裁判和统计门禁已有新结果。

审查日期为 2026-12-21。审查基线是 `fb92c637cf49936397493c2bcc485f9b274f162b`，范围为 [加固清单](../../plan/CONTEXT_AND_MEMORY_HARDENING_TODO.md) 中的 69 项。9 个 `gpt-6.3-astra` 子代理按模块独立核查。本轮代码和测试截至 `eba0906e`。主审另查 API、Worker、发布快照、评测执行与跨模块组合。高风险路径优先，交叉改动由主审合并验证。

## 影响范围

- 发布和运行入口统一使用当前应用的设置。API 和评测使用同一套本地语义开关、分词器和产物目录。评测读取私有记忆时不会更新使用时间，也不会触发后台提取或线上评分。
- 创建 Run 和 Worker 派发前复查冻结变体、评测清单、执行策略和预算。留出集在记录暴露前另查数据集状态和哈希。拒绝创建时不会消耗留出集暴露额度。测试仅使用临时数据库中的合成样本。
- 审批等待超过运行时限后，周期任务负责关闭可确定的待审项。已认领和结果不明的外部动作保留给人工核对。对账延迟仍取决于调度、积压和锁竞争。
- 线上评分策略通过迁移 `0095_online_policy_publication` 记录首次发布时间。历史已发布策略只能用创建时间回填。新版本上线前由部署流程执行迁移，本轮只在临时数据库验证。
- `AGENTHUB_MCP_CONNECTION_QPS` 默认关闭。启用后按事件循环、工作区和连接计数，覆盖执行、重试及回执读取。跨进程限流需单独治理。多进程工具回读需要共享产物目录。

## 阿里云合成实测

只读取已有工作区中启用的提供商配置。通过项目模型网关使用 `deepseek-v4.1-flash-1214`，发送虚构任务和记忆，合成工具产物写入隔离目录。未上传业务内容，未触发真实审批或外部写操作。

| 场景 | 观察结果 |
|---|---|
| 大工具结果与缓存 | 首次请求返回 `read_artifact` 调用，按模式读回隐藏标记，第二次回答逐字匹配。两次静态前缀相同，输入分别为 2,906 和 3,094 token，其中缓存 2,432 和 2,880。单次观察无法推断长期命中率。 |
| 私有记忆冲突 | 在 10 条旧记忆中找对被新语言偏好替代的一条，保留了新输入的原文证据。一次性算术问题提取 0 条。此项覆盖请求构造、预算准入、网关和响应解析。 |
| 交互评分与模拟器 | 故意没有追问缺失信息，评分器两次均判 `FAIL`。旧探针未带新要求的 DEV 分区标识，在模拟器派发前退出。补齐合成 DEV 标识后，模拟器正确给出测试订单号。失败前已计费的请求纳入总额。 |
| 语义与依据评分 | 合成答案与来源一致，两项均获 1.0 分，费用回执为 `PRICED`。这是正例联通验证，不能证明评分器整体准确性。 |

按仓库冻结价表保守估算，每百万输入和输出 token 分别为 2 元和 8 元。第二轮 8 次请求，输入 8,411、输出 329，增量 0.019454 元。两轮共 15 次已结算，输入 17,279、输出 624，累计 0.039550 元。本地共用账本的保护上限为 0.10 元，用户授权总额为 50 元。实际费用以云端账单为准。

## 验证与复现

在仓库根目录运行下列命令。Python 使用本项目虚拟环境。数据库套件自行创建并销毁本地 PostgreSQL 16 容器，包含 Alembic 升级、回退至 0084、再次升至 0095 和检查点初始化。各组测试有交集，不能把通过数相加。

| 范围 | 结果 |
|---|---|
| `python -m pytest -q -rs -o addopts= --tb=short tests/unit` | 5,950 项通过，7 项跳过，11 条警告，退出码 0。3 项在 PostgreSQL 套件补验，4 项在隔离的 Office 与英文 OCR 环境补验，均通过。 |
| `python -m scripts.run_p0_pg_integrations --hardening` | 454 项通过，0 跳过，57 条警告，退出码 0。 |
| 其余 14 个 `tests/integration/test_eval_*.py` 模块 | 同一临时数据库脚本单独选取未列入上述套件的评测模块，37 项通过。包含发布激活拒绝、策略绑定、证据采集和留出集限额。 |
| `test_workspace_rls.py`、`test_plat04_quota.py`、`test_rag01_qdrant.py`、`test_rag05_gc_postgres.py` | 在隔离 PostgreSQL、Redis 7 和 Qdrant 1.13.6 上通过 25 项。验证租户隔离、配额、索引、过滤和回收保护。 |
| `test_idle_memory_archival.py`、`test_memory_governance_beat.py` | 隔离 PostgreSQL 与 Redis 联测及单测合计 10 项通过。 |
| `test_rag06_parsing.py`、`test_rag_second_review.py` | 独立解析环境 31 项通过。使用 Office 测试依赖、Tesseract 英文语言包与真实解析子进程。 |
| `test_multilingual_local_ranking` | 通过 `AGENTHUB_AUDIT_BGE` 指定已有 BGE-M3 目录，并将 `HF_HUB_OFFLINE`、`TRANSFORMERS_OFFLINE` 设为 1。六问均进入前二，详见 MEM-04。 |
| `node scripts/test_web_regressions.cjs`、TypeScript `--noEmit`、`node --test apps/web/isolated-ui.test.cjs` | 9 组回归、类型检查和隔离 Chrome 界面测试通过。界面使用离线响应，覆盖审批、多子任务进度与评分状态。 |
| 变更检查 | 111 个变动 Python 文件的 Ruff 检查与格式校验、`uv lock --check`、Git 差异检查通过。锁文件仅更新直接依赖声明，解析版本保持不变。 |

### 发现问题的过程

- 在隔离 PostgreSQL 中修改已冻结变体、预算、清单和用途。最初 6 个场景均未被拒绝。修复后增加单改 Run 预算与清空执行策略两例，8 个场景全部拒绝。Windows 的计时器还可能提前唤醒，现以原始单调截止时间复查，100 毫秒覆盖准备阶段的测试和四次驱动中断测试分别保留。
- 应用设置测试首次 8 项失败，覆盖四种本地语义配置及创建、编辑、预检、发布四条路径。修复后加入两个评测模型加载测试，装配相关组合共 35 项通过。受控场景使用隔离业务夹具，保留 `controlled` 来源标识。
- 首次全量单测有两处旧夹具漏掉构造器或冻结清单身份。保留历史评测器版本冲突和模型出口断言，并增测清单变化必须返回 HTTP 409。解析器首次尝试只扩展父进程模块路径，子进程按设计清理后无法加载 OCR，改用独立测试环境解决。
- 未在现有数据库部署迁移、改写历史快照、重建线上索引或启用定时任务。外部写入、Webhook 和真实历史留出数据未使用。未验证生产规模并发吞吐、线上计费账单与多主机切换。

## 逐项审查记录

表内优先级取自原清单。测试名可以在仓库中直接检索，模拟网关与真实调用在验证说明中分开标注。

### 上下文工程

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| CE-01 | P0 · 工具结果按片回读 | packages/agent_runtime/graph/tool_artifacts.py 的 RunToolArtifacts.stage、read → context_budget.py 的 _project_json_value | `test_scoped_pointer_survives_parallel_admission` 四组通过，`test_sdk_warehouse_checkpoint_resume_and_readback` 通过 | 当前 art- 引用裁剪时完整保留或整体省略，跨进程仍需共享 blob_root |
| CE-02 | P0 · 超窗压缩和重试 | packages/agent_runtime/runtime_graph_inference.py 的 model、_emergency_admission → context_budget.py 的 ModelFamilyTokenEstimator.for_model | `test_context_overflow_retry_is_bounded_to_one_attempt`、`test_stream_visible_text_marks_retry_unsafe` 通过 | 缺本地词表时仍为估算。上方实测记录了模型输入与缓存。超窗 400、重试和流式可见边界采用故障注入 |
| CE-03 | P1 · 长任务同步压缩 | packages/agent_runtime/runtime_graph_inference.py 的 _admit_with_handoff → context_budget.py 的 ContextBudgetPolicy._project_optional_items | `test_high_water_handoff_is_projected_from_verified_run_data`、`test_scoped_pointer_survives_parallel_admission` 通过 | 修复同组大答复耗尽预算导致整轮拒绝，压缩后仍按调用顺序配对，交接依赖工作笔记开关 |
| CE-04 | P1 · 工作笔记 | packages/agent_runtime/runtime_graph_preparation.py 的 prepare → working_state.py 的 propose、note_message | `test_published_graph_visible_request` 验证有检查点交付笔记、无检查点拒绝，`test_plan_is_atomic_at_read_checkpoint_and_does_not_enter_artifact_or_thread_history` 通过 | 使用内存检查点，未验证生产数据库恢复 |
| CE-05 | P2 · 延迟工具与前缀缓存 | packages/agent_runtime/deferred_tools.py 的 partition_catalog、search_catalog → runtime_graph_inference.py 的 model → runtime_projection.py 的 _aggregate_usage | `test_published_graph_visible_request` 两轮通过，25 个模拟 MCP 工具仅加载目标，缓存回执加权 200/400。`test_hidden_calls_cannot_dispatch_and_catalog_rotates_after_observation` 通过 | 工具目录用模拟 MCP 服务验证。真实模型前缀缓存见上表，未测生产命中率 |
| CE-06 | P1 · 模型窗口与预算分配 | packages/agent_runtime/publish.py 的 _resolved_runtime_config → context_budget.py 的 ContextBudgetPolicy._admit_normalized | `test_publish_reserves_planner_alongside_reader`、`test_fallback_restricts_profile_even_with_large_custom_tool_pool` 通过 | 修复外置发布漏算 plan_task 定义及协议开销，动态任务和搜索加载的工具仍须逐轮准入 |

### 工作记忆与长期记忆

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| MEM-01 | P0 · 工作记忆隔离 | packages/agent_runtime/runtime_graph_reads.py · read_execute | `test_plan_is_atomic_at_read_checkpoint_and_does_not_enter_artifact_or_thread_history` 通过 | 工作笔记随读节点检查点写入。未实测跨节点故障切换 |
| MEM-02 | P0 · 冲突识别窗口 | apps/worker/tasks/memories.py · _extract_owned_memories → _conflict_store | `test_worker_conflict_recall_local_only`、`test_extraction_context_window_exposes_ten_existing_private_memories` 通过 | 私有冲突候选接入本地语义开关，最多 10 条，输入仍截至 8000 字符 |
| MEM-03 | P1 · 记忆治理与快照 | packages/agent_runtime/runtime_graph_history.py · _memories → packages/memory/store.py · select、load | `test_postgres_relevance_owner_expiry_and_stale_digest` 单节点仅用 AGENTHUB_TEST_DATABASE_URL 在 PostgreSQL 16.15 通过 | 临时表实测所有者、条件、有效期、正常回放和正文变更旧摘要拒绝。旧 ID 快照仍无摘要保护 |
| MEM-04 | P1 · 混合召回 | apps/agent_run_composition.py · build_agent_run_service → packages/memory/store.py · select | `test_multilingual_local_ranking` 离线 BGE-M3 5617a9f6，113 条合成记忆，跨语/同义/词面各 2 问。语义命中由每问 113 降至 1～3，高显著性干扰下首位 0/6→3/6，前二 6/6，等显著性同结果，纯词面前八 2/6 | 资格过滤后按中位数与峰值相对筛选，命中加分有界，平坦多项退回词面。两条跨语及一条同义仍被词面干扰压至第 2，样本小不可外推 |
| MEM-05 | P1 · 衰减和归档 | apps/worker/tasks/memory_governance.py · govern_page → packages/memory/store.py · _govern_active_memories | `test_expired_popular_row_cannot_evict_live_memory`、`test_postgres_relevance_owner_expiry_and_stale_digest` 通过 | 过期高显著性项优先归档，隔离 PostgreSQL 与 Redis 另验共享和私有分页轮转。未连接线上 Beat |
| MEM-06 | P1 · 共享约束与审查 | apps/api/routes/agents.py · list_agent_memories → packages/memory/service.py · list_for_agent | `test_reviewer_scope_visibility_redaction_and_filters`、`test_manual_governance_round_trip_and_constraint_priority` 通过 | ASGI 与 SQLite 验证私有隔离、共享只读和脱敏。冲突判断为启发式，未验网页 |
| MEM-07 | P1 · 历史定位与回读 | packages/agent_runtime/memory_tools.py · thread_history_search_definition → packages/agent_runtime/runtime_graph_history.py · _search_thread_history | `test_window_and_scoped_hybrid`、`test_handoff_and_reauthorization` 通过 | 轮次区间及产物引用需授权，单次最多 5 轮 |
| MEM-08 | P2 · 独立提取模型 | apps/worker/tasks/memories.py · _extract_owned_memories | `test_removed_extractor_cannot_redirect_cost_to_main` 修复前失败，修复后通过。`test_private_replay_checks_evidence_without_charging` 通过 | 核对默认与显式路由版本，拒绝缺失证据的私有重放。实测提取及冲突引用，Worker 重放与费用分账用模拟回执验证 |

### 多智能体编排

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| MA-01 | P0 · 用量与计费 | packages/agent_runtime/research_runtime.py `_WorkerAttempt.reserve_attempt/complete` | `test_replayed_reservation_requires_reconciliation`、`test_ambiguous_gateway_reply_cannot_be_masked` 通过 | 账本重放冲突和不明网关响应转 UNKNOWN_OUTCOME，无法核价不报零。网关自身仍按策略重试 |
| MA-02 | P0 · 父任务证据登记 | packages/agent_runtime/research_runtime.py `execute_research_subagents/_register_evidence` | `test_foreign_snapshot_cannot_validate_worker_report`、`test_shared_read_checkpoint_carries_each_consumers_evidence` 通过 | 校验绑定快照与行引用配对，排除冲突片段，共享读取按消费任务保存证据 |
| MA-03 | P0 · 子任务上下文准入 | packages/agent_runtime/research_subagents.py `_task_envelope`、`ResearchSubagentOrchestrator.execute` 内 `generate` | `test_final_summary_admission_envelope_and_evidence`、`test_followup_reapplies_tool_v1_evidence_cap` 通过 | 首轮、追问、末轮均经准入。传递冻结配置和任务显式约束，不自动提取父对话隐含约束 |
| MA-04 | P1 · 会话追问 | packages/agent_runtime/research_subagents.py `ResearchSubagentOrchestrator.execute`、packages/agent_runtime/research_checkpoint.py `ResearchCheckpoint.completed_followup` | `test_completed_followup_survives_expired_session_without_renewing_it` 通过 | 同一绑定的已完成追问可恢复，不续期过期会话。新追问仍检查 Run、角色和 TTL |
| MA-05 | P1 · 角色最小权限 | packages/agent_runtime/runtime_graph_preparation.py `prepare`、runtime_graph_reads.py `read_execute` → runtime_domains.py `ResearchPolicy.register` → research_subagents.py `build_research_subagent_templates` | `test_frozen_default_role_context`、`test_deferred_role_context_rotates_with_visible_reads`、`test_explicit_template_context_keeps_its_deferred_binding` 通过 | 默认枚举与执行共用工具权限过滤，首轮及搜索后仅展示可用角色，无匹配时移除委派入口。显式模板可使用精确绑定的延迟工具 |
| MA-06 | P1 · 按角色分配模型 | packages/agent_runtime/publish.py `AgentPublishService._resolve_draft_spec` → packages/agent_runtime/frozen.py `parse_frozen_agent_spec` → packages/agent_runtime/research_runtime.py `_generate` | `test_worker_plan_gateway_policy_and_receipt` 通过，核读冻结模型链及上下文策略 | 已配置时使用独立 Worker 模型并记录档案 ID，未配置继承父模型。离线假提供方验证 |
| MA-07 | P1 · 结构化结果与产物 | packages/agent_runtime/research_sessions.py `ResearchEvidence.observe/validate_report`、packages/agent_runtime/research_runtime.py `execute_research_subagents` 内 `_stage_output` | `test_nested_locator_cannot_supply_a_second_evidence_record`、`test_raw_worker_slice` 通过 | 阻止嵌套定位元数据冒充证据，拒绝保存无效报告正文。指标与引用校验不保证自然语言结论蕴含 |
| MA-08 | P2 · 子任务检查点 | packages/agent_runtime/research_checkpoint.py `ResearchCheckpoint.prepare/save/restore` | 隔离 PostgreSQL `test_paid_terminal_child_reentry` 两例、`test_only_completed_sibling_restored_with_its_receipts`、`test_rejected_quote_leaves_no_attempt_and_exact_cap_can_replay` 通过 | 保存已付费失败与不明终态，恢复回执去重，检查租约更新行数。提交前崩溃仍依赖外部幂等或账本 |
| MA-09 | P2 · 进度与取消 | packages/agent_runtime/research_progress.py `watch_parent/progress_sink`、packages/agent_runtime/subagent_contract.py `SubagentManager.cancel_all` | `test_cancel_wakeup_reads_committed_state_and_releases_subscription`、`test_cancellation_between_model_and_read_never_dispatches`、`test_cancel_before_task_entry_releases_allocation` 通过 | 补工具派发前取消检查和任务未启动时额度释放。模拟唤醒，未接真实 Redis 或前端 |
| MA-10 | P2 · 可配置模板 | packages/agent_runtime/runtime_domains.py `ResearchPolicy.register` → packages/agent_runtime/research_subagents.py `ResearchSubagentOrchestrator.execute` | `test_opted_in_defaults_reject_single_goal_and_allow_followup`、`test_simple_tasks_stay_local_parallel_tasks_get_only_their_declared_tools`、`test_legacy_unconfigured_dispatch_keeps_single_task_compatibility` 通过 | 显式启用默认科研角色和自定义模板均拦截单目标新建，允许同角色追问。未配置不新增入口，旧版 paper_comparison_v2 保留单任务兼容，Support 禁用。按规范化文本判重，未判定语义等价 |

### 评测与治理

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| EVAL-01 | P0 · 交互语义评分 | apps/worker/tasks/evaluation.py · _build_driver → packages/evaluation/interactive_driver.py · InteractiveScenarioDriver.prepare → interactive_layer2.py · evaluate_slot | `test_frozen_dispatch_and_trusted_replay`、`test_separate_frozen_price_and_unknown_recovery` 通过 | 冻结定价独立合账，未决调用不重放。有限额但缺少预留时跳过，真实澄清反例见上表 |
| EVAL-02 | P1 · 动态用户模拟 | packages/evaluation/interactive_driver.py · InteractiveScenarioDriver.prepare → dynamic_simulator.py · prepare_simulator、DynamicUserSimulator.respond | `test_simulator_gates`、`test_dynamic_driver_with_fenced_ops_episode` 通过 | 增加 DEV 分区复核。固定种子写入模拟提示，不能保证供应商采样可复现 |
| EVAL-03 | P1 · 在线采样 | packages/evaluation/online/service.py OnlineEvaluationService.create_policy、publish_policy → apps/worker/tasks/evaluation_scoring.py observe_terminal_run → packages/evaluation/online/terminal.py observe | 隔离 PG16 的 `test_delayed_terminal_delivery_respects_first_publication` 修前多采 1 条，修后通过。0094→0095→0094→0095 回填、约束及数据保留验证通过 | 按首次 published_at 筛选，重复发布不改时间，无有效评分器禁止发布。旧已发布数据按 created_at 回填，历史真实发布时间不可恢复。派发仍为尽力而为 |
| EVAL-04 | P1 · 运维和分析沙箱 | packages/evaluation/execution/router.py · EvaluationDriverRouter.prepare → environments/registry.py · EnvironmentRegistry.create → InteractiveScenarioDriver.prepare | `test_ops_isolation_and_audit`、`test_read_only_warehouse`、`test_dynamic_driver_with_fenced_ops_episode` 通过 | 新沙箱显式拒绝非 DEV。按持久化工具轨迹投影状态，未验证外部服务或数仓 |
| EVAL-05 | P1 · 金标准校准与漂移 | packages/evaluation/scoring/service.py EvaluationProfileService.publish、require_calibrated_scorers → packages/evaluation/experiments.py ExperimentService._admit_profile、apps/worker/tasks/judge_calibration.py recheck | `test_gold_lifecycle`、`test_drift_blocks_ready_experiment_and_queued_rescore`、`test_crash_after_reservation_fences_redelivery` 通过 | 二分类漂移需显式配置 AGENTHUB_JUDGE_DRIFT_BINDINGS。v2 依赖离线复核，过期阻断准入 |
| EVAL-06 | P2 · 模块职责边界 | packages/evaluation/governance/approval.py EvaluationApprovalActorProvider.context_for、packages/evaluation/statistics/methods.py holm_adjust | `test_operational_paths_share_single_owners`、`test_previous_exports_share_implementations` 通过 | 保留兼容导出，未删除旧入口 |
| EVAL-07 | P0 · 并发、超时与预算 | packages/evaluation/runner.py · ExperimentRunner.execute、_validate_execution_plan、cancel、reconcile_experiment_runs → scenario_runner.py · ScenarioEvaluationDriver.prepare、packages/evaluation/experiments.py · verify_ready_bindings | `test_no_exposure_for_changed_binding`、`test_worker_rechecks_stored_experiment_after_queueing`、`test_timeout_interrupts_driver`、`test_worker_rechecks_dataset_before_dispatch`、`test_cancel_after_crash_requeue_reconciles_inflight` 通过 | 入队前及派发前复核冻结定义。修复重排后取消遗留、首轮误判、跨币种累计和重复试验证据丢失。提前唤醒时复查原始单调截止时间 |
| EVAL-08 | P0 · 评分器可用性 | packages/evaluation/scoring/judge_v2.py score_profile_judge、historical_judge_observation → packages/evaluation/scoring/case_profile.py evaluate_profile_case | `test_builtin_templates_contain_only_executable_scorers`、`test_history_replays_without_calls_or_mutating_case`、`test_required_calibration_cannot_transfer_across_judge_or_threshold` 通过 | v2 复用冻结判定，默认模板无占位项。历史 v1、人工和两两评分仍不可自动执行 |
| EVAL-09 | P1 · 模型裁判约束 | packages/evaluation/judge.py AnswerQualityJudge.verdict_from_raw、judge_family_report、packages/evaluation/experiments.py ExperimentService.add_variant | `test_strict_judge_requires_explicit_boolean_vetoes`、`test_bare_reasoning_model_family`、`test_untrusted_fields_cannot_close_boundary_or_add_json_keys` 通过 | jv2 严格量表拒绝缺失或非布尔否决项，拒绝重复 JSON 键，补齐 o 系列短名。同家族仍按名称推断 |
| EVAL-10 | P1 · 多重比较与配对检验 | packages/evaluation/statistics_service.py EvaluationStatisticsService.compute、scoring_snapshot_statistics → packages/evaluation/release_gate.py EvaluationReleaseGateService._evaluate | `test_regate_rejects_invalid_or_substituted_trial`、`test_statistics_rejects_replaced_manifest_before_evaluation`、`test_holm_across_candidates_metrics_and_case_level_signs` 通过 | 校验评分清单、试次来源状态、用例键与质量值范围。精确检验及 Holm 结果作为辅助证据，不改变阈值规则 |
| EVAL-11 | P1 · 异步历史重评 | apps/api/routes/evaluation_v2.py execute_scoring_run → apps/worker/tasks/evaluation_scoring.py execute_scoring_run → packages/evaluation/history/service.py ScoringRunService.execute_rescore | `test_worker_rechecks_evidence_body_and_frozen_manifest`、`test_transport_failure_preserves_dispatch_and_reconciliation` 通过 | 复算证据哈希，核对冻结清单和源运行终态。隔离 PostgreSQL 验证重评，消息投递采用替身 |
| EVAL-12 | P2 · 离线模块隔离 | apps/worker/tasks/evaluation.py · _execute_experiment_run 等生产入口未引用五个旧模块 | 检索 apps、packages 无旧路径或 studies 导入。`test_eval_agent_full_loop_indeterminate_export_and_compare`、`test_budget_capability_curve_and_action_threshold`、`test_prompt_snapshot_and_sensitivity_summary` 通过 | 五模块位于 benchmarks/evaluation/studies，未发现需改动的生产依赖 |

### 工具与 MCP

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| TOOL-01 | P0 · MCP 会话复用 | packages/mcp/production.py production_mcp_adapter → packages/mcp/client.py McpClientAdapter._call_session | `test_sdk_reuses_handshake_session_and_sockets_without_key_leakage`、`test_dns_change_blocks_warm_socket_before_write` 通过 | 本机 HTTP 复用握手和连接，暖连接重验 DNS。凭证、上下文改变换池项，本轮未跑外部 TLS |
| TOOL-02 | P0 · 批量解析与缓存 | packages/agent_runtime/runtime_graph_reads.py _execute_published_read → packages/tools/runtime.py PublishedToolResolver.resolve | `test_cold_run_resolution_batches_and_keeps_legacy_policy_out_of_publication`、`test_list_definitions_batches_revisions_preserves_order_and_reuses_cache` 通过 | 修复传入快照或 Wiki 时逐条查库及嵌套字典污染缓存。冷启动批查一次，逐次校验版本哈希，严格发布与兼容执行隔离 |
| TOOL-03 | P0 · 写入幂等与对账 | packages/mcp/runtime.py McpToolExecutor.execute_write、McpActionExecutor.reconcile_remote → packages/mcp/receipts.py lookup_receipt | `test_single_write_then_only_a_bound_read`、`test_no_retry_or_leak_on_timeout` 通过 | 改用单次 SDK 类型化 RPC，避免自动多轮调用。幂等请求头和回执须显式绑定，无法确认仍为 UNKNOWN_OUTCOME |
| TOOL-04 | P0 · 流式限额与外置 | packages/mcp/client.py GuardedAsyncTransport.handle_async_request → packages/agent_runtime/graph/tool_artifacts.py RunToolArtifacts.stage、read | `test_http_sdk_limits_before_parsing`、`test_sdk_warehouse_checkpoint_resume_and_readback` 通过 | 发现接口独立验证字节上限，传输超限拒绝。图内外置须开启，验证本地检查点回读，未验证跨节点共享存储 |
| TOOL-05 | P1 · 签名与参数校验 | packages/mcp/runtime.py McpToolExecutor._outbound → packages/mcp/auth.py signed_headers、packages/approvals/contracts.py canonicalize_arguments | `test_wire_signature_auth_and_cleanup`、`test_sdk_roundtrip_and_one_shot_isolation`、`test_legacy_approval_schema_fails_closed_offline`、`test_legacy_local_definitions_keep_canonical_hash` 通过 | 凭证和授权逐次读取。审批旧 Schema 只在文档内解析，保留本地 definitions 和参数哈希，外部、缺失及无限递归引用校验失败。未迁移历史数据 |
| TOOL-06 | P1 · 单连接限流与熔断 | packages/core/config/settings.py Settings.mcp_connection_qps → packages/mcp/runtime.py McpToolExecutor._call → packages/mcp/production.py ConnectionGuard.enter、packages/mcp/receipts.py lookup_receipt | `test_env_qps_reaches_production_executor_and_local_http`、`test_rolling_qps_is_bounded_and_does_not_claim_probe`、`test_pre_dispatch_retry_consumes_qps`、`test_receipt_shares_rate_budget_and_preserves_uncertainty` 通过 | AGENTHUB_MCP_CONNECTION_QPS 默认 0 关闭，1–1000 按事件循环、工作区和连接滚动一秒计入调用尝试、重试及回执。超限拒绝，写不重试，回执受限保留未知。非跨进程配额，不含管理发现或握手 |
| TOOL-07 | P1 · 附件与进度 | packages/mcp/client.py _normalize_call_result → packages/mcp/responses.py decode_attachment、ProgressRelay.__call__ | `test_only_numeric_progress_reaches_callback`、`test_parallel_graph_progress_and_scoped_readback`、`test_attachments_round_trip_only_through_run_manifest` 通过 | 修复去掉自动发现后末尾进度被提前关闭。数值进度尽力交付，图片及嵌入资源要求产物存储，音频不支持 |
| TOOL-08 | P1 · 远端契约漂移 | apps/api/routes/mcp_connections.py diff_discovered_tools、sync_discovered_tools → packages/mcp/service.py McpConnectionService 同名方法 | `test_diff_and_atomic_revision_upgrade`、`test_batch_refuses_entire_selection`、`test_frozen_output_required_before_staging`、`test_execution_does_not_refresh_remote_schema` 通过 | 执行不再用实时列表覆盖冻结契约，成功结果缺少约定结构时拒绝入库。批量同步用模拟会话，未验证数据库并发锁 |
| TOOL-09 | P2 · 只读错误提示 | packages/mcp/runtime.py McpToolExecutor._attempt、execute_read → packages/mcp/responses.py business_hint | `test_hint_normalization_cannot_reconstruct_credential`、`test_read_hint_requires_explicit_opt_in_and_definite_error` 通过 | 修复清除零宽字符后重新拼出凭证。仅显式开启的确定性只读错误可见，模式脱敏无法保证识别任意编码 |

### 检索与知识库

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| RAG-01 | P0 · Qdrant 索引 | `apps/worker/tasks/knowledge.py · _index_claim` → `packages/knowledge/adapters/qdrant.py · QdrantVectorIndex.ensure_collection/_search` | 隔离 Qdrant 的 `test_keyword_indexes_and_title_lookup`、`test_snapshot_isolation_and_global_ranking` 通过 | 五个关键字索引在入库时补齐。分片限制单次请求，冻结检索仍需读取全部成员 |
| RAG-02 | P0 · 并行召回 | `packages/knowledge/retrieval.py · HybridKnowledgeRetriever.retrieve_with_trace`、`packages/tools/builtins/search_knowledge.py · search_knowledge` | `test_hybrid_dense_and_sparse_recall_runs_concurrently`、`test_snapshots_are_retrieved_with_bounded_parallelism_and_filters_forwarded`、`test_failed_sparse_branch_logs_stage_without_query` 通过 | 修复稀疏异常误标为稠密及异常日志泄露查询原文。并发上限按工具调用计算 |
| RAG-03 | P0 · 三级路由 | `packages/tools/builtins/search_knowledge.py · search_knowledge` → `packages/knowledge/evidence_set_retriever.py · EvidenceSetKnowledgeRetriever.retrieve_adaptive` | `test_one_concurrent_route_for_all_snapshots_and_refill`、`test_sibling_cleanup_precedes_return` 通过 | 冻结配置按需启用，路由与首轮并行。仅验证模拟网关，未调用提供商 |
| RAG-04 | P1 · 过滤与补齐 | `packages/tools/builtins/search_knowledge.py · _snapshot_queries/search_knowledge` → `packages/knowledge/retrieval.py · HybridKnowledgeRetriever._snapshot_scope/_load_chunks` | `test_filtered_search_retains_bounded_delivery_profile`、隔离 PostgreSQL 的 `test_pinned_title_filter_validates_unfiltered_membership` 通过 | 修复过滤补齐导致 Onyx 超限、紧凑投影丢失。按冻结哈希复核完整成员，回表再核对召回范围 |
| RAG-05 | P1 · 向量回收 | `apps/worker/tasks/vector_gc.py · gc_knowledge_vectors` → `packages/knowledge/vector_gc.py · collect_page` → `packages/knowledge/vector_gc_postgres.py · eligible_points` | 隔离 PostgreSQL 的 `test_references_recheck_and_races`、`test_gc_cannot_treat_rls_hidden_parents_as_orphans` 修复前失败、修复后通过 | 补认无连字符点位及已删库 UUID。行级安全可能隐藏父记录时保留孤儿，清理需能核验全局缺失的角色 |
| RAG-06 | P1 · Office 与 OCR | `apps/worker/tasks/knowledge.py · _process_knowledge_ingestion` → `packages/knowledge/parser.py · ProcessDocumentParser.parse` → `packages/knowledge/adapters/office.py · office_blocks`、`pdf_layout.py · layout_blocks` | `test_word_next_page_sections_obey_page_cap`、`test_real_office_writers_through_parser_child`、`test_two_columns_keep_reading_order_despite_interleaved_drawing` 通过。`test_real_english_ocr_in_child_on_mixed_native_and_scanned_pages` 通过 | 补计 Word 分节换页。隔离环境验证 Office 与英文 OCR，未测中文 OCR。流式排版只能估算页数下限 |
| RAG-07 | P1 · BM25 身份冻结 | `packages/agent_runtime/publish.py · AgentPublishService._resolve_draft_spec` → `packages/knowledge/sparse_profile.py · SparseProfile.from_settings`、`apps/worker/tasks/knowledge.py · _index_claim`、`packages/knowledge/composition.py · retrieval_model_identity_mismatches` | `test_worker_bm25_ingest_and_query_share_scoped_collection`、`test_latest_publication_and_pinned_tool_share_injected_sparse_settings`、`test_sparse_drift_rejected_before_database_or_inference`、`test_legacy_api_dense_does_not_imply_sparse_tokenizer` 离线通过 | 新知识绑定冻结独立稀疏模型、模式及生效的 k1、b、avgdl，漂移在查库前拒绝。修复非 BGE API 误判。旧快照不补写，无法追溯未记录参数。切换 BM25 仍需重建索引 |
| RAG-08 | P2 · 多跳与多快照排序 | `packages/knowledge/multihop_strategies.py · round_robin_rerank` → `packages/tools/builtins/search_knowledge.py · _merge_snapshots` | `test_shared_first_hit_does_not_cost_second_hop_its_turn`、`test_tier_three_preserves_hop_order_then_interleaves_snapshots` 通过 | 修复共享首条命中吞掉第二跳配额。保留每跳前三候选限制，跨快照按本地顺序轮询 |
| RAG-09 | P2 · 上下文改写 | `packages/agent_runtime/runtime_domains.py · ResearchPolicy.rewrite` → `packages/knowledge/contextual_rewrite.py · contextual_query` | `test_proposal_only_reads_admitted_user_history_and_hashes_actual_query`、`test_contextual_query_does_not_reuse_unrelated_demonstrative_clause` 通过 | 收窄英文 that 触发条件，避免关系从句带入无关历史。仅对最近三条已准入用户历史做启发式改写 |

### 运行时与审批

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| RT-01 | P0 · 只读工具并发 | packages/agent_runtime/runtime_graph.py · _AgentRunGraph.policy → runtime_graph_reads.py · _RuntimeGraphReadsMixin.read_execute | `test_read_batch_uses_slots_but_delivers_in_proposal_order`、`test_read_cancellation_joins_siblings_and_suppresses_waiting_calls` 通过 | max_parallel_reads 限制同轮并发，按提案顺序返回。未测外部服务吞吐 |
| RT-02 | P0 · 回执对账连接器 | apps/api/app.py · lifespan → apps/api/routes/approvals.py · get_approval_external_receipt、reconcile_approval | `test_configured_route_uses_pinned_get`、`test_negative_confirmation_requires_matching_proof` 通过 | HTTPS 与 MCP 按工作区显式装配。使用模拟传输，未访问真实账本 |
| RT-03 | P0 · 图节点与领域策略 | packages/agent_runtime/runtime_graph.py · _AgentRunGraph._invoke_nodes → packages/agent_runtime/runtime_domains.py · domain_policies | `test_duplicate_ids_rejected_before_execution_and_research_policy_injectable` 通过，核查节点注册 | 读执行、观察及领域策略已拆分，审批编排仍在主图 |
| RT-04 | P1 · 全局时限 | packages/agent_runtime/runtime_graph.py · _AgentRunGraph.invoke、tool_proposal、apps/worker/tasks/approvals.py · _reconcile_approval_runs → packages/approvals/reconciliation.py · ApprovalReconciliationService.reconcile_candidates | `test_beat_expires_wait_before_ttl_without_resume` 修前失败修后通过。`test_probe_crossing_deadline_does_not_queue_resume`、`test_wall_expiry_preserves_uncertain_action`、`test_wall_event_failure_rolls_back_and_next_beat_retries_only_state` 通过。隔离 PG 与单测共 80 项通过，Ruff 通过 | 按发布的 max_wall_seconds 关闭超时等待，原子写终态事件并清除恢复标记。已认领或未知动作保留并转人工核对。Beat 每 30 秒与失租共享批额，锁和积压可延迟。已批准未执行项仍受归档保护 |
| RT-05 | P1 · 检查点和事件归档 | apps/worker/tasks/run_retention.py · archive_run_history → archive_batch | `test_expired_terminal_lease_releases_archive_without_rewriting_result` 修前失败修后通过。`test_archive_rollback_thread_scope_and_redelivery` 通过 | 修复终态提交后崩溃遗留租约阻塞归档。按工作区显式启用，同库归档 |
| RT-06 | P1 · 审批通知与多人决策 | apps/api/routes/approvals.py · decide_approvals、packages/approvals/notifications.py · deliver_notifications、packages/approvals/reconciliation.py · ApprovalReconciliationService.reconcile_run | `test_wait_pointer_disagrees_with_checkpoint` 修前失败修后通过。`test_reconcile_ignores_probe_superseded_by_partial_resume`、`test_parallel_quorum_and_multiple_approved_writes`、`test_timeout_never_requeues` 通过 | 校验等待指针与中断绑定，拒绝错配并忽略过时探测。Webhook 未实发 |
| RT-07 | P1 · 失租恢复 | apps/worker/tasks/approvals.py · _reconcile_approval_runs → packages/approvals/reconciliation.py · ApprovalReconciliationService.reconcile_candidates | `test_expired_lease_preempts_older_runs_and_only_fences_once`、`test_concurrent_expiry_and_live_takeover_during_probe` 通过 | 失租扫描覆盖终态，保留已提交结果。租约 180 秒、Beat 30 秒，未测队列积压下的收敛时间 |
| RT-08 | P2 · 历史导入兼容 | packages/agent_runtime/graph/execution_lease.py · run_execution_lease、packages/agent_runtime/streaming/event_store.py · RunEventRecorder.arecord | `test_pre_move_checkpoint_revives_with_the_unmodified_production_allowlist`、`test_production_runtime_import_does_not_load_offline_adapter` 通过 | 兼容导入与合成旧检查点通过，未读取真实历史数据 |

### 模型网关、租户与可观测性

| 编号 | 优先级与范围 | 生产入口 | 验证依据 | 修复结果与边界 |
|---|---|---|---|---|
| PLAT-01 | P0 · 网关连接复用 | `packages/model_gateway/adapters/litellm/provider_http.py · guarded_sdk_client → GuardedProviderTransport.handle_async_request` | `test_sdk_attempt_cannot_send_twice` 修前失败、修后通过。`test_real_tls_reuse_across_sdk_clients_and_scope_isolation` 通过 | SDK 每次尝试仅允许一次物理发送，连接仍按事件循环复用。仅本地 TLS |
| PLAT-02 | P0 · 模型熔断与重试 | `packages/model_gateway/gateway.py · ModelGatewayService._generate_chain/_stream/health` | `test_late_success_cannot_steal_half_open_probe` 修前失败、修后通过。`test_retry_after_is_respected_before_the_next_attempt` 通过 | 绑定半开探测身份，旧请求不能结算其他探测。SQL 网关仅进程内共享熔断 |
| PLAT-03 | P0 · 追踪与指标 | `apps/api/observability.py · install_observability`、`packages/observability/instrumentation.py · task_started` | `test_waterfall_and_scrape`、`test_multiprocess_metrics_are_scoped` 通过 | 已核对开关、抓取鉴权及传播。模拟 OTLP 接收端，未验证生产采集器 |
| PLAT-04 | P1 · 配额隔离 | `apps/api/routes/product_control_plane.py · test_model_profile` → `packages/model_gateway/gateway.py · ModelGatewayService.health` | `test_profile_health_requires_paid_primary_and_obeys_open_circuit` 修前失败、修后通过。隔离 Redis `test_api_worker_handoff_one_rpm_and_one_model_ceiling` 通过 | 计费探测走主模型单次生成，拒绝预扣即停止。仍依赖可信成本上界 |
| PLAT-05 | P1 · 租户行级安全 | `packages/core/workspace_rls.py · enforce_database_role/_begin`、`apps/worker/workspace_rls.py · WorkerRoles.run`、`apps/worker/tasks/judge_calibration.py · run_checks` | PG16 `test_restrictive_policy_must_cover_workspace_login`、`test_configured_worker_tasks_use_verified_tenant`、`test_drift_batch_is_scoped_once_per_binding_and_fenced_on_redelivery` 修前失败、修后通过。核对 20 项任务签名 | 严查角色、谓词和会话作用域。通知与漂移均走租户角色。漂移整批验工作区、逐绑定隔离，A/B/A 首投模拟生成 6 次，重投新增 0 次。仅六项全局对账使用维护角色 |
| PLAT-06 | P1 · 日志和审计脱敏 | `packages/observability/safe.py · _safe_attributes`、`packages/control_plane/audit.py · append_audit → assert_safe_metadata` | `test_dynamic_trace_keys_cannot_leak_values`、`test_append_audit_omits_dynamic_keys_without_collisions_or_losing_safe_fields` 修前失败、修后通过。`test_tool_audit_argument_names_stay_values` 通过 | 递归丢弃含敏感值的动态键值对，审计拒绝显式密钥字段，保留工具参数名列表结构。模式识别无法覆盖任意明文 |
| PLAT-07 | P2 · 小时聚合 | `apps/worker/tasks/run_metrics_hourly.py · refresh_workspace` → `packages/observability/metrics.py · refresh_run_metrics/MetricsQueryService.summary` | 隔离 PG16 `test_stale_refresh_snapshot_cannot_publish_empty_hour` 修前失败、修后通过。`test_covered_hour_does_not_visit_run_rows_or_double_publish` 通过 | 刷新强制检查 READ COMMITTED，每批多一次 SHOW。0094 触发器写开销和精确分位排序仍在，未压测 |
