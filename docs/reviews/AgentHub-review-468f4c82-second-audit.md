# AgentHub 合并后第二轮独立审查

**38 项逐条复核完成**。30 个编号涉及本轮产品改动，8 个编号通过已有路径复测或补充测试确认。多项共用同一修复，按原审阅编号计数。覆盖 P1 共 20 项、P2 共 17 项、P3 共 1 项。

- 原始基线 `468f4c82`。第二轮从 [首轮验收](AgentHub-review-468f4c82-acceptance.md)后的 `c6077e71b8cc97614bf918ca64ca86f9f16f7125` 开始，产品提交截至 `133ab82220deec0d462ae89546d17f3e673f5500`。原本地审阅及探针保留在本机。
- 9 个并行子代理均使用 gpt-6.3-astra，分别核对审批、工具、评测、委派、历史与记忆、知识任务、网关、日志与问答、Web 与准入。主审覆盖 Worker 首次执行、状态交接、权限及跨模块持久化，使用本地临时 PostgreSQL 和合成数据复测。
- 这次需要优先关注的三条路径是**执行权失效后旧协程仍能覆盖状态、取消时遗漏评测结算、撤权后旧回答重新进入模型**。通过切换调用入口或交换事务提交顺序，复现了首轮用例未覆盖的情况。

## 关键复现与结果

| 复现条件 | 修复前观察 | 复测结果 |
|---|---|---|
| 运行中替换执行者，在审批切换、异常和进入等待三个位置继续旧协程 | 旧协程分别把新执行者的状态改为运行、待关注或等待审批 | 旧协程不更新新执行者的状态。补测租约刚好过期，也不能进入执行。 |
| 向等待任务交付错误的审批 ID，再用正确 ID 恢复 | 初次请求破坏等待指针 | 错误请求被拒，正确请求仍能继续。 |
| Worker 首次执行前取消、撤权或丢失 Wiki 绑定 | 前两者缺少可回放事件，后者仍能完成 | 同一消息重复投递也只有一个结束事件，绑定失效时模型调用为 0。 |
| 子任务结果不明，父级因超时跳过观察 | 可能写入成功，或清理掉对账所需的检查点 | 已提交的未决子任务和未决派发回执都参与终态判定。Run、FINISH 和事件状态一致。 |
| 评测取消先提交、监控先中断、结算先提交、过期后由协调器接管 | 前两种和过期协调可能遗漏结果或结算 | 可证明已完成的案例保留评分证据及原冻结费用。重复协调没有新增模型调用。 |
| 重用持有草稿的会话，另一会话先定稿 | 锁等待结束仍可能读取缓存草稿 | 新增变体、重复定稿、有未刷编辑三组都返回 409，已冻结内容未被改写。 |
| 旧版上下文与线程搜索命中含证据的历史回答 | 确定性历史以外的路径可能再次提交已撤权内容 | 失去权限或删除来源后，模型看不到整轮内容，原有历史查看入口保持兼容。 |
| 同名 MCP 读取已获批，当前成员没有内置知识库权限 | 两个别名都误报撤权 | 以发布修订确定来源，远程读取各一次，审计和评测不计作内置检索。 |
| 已安装的真实 SDK 接收缺少用量的模拟响应 | SDK 可能补出零用量，流式路径还可能把未知结果当成备用模型信号 | 账本保留预算直至收到可信账单。显式未知结果不会触发第二次发送。 |

## 逐项证据

“复测”表示该编号的核心行为无需再改。链接指向本轮主要提交和实际测试文件。同一问题可能同时由单元测试和集成测试覆盖。

### 运行、审批与工具

| 编号 | 结论与证据 | 本轮改动 | 用例 |
|---|---|---|---|
| R1 · P1 | 持有旧执行权的协程可在恢复后抢先认领，认领后撤权也会留下虚假未决。现在按 Run、执行者、有效租期和逻辑动作认领。只有本次许可确未消费时才记 `ACTION_NOT_DISPATCHED`，许可已消费时禁止推断。 | [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [集成](../../tests/integration/test_r8_approval_claim.py) · [单测](../../tests/unit/test_r8_approval_recovery.py) · [集成2](../../tests/integration/test_approval_resume_and_binding_safety.py) |
| R2 · P1 | 审批等待、开始恢复、失败收口均核对执行者。错误审批 ID 不再破坏活动等待。恢复时两次读取均检查策略节点、待写记录、已消费分支与同任务历史错误，合法多动作分批可继续。 | [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [集成](../../tests/integration/test_r8_run_boundaries.py) · [单测](../../tests/unit/test_r8_approval_recovery.py) · [集成2](../../tests/integration/test_review_approval_crash.py) |
| R3 · P1 | 写入成功后，仅未消费的动作分支可复用回执。进程真实退出后接续，单例累计一张工单。执行者、参数、回执、版本等证据冲突时停止。 | [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [集成](../../tests/integration/test_review_approval_crash.py) · [单测](../../tests/unit/test_review_completed_action_recovery.py) · [单测2](../../tests/unit/test_r8_approval_recovery.py) |
| R4 · P2 | 补上取消已提交、认领前进程死亡的时序。仅审批、动作时间戳和尝试次数共同证明未认领时归为取消，已认领且不明确时保留对账。 | [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [单测](../../tests/unit/test_r8_approval_recovery.py) · [集成](../../tests/integration/test_review_dispatch_authority.py) |
| R5 · P2 | 人工确认先于执行权过期时，恢复曾覆盖原原因。现在保留未执行结论，重复确认可收口为 `FAILED`，审计不重复，另有未决动作仍阻断。 | [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [集成](../../tests/integration/test_r8_approval_claim.py) · [集成2](../../tests/integration/test_r5_reconcile_replay_pg.py) |
| T1 · P1 | SQLite 静默忽略回执时不允许只提交论文。业务校验拒绝与提交后意外异常分开，后者保留未知。校验本地 ASGI、重复请求和审批路径。 | [3eb16c36](https://github.com/lijihao-0804/AgentHub/commit/3eb16c367d5f279186ccc00ec83295a800f2ff30) | [单测](../../tests/unit/test_r8_tools_boundaries.py) · [单测2](../../tests/unit/test_t1_literature_receipts.py) · [集成](../../tests/integration/test_enhancement3bc_mcp_write_approval.py) |
| T2 · P2 | 补齐连接解析阶段的总时限。查询超时记录 `NOT_DISPATCHED`，外部适配器调用为 0。 | [3eb16c36](https://github.com/lijihao-0804/AgentHub/commit/3eb16c367d5f279186ccc00ec83295a800f2ff30) | [单测](../../tests/unit/test_r8_tools_boundaries.py) · [单测2](../../tests/unit/test_mcp_review_t1_t2_dispatch.py) |
| T3 · P2 | 修复组合定义引用对象属性时，封闭原对象导致合法扩展被拒。覆盖局部引用、仅声明必填项、显式封闭限制与真实 READ。 | [3eb16c36](https://github.com/lijihao-0804/AgentHub/commit/3eb16c367d5f279186ccc00ec83295a800f2ff30) | [单测](../../tests/unit/test_r8_tools_boundaries.py) · [集成](../../tests/integration/test_review_tool_publication_pg.py) |
| T4 · P2 | 同名 MCP 的制品记录、审批权限、审计和评测证据按已发布修订与来源判断。两个别名在缺少内置知识权限时都能正常完成授权的远程读取，内置限制不变。 | [3eb16c36](https://github.com/lijihao-0804/AgentHub/commit/3eb16c367d5f279186ccc00ec83295a800f2ff30) · [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) · [133ab822](https://github.com/lijihao-0804/AgentHub/commit/133ab82220deec0d462ae89546d17f3e673f5500) | [集成](../../tests/integration/test_r8_alias_resume.py) · [单测](../../tests/unit/test_r8_tools_identity.py) · [单测2](../../tests/unit/test_t4_thread_history_binding.py) |
| T5 · P2 | 重复初始化时校验端点、工具修订哈希和可发布定义，缺项或漂移均不能当作成功。未改真实 MCP 目录。 | [3eb16c36](https://github.com/lijihao-0804/AgentHub/commit/3eb16c367d5f279186ccc00ec83295a800f2ff30) | [单测](../../tests/unit/test_r8_tools_boundaries.py) · [单测2](../../tests/unit/test_t5_bootstrap_literature.py) |

### 多智能体与评测

| 编号 | 结论与证据 | 本轮改动 | 用例 |
|---|---|---|---|
| M1 · P1 | 进度写入异常及父图跳过观察都曾掩盖未知委派。终态复核未决标记和已提交子检查点，保留需对账回执。确认完成后才清理。 | [06d537ef](https://github.com/lijihao-0804/AgentHub/commit/06d537ef01297fd49ae60bf41ebb2a782966dd57) · [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [集成](../../tests/integration/test_r8_multi_terminal_pg.py) · [集成2](../../tests/integration/test_research_lease_pg.py) · [单测](../../tests/unit/test_m1_research_dispatch_identity.py) |
| M2 · P1 | 复核父子读取次数与并发许可。超时后再次读取仍须重新申请额度，一次剩余与零剩余对照通过。 | 复测 | [单测](../../tests/unit/test_r8_multi_recovery.py) · [集成](../../tests/integration/test_review_read_budget_pg.py) · [单测2](../../tests/unit/test_m2_run_read_budget.py) |
| M3 · P2 | 生产处理器返回的 `TOOL_TIMEOUT` 也会清除对应共享等待项，后续请求可在余额内重试，模型派发结果不明时仍停止。 | [06d537ef](https://github.com/lijihao-0804/AgentHub/commit/06d537ef01297fd49ae60bf41ebb2a782966dd57) | [单测](../../tests/unit/test_r8_multi_recovery.py) · [集成](../../tests/integration/test_review_shared_read_recovery_pg.py) |
| M4 · P2 | 复测互补选择开启时的直调和双 Worker 执行。普通 MCP 读取可达，受限的内置嵌套选择继续受限。 | 复测 | [单测](../../tests/unit/test_m4_research_selector.py) · [集成](../../tests/integration/test_review_delegated_publication_pg.py) |
| M5 · P2 | 部分检查点恢复时，已落库的完整性错误也阻断尚未启动的兄弟任务。进度记录异常不能覆盖原错误，未知结果优先。 | [06d537ef](https://github.com/lijihao-0804/AgentHub/commit/06d537ef01297fd49ae60bf41ebb2a782966dd57) | [单测](../../tests/unit/test_r8_multi_recovery.py) · [单测2](../../tests/unit/test_m5_research_terminal_errors.py) |
| E1 · P1 | 取消协调重建结果前也验证实际构建。构建不符时拒绝结算成功，原始构建身份不变。 | [8e52ae97](https://github.com/lijihao-0804/AgentHub/commit/8e52ae97ba5c77177b2ae9b25cf8262bacd21bd5) | [集成](../../tests/integration/test_r8_eval_cancel.py) · [集成2](../../tests/integration/test_e1_worker_build_pg.py) |
| E2 · P1 | 复核成本币种、评估器版本和必选阈值。不可比维持 `INCONCLUSIVE`，独立安全失败仍优先。 | 复测 | [集成](../../tests/integration/test_e2_cost_gate.py) · [单测](../../tests/unit/test_e2_gate_comparability.py) |
| E3 · P1 | 修复过期协调、取消先提交、监控先中断三种遗漏。与成功先提交对照，已完成案例保留答案摘要、轨迹及冻结费用，取消后没有新增派发或重复扣费。 | [8e52ae97](https://github.com/lijihao-0804/AgentHub/commit/8e52ae97ba5c77177b2ae9b25cf8262bacd21bd5) | [集成](../../tests/integration/test_r8_eval_cancel.py) · [单测](../../tests/unit/test_r8_eval_active.py) · [集成2](../../tests/integration/test_e3_runtime_recovery_pg.py) |
| E4 · P1 | 正式实验的空绑定、固定版和已冻结的最新版本通过复核。另修复首次队列流式执行漏查 Wiki 发布完整性，缺失时停止于首次模型调用前。 | [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [集成](../../tests/integration/test_e4_wiki_variant_worker_pg.py) · [集成2](../../tests/integration/test_r8_run_boundaries.py) |
| E5 · P2 | 贯通声明和证据的导入、执行、评分及历史重放。v2 正反例得 1 和 0，旧 v1 保留原解释。 | 复测 | [集成](../../tests/integration/test_review_fact_check_pg.py) · [单测](../../tests/unit/test_review_fact_verification.py) |
| E6 · P3 | 重复的盲审查询参数原先能落回评分页，现按盲审处理。权限不足时不请求数据，盲审入口不读取运行分数。 | [43ad1427](https://github.com/lijihao-0804/AgentHub/commit/43ad14279cc06f5c19728819b5cbfeb4432228e6) | [Web](../../scripts/test_ae10_ui.cjs) · [Web2](../../apps/web/blind-review.test.cjs) |

### 上下文、记忆与知识库

| 编号 | 结论与证据 | 本轮改动 | 用例 |
|---|---|---|---|
| C1 · P1 | 拒绝残缺的冻结记忆、丢失的身份和推理阶段不一致的快照，避免重新选择或悄悄丢弃。空、单条和多条对照通过。 | [1d96a7b6](https://github.com/lijihao-0804/AgentHub/commit/1d96a7b6851669d2bf288f8aff31ffef839e2902) | [单测](../../tests/unit/test_r8_memory_boundaries.py) · [集成](../../tests/integration/test_c1_history_memory_pg.py) |
| C2 · P1 | 验证部署、工作区、供应商及输出预留共同限制辅助调用。拆题通过而选择超限时正确降级，引用和顺序仍然可核验。 | 复测 | [单测](../../tests/unit/test_r8_knowledge_selection.py) · [单测2](../../tests/unit/test_c2_auxiliary_input_limits.py) |
| C3 · P2 | 复核预算和实际网关共用的参数编码。中文、英文、嵌套、转义及临界窗口一致。估算不作账单依据。 | 复测 | [单测](../../tests/unit/test_c3_tool_argument_budget.py) |
| L1 · P1 | 旧上下文和线程搜索在重新送入模型前复查有据可查的历史回答。撤权、文档删除或证据无法验证时整轮排除。阻断错误响应夹带的未登记证据，普通对话、零命中及面向用户的历史查看保持兼容。 | [1d96a7b6](https://github.com/lijihao-0804/AgentHub/commit/1d96a7b6851669d2bf288f8aff31ffef839e2902) | [集成](../../tests/integration/test_r8_memory_history_pg.py) · [集成2](../../tests/integration/test_history_rag_pipeline_m3.py) · [单测](../../tests/unit/test_r8_memory_boundaries.py) |
| L2 · P1 | 修复合成密钥紧邻中文时漏检的问题，覆盖正文和原始证据、候选暂存与旧载荷恢复，合法记忆仍可保留。 | [1d96a7b6](https://github.com/lijihao-0804/AgentHub/commit/1d96a7b6851669d2bf288f8aff31ffef839e2902) | [单测](../../tests/unit/test_r8_memory_boundaries.py) · [集成](../../tests/integration/test_l2_private_memory_persistence.py) |
| K1 · P1 | 四类定位与 TXT 混排回归通过。历史复查同时核对原始文档块和引用位置，位置不符拒绝交付。 | [1d96a7b6](https://github.com/lijihao-0804/AgentHub/commit/1d96a7b6851669d2bf288f8aff31ffef839e2902) | [单测](../../tests/unit/test_k1_office_projection.py) · [单测2](../../tests/unit/test_r8_memory_boundaries.py) · [集成](../../tests/integration/test_history_rag_pipeline_m3.py) |
| K2 · P1 | 两个会话竞争时，取得行锁后重新读取实验状态。已缓存或有未刷编辑的草稿都不能越过定稿，冻结后的变体集合不变。 | [4fe9a520](https://github.com/lijihao-0804/AgentHub/commit/4fe9a5204be414638c70dc51ebaa92cfa56f5de2) | [集成](../../tests/integration/test_r8_knowledge_freeze.py) · [单测](../../tests/unit/test_r8_knowledge_freeze.py) · [集成2](../../tests/integration/test_k2_snapshot_transaction.py) |
| K3 · P1 | 锁等待期间租约可过期。现在取得锁后再复核执行权，旧 Worker 不能续租、推进、重试或标记失败。并发手动重试只入队一次。 | [4fe9a520](https://github.com/lijihao-0804/AgentHub/commit/4fe9a5204be414638c70dc51ebaa92cfa56f5de2) | [集成](../../tests/integration/test_r8_knowledge_lock_wait.py) · [集成2](../../tests/integration/test_review_knowledge_concurrency.py) |
| K4 · P2 | 保持按文档统一加锁的顺序。索引完成时不再把已删除或已退役的修订重新激活。 | [4fe9a520](https://github.com/lijihao-0804/AgentHub/commit/4fe9a5204be414638c70dc51ebaa92cfa56f5de2) | [单测](../../tests/unit/test_r8_knowledge_ingestion.py) · [集成](../../tests/integration/test_review_knowledge_concurrency.py) |
| K5 · P2 | 复核发布值和实际调用。相同预算下，按跳互补关闭和开启分别调用 1 次、2 次，未开放实验策略。 | 复测 | [单测](../../tests/unit/test_k5_published_per_hop.py) · [单测2](../../tests/unit/test_r8_knowledge_selection.py) |

### 网关、可观测性与租户

| 编号 | 结论与证据 | 本轮改动 | 用例 |
|---|---|---|---|
| G1 · P1 | 同一路由上局部超时也会误伤其他工作区，现按工作区与凭证隔离。明确的供应商不可用仍按路由处理。 | [1d0e11d3](https://github.com/lijihao-0804/AgentHub/commit/1d0e11d3f65fa85fe81143f0f2628e44481f7e0a) | [单测](../../tests/unit/test_r8_gateway_sdk.py) · [单测2](../../tests/unit/test_review_model_circuit.py) |
| G2 · P1 | ASGI 等待首帧或后续帧时，重复取消曾中断清理。现在完成退订再释放名额。撤权或取消导致队列任务提前结束时，重复投递也只有一个可回放终态。 | [43ad1427](https://github.com/lijihao-0804/AgentHub/commit/43ad14279cc06f5c19728819b5cbfeb4432228e6) · [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [单测](../../tests/unit/test_r8_web_stream.py) · [集成](../../tests/integration/test_review_sse_unstarted_pg.py) · [集成2](../../tests/integration/test_r8_run_boundaries.py) |
| G3 · P1 | Uvicorn 和 Celery 独立日志处理器接入安全格式器，路径、入参和原始异常正文不进入输出，保留状态、异常类别及关联标识。验证覆盖日志初始化信号。补测中文紧邻敏感值及数字尾段 UUID。仅规范工具 ID 字段保留原值，嵌套和自由文本仍脱敏。 | [9d02ac6b](https://github.com/lijihao-0804/AgentHub/commit/9d02ac6bde1c9267b2bd2c14715c2a7420e6b2b7) · [133ab822](https://github.com/lijihao-0804/AgentHub/commit/133ab82220deec0d462ae89546d17f3e673f5500) | [单测](../../tests/unit/test_r8_safety_g3_g6.py) · [单测2](../../tests/unit/test_g3_logging.py) · [单测3](../../tests/unit/test_observability_value_redaction.py) |
| G4 · P2 | 两个资源的同步、流式入口共用前置准入。补测排队时取消，未进入鉴权、数据库和入队，只读跟随保持独立。 | 复测 | [单测](../../tests/unit/test_r8_web_stream.py) · [单测2](../../tests/unit/test_review_run_admission_asgi.py) |
| G5 · P2 | 核对本地、首次 Worker 和审批恢复的偏好与当前成员权限。重复投递遇撤权时不能改写已有执行者的 Run，活动审批以当前指针为准。 | [7378c09e](https://github.com/lijihao-0804/AgentHub/commit/7378c09e0f8945a358cce85067a525d7ffea07e4) | [集成](../../tests/integration/test_review_research_profile_pg.py) · [集成2](../../tests/integration/test_r8_run_boundaries.py) |
| G6 · P2 | 补齐 Wiki 抽取、问答、冲突审查和配置解析的错误处理。验证限流及费用超限 429、未知 409、供应商失败 503、配置禁用 422，明确未知的结果禁止重试。 | [9d02ac6b](https://github.com/lijihao-0804/AgentHub/commit/9d02ac6bde1c9267b2bd2c14715c2a7420e6b2b7) | [单测](../../tests/unit/test_r8_safety_g3_g6.py) · [单测2](../../tests/unit/test_review_qa_quota_api.py) · [集成](../../tests/integration/test_wiki_worker.py) |
| G7 · P2 | 补修 SDK 合成用量、空工具名和缺失参数。同步和流式均按 HTTP 回执认定用量。未知费用保留预留直至有效账单，明确未知的派发不切换模型。 | [1d0e11d3](https://github.com/lijihao-0804/AgentHub/commit/1d0e11d3f65fa85fe81143f0f2628e44481f7e0a) | [单测](../../tests/unit/test_r8_gateway_sdk.py) · [单测2](../../tests/unit/test_r8_gateway_budget.py) · [集成](../../tests/integration/test_r8_gateway_ledger.py) · [集成2](../../tests/integration/test_review_stream_gateway_pg.py) |

## 验证范围与未覆盖场景

- **单元测试**　主审合并复测 717 项，最后的审计修复定向复测 117 项，其中 55 项来自前批未包含的文件。按文件去重合计 772 项通过，不累加各审查方向的重复用例。保留了能复现修复前故障的测试，包括中文紧邻敏感标记，以及修订 UUID 被误当成手机号的对照。
- **集成测试**　9 批隔离数据库测试分别通过 49、47、41、28、44、53、60、32、38 项。相同文件取最后一次运行，合计 50 个文件、320 项通过。包含本机进程退出、独立连接锁等待、实际审批入口、模型预算账本、ASGI 和历史回放。测试使用模拟模型和下游，不能推出真实供应商行为。
- **Web 与静态检查**　Web 原有 9 组和盲审专项 3 项通过。Ruff 与 Git 差异检查通过。仍可见第三方 SDK、Alembic 等依赖告警。没有跑全量 CI、长期任务、跨主机故障测试或大规模压测。
- **历史证据边界**　早期同步记录可能同时缺少 transcript 和证据登记。工具调用次数无法还原哪些内容确实进入了模型。此类旧数据保持兼容，无法追溯性地保证重新授权。原有历史查看权限未变。
- **外部调用边界**　审批派发许可与外部写入无法共用数据库事务。下游没有幂等或可查回执时，可能已发送的写操作继续人工对账。没有更改默认 MCP 写策略、凭据或真实目录。
- **Wiki 与模型费用**　已落库的未知结果禁止普通重试。Wiki 抽取若在供应商收到请求后、保存回执前退出，过期任务仍可能重复调用该修订。当前只保证复用已提交缓存。未配置工作区配额的普通超时沿用显式重试策略，缺失用量不凭空按零结算。
- **交付范围**　本轮没有新增数据库迁移。首次从原主线部署仍需先应用首轮 0099、0100，再运行同一构建的 API 与 Worker。未访问线上模型、消耗真实留出集、部署或更新主分支。检索相关记录见 [RAG 进度](AGENTHUB_RAG_PROGRESS.md)。
