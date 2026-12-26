# 业务调用与证据索引

[返回总览](README.md) · [13 项能力的统一评级](production.md) · [实际执行过的测试](integration.md)

按 `4fa9e1d8` 受管源码记录。下列“已解决”指文中列出的具体路径已有实现或保护。测试文件和行号是可复核的断言位置，是否复跑请查合并验收。分模块的 L4 仅指具备相应集成断言的候选，L5 仅指历史证据。以生产矩阵给出的本次等级为准。各项风险按所列条件验证，不把待验证项当成已复现的故障。

建议按问题查阅。正文可见范围看身份、会话和成果导出，错误引用看上下文、知识与问答，重复写入看运行图、工具及审批，得分可信度看正式评测、在线校准与平台运行。

## 多租户、身份与历史访问整改核对

### 已解决的代码问题

**组织与工作区分权〔L3，默认接入〕**　`apps/api/knowledge_dependencies.py:36` 的 get_workspace_context 调用 `packages/control_plane/services.py:208` 的 get_workspace_access。先查组织成员，组织所有者和管理员可按组织角色访问，普通成员另查工作区成员关系。remove_organization_member 在同文件第 463、498 行锁定成员、保护最后一名所有者，并在同一事务清理该组织下的工作区关系。`tests/integration/test_m1_postgres.py:656` 断言移除后仅重加组织，原工作区从 200 变为 404。`tests/integration/test_interview_tenant_matrix.py:33` 断言四读两写均返回 403 或 404，响应不含异租户标记，本人反馈返回 201。

**历史证据重新授权〔L3，历史含检索结果时〕**　`packages/agent_runtime/runtime_graph_history.py:662` 的 _history_evidence_registry 按当前权限分流，第 722、736 行分别校验 Wiki 发布与普通检索快照，第 852–901 行按工作区联查快照成员、文档版本和来源撤销。`packages/agent_runtime/history_evidence.py:29` 的 `validate_history_evidence` 由运行时、Wiki 和观测引用读取实际调用，按历史读取路径列 L3。`tests/integration/test_history_rag_pipeline_m3.py:329` 只在默认检索配置断言撤销或删除后续问失败且无新增模型请求。旧历史路径也可整对过滤无法验证的轮次并保留普通轮次，见 `runtime_graph_history.py:249–329` 和 `tests/unit/test_r8_memory_history.py:21`。`tests/integration/test_history_transcript_capture_m3.py:408` 用替身检查工具运行期间将组织角色降为普通成员、工作区角色降为只读后，阻断下一次模型派发。

### 部分生效的控制

**登录撤销〔L3，默认签发路径〕**　`packages/control_plane/auth.py:185` 和第 298 行在刷新及登录时绑定会话族。`apps/api/auth_dependencies.py:22` 的 get_current_principal 检查令牌、活跃用户及会话族。`tests/integration/test_auth_token_revocation.py:39` 断言全部登出后原令牌返回 401，第 68 行检查单次登出的会话族。该组测试依赖隔离 PostgreSQL，缺少测试数据库时跳过。鉴权依赖第 45 行起的族状态检查以令牌携带字符串 fid 为条件，结论限于绑定会话族的令牌。

**数据库行级安全〔L3，显式开启〕**　`packages/core/config/settings.py:39` 的 AGENTHUB_WORKSPACE_RLS_ENABLED 默认关闭。`migrations/versions/0091_workspace_rls.py:80` 默认 stage，需另行启用强制策略。`apps/api/app.py:175` 安装作用域依赖，`packages/core/workspace_rls.py:53` 的 _begin 绑定事务工作区，第 112 行列出受保护表，第 174 行核验角色与策略。`tests/integration/test_workspace_rls.py:406` 替换登录主体后检查两工作区数据集隔离，第 431 行断言缺强制策略则启动失败。

**后台任务〔L3，同一开关〕**　`apps/worker/runtime.py:213` 启用后进入 `apps/worker/workspace_rls.py:146` 的 WorkerRoles.run。普通任务经第 43 行 _owner 查持久化归属，维护任务单列。关闭时直接使用常规会话工厂。`tests/integration/test_workspace_rls.py:468` 检查审批通知与漂移监测的工作区归属，归属不明时不得增加调用，第 650 行区分租户与维护角色。

### 待验证与优先风险

**优先核验部署一致性。** 上述 RLS 测试第 30 行要求 AGENTHUB_TEST_RLS_DOCKER=1。应分别记录数据库强制状态、API 与后台角色及用例跳过数。应用层双租户测试不能证明数据库策略已启用。

**优先核验跨进程撤销〔L3，专用 Coach 配置〕。** `apps/api/coach_auth.py:37` 的 coach_access 用配置的服务身份查权限，外部主体限定会话。`apps/api/routes/coach.py:124` 先撤销绑定再通知订阅者并请求取消。`tests/integration/test_coach_chat.py:184` 断言异主体读、重放和取消均为 404，`tests/integration/test_coach_publish.py:159` 覆盖同应用中断。按 `apps/api/coach_revocation.py:70` 的 guarded_stream，首次读取复核绑定，停止信号由应用实例持有。多副本在途流的停止时延待验证，已交付内容不在撤销范围内。

## 通用产品能力与跨模块验收缺口

本节测试路径以 `tests/` 为根。

### 优先核对正文可见范围

**Threads｜会话与轮次**　`packages/threads/service.py:395` 的 `open_turn` 处理请求身份，649 行 `ensure_stream_run` 按轮次关联运行。`integration/test_hidden_turn_identity.py:75` 起覆盖同键同文重放、改文冲突和并发准备只产生一个运行。`apps/api/routes/threads.py:138` 的 `list_turns` 对缺少 agent_run 权限的成员隐藏输入和终稿，见 `unit/test_thread_turns_viewer_projection.py:45`。待验收普通提交与流式提交交错重试，核对同键仍只有一轮、一个运行，换键同文允许新提问。降为只读成员后重新加载历史，正文应为空。

**Artifacts｜成果草稿与导出**　`packages/artifacts/service.py:100` 的 `export` 按工作区读取成果。`unit/test_artifact_export_and_drafting.py:160` 覆盖 Markdown、DOCX、CSV，392 行的路由测试替换了服务。优先风险在同一服务 125 行的 `draft_report`。它仅要求工作区读取权限，却读取前 50 轮输入和运行输出。`packages/artifacts/drafting.py:236` 的 `_draft_support_handoff` 会摘取首问，缺少既有发现时还会摘取末条可用回复。只读成员具有该读取权限，见 `packages/control_plane/rbac.py:49`。应在隔离库用合成正文核对草稿与历史的可见范围，要求无权者收不到正文。验收时分别对首问和终稿放入不同的合成标记，检查草稿标题、问题及发现字段，避免只核对响应状态码。另以 51 轮核对草稿是否将第 50 轮误称为最新回复。

### 从模板到客服处理

**Agent templates｜模板**　`apps/api/routes/agent_templates.py:68` 的 `list_agent_templates` 校验工作区读取权限，78 行详情接口仅允许研究模板选择论文回答策略。`apps/web/app/agents/page.tsx:36` 的 `withTemplate` 填入提示词，150 行起带入运行和检索配置。`unit/test_agent_templates.py:45` 起检查四种模板、草稿字段及会话类型。待逐个从页面建稿并比较发布预览，切换模板后手改名称应保留，旧策略不应残留，工具提示不能自行授予执行权。

**Support｜客户记录**　`packages/support/service.py:52` 的 `_customers` 排除评测客户，89 行 `register_customer` 按工作区及客户编号去重，同资料返回已有记录，资料不同返回冲突。`integration/test_support_records.py:83` 覆盖注册、只读角色限制及评测记录隔离。待用两个工作区登记相同编号，核对搜索、分页总数、工单详情与审计归属均各自独立。

**工单与人工移交**　`packages/support/service.py:163` 的 `change_status` 锁行并校验版本，上述测试 199 行断言并发异向更新仅一方成功。取消执行器仅在注入 cancelled_intent_provider 时装配，见 `apps/agent_run_composition.py:186` 和 `unit/test_cancel_ticket_action_registry.py:8`。`packages/handoffs/service.py:80` 的 `open` 按来源成果复用移交单，218 行 `change` 控制认领、改派与关闭。`integration/test_handoff_lifecycle.py:102` 起覆盖证据保留、重复关闭、并发认领和改派失权。另见 `integration/test_ticket_cancellation.py:44` 对同会话创建凭据和取消回执重放的检查。待核对未装配时取消不可用，装配后只允许已验证的同会话取消。关闭移交单后分别读取工单和原运行，不能据此认定工单已取消或失败运行已恢复。

### 知识和记忆的失效边界

**Wiki｜发布与撤源**　`packages/wiki/service.py:680` 的 `publish` 遇到错误级检查结果阻止发布，270 行 `revoke_source` 处理撤源。`integration/test_wiki_lifecycle.py:202` 检查发布摘要，326 行覆盖撤源后历史页面和查询受限。待将同一来源绑定到已发布版本，撤源后分别从历史页、直接查询和助手检索复查，均不得重新提供撤销内容，同时确认无关来源仍可用。

**Memory｜异步记忆**　`apps/worker/tasks/memories.py:392` 的 `_extract_owned_memories` 在模型派发前和写入前复查成员权限，713 行 `_reconcile_memory_jobs` 处理遗留任务。`integration/test_memory_extraction_recovery.py:231` 起覆盖迟到响应和调用中撤权，577 行检查未知结果阻止再次调用。待在隔离队列模拟任务交接后断连、撤权和重复投递，按任务核对模型调用次数、终态及记忆条数，确保未知结果不重发，撤权后无新增记忆。对已归档条目再恢复旧任务，核对归档状态不被覆盖，参照 `integration/test_memory_partition_races.py:278`。

## 生产运行图、恢复与模型出口

### 已解决的接线与控制

- **版本与运行图，候选 L4。** `packages/agent_runtime/publish.py:366,538` 持久化解析规格和规范 JSON 哈希。`packages/agent_runtime/runtime_service.py:2128,2137,2175` 的 _create_run 复核摘要、解析冻结规格并绑定运行。`packages/agent_runtime/runtime_graph.py:221–256` 的 _invoke_nodes 编译准备、摘要、模型、工具提议、策略、读写执行、观察和结束节点。接入检查点时同步持久化。`tests/unit/test_agent_publish.py:98,116` 检查键序和行为变化，`tests/integration/test_m4d_streaming_budget.py:285,359` 检查超预算时零调用和工具事件顺序。
- **审批恢复，L3。** `apps/agent_run_composition.py:195` 装配 LangGraph 检查点。`packages/agent_runtime/runtime_service.py:485,497,526,579,669,698,994` 由 resume 进入 _resume_owned，按工作区与运行定位检查点，恢复依赖审批服务和检查点适配器，并校验历史绑定。`tests/integration/test_m5a_approval_runtime.py:144,371,629,730` 分别断言同一运行续办、未知结果转 NEEDS_ATTENTION 且不重试、提交后崩溃复用结果、缺检查点转人工处理。
- **流与重连，默认路径候选 L4。** `apps/api/routes/agent_runs.py:102–107` 先 prepare_stream，开启 run_execution_in_worker 才交给 Worker。`packages/agent_runtime/runtime_service.py:1568–1616` 的 attach_stream 按 after_sequence 回读持久事件，再跟随本进程生产者或跨进程追读。`packages/core/config/settings.py:193,197` 默认宽限 60 秒、进程内执行。`tests/unit/test_durable_run_stream.py:124,170` 检查末位订阅者离开与宽限内重连。重连只恢复事件消费，不能证明生产者崩溃后自动续算。待验证跨进程追读期间断开再连接时，游标之后的事件是否完整且有序。

### 部分生效的记忆和 Coach 隔离

- **普通 Agent，L3。** `packages/agent_runtime/runtime_graph_history.py:359–379` 按 long_term_memory、选择器和 USER 或 AGENT 范围读取。`apps/agent_run_composition.py:118–120` 另按 memory_semantic_enabled 启用语义检索，默认关闭（`packages/core/config/settings.py:151`）。`packages/agent_runtime/runtime_service.py:2950–2981` 对符合条件的在线成功线程运行同事务登记提取任务，排除支持试点预算工作区。`apps/worker/tasks/memories.py:450` 才复核版本开关。存在任务不代表已写入记忆。`tests/integration/test_c1_history_memory_pg.py:24` 检查线程与私有记忆到达网关。
- **Coach 文本，L3。** `apps/api/coach_turns.py:149,172,194,264,285` 校验版本、绑定轮次并复用运行流。`apps/api/coach_runtime.py:23–43,53–77` 禁用共享记忆读写和语义检索，拒绝 Worker 模式。普通轮保留过滤后的线程历史，携带项目来源的轮次返回空历史。`tests/integration/test_coach_chat.py:103,184,205–208` 检查三轮历史、重试无记忆任务、跨主体拒绝和本人游标重放。

### 网关与兼容范围

**原生出口候选 L4，LiteLLM 为 L3。** `packages/agent_runtime/runtime_graph_inference.py:760,1400,1423,1607` 经 ContextBudgetPolicy 准入后调用 generate_resolved 或 stream_resolved。`packages/model_gateway/registry.py:20–23,45–46` 优先采用模型配置，否则按 AGENTHUB_MODEL_ADAPTER 选择，默认 native。`packages/model_gateway/adapters/openai_compatible/adapter.py:92–114` 请求上游 /chat/completions，此处只能证明出站兼容。`packages/model_gateway/gateway.py:783–805,885` 区分可见输出，`tests/integration/test_gateway_governance_g4.py:332,348` 用模拟响应断言可见后不切换、首个可见输出前的 429 回退另计一次。`tests/unit/test_provider_http_egress.py:608` 检查 LiteLLM 流全程使用受控传输，未验证所有兼容供应商。

### 优先风险与待验证项

**两处独立出口均为 L3。** `apps/agent_run_composition.py:169` 注入可选 onyx_v1 选段器，需同时配置服务地址和密钥（`packages/core/config/settings.py:137–144`），`packages/knowledge/adapters/onyx_selection.py:374–384` 经派发检查后直接 POST。`tests/unit/test_onyx_selection_optin.py:222,240` 覆盖未配置与失败回退。语音要求 `apps/api/coach_boundary.py:32` 的 AGENTHUB_VOICE_ENABLED=1，`apps/api/voice_service.py:21–36,55–61` 独立设置预算与校验配置，`packages/voice/provider.py:517,560` 直连兼容接口。`tests/unit/test_voice_provider.py:516,532` 检查不重试和缺失用量。两者均绕过统一模型网关，优先核验配额耗尽、取消和未知费用能否跨出口对账，不能沿用主网关测试结论。

## 上下文压缩、优选与证据核验

### 已解决

**默认模型预算 L4**　`packages/agent_runtime/runtime_graph_inference.py:446,1287,1423` 的 model 经 _admit_with_handoff、_admit_context 调用 `packages/agent_runtime/context_budget.py:757` 的 ContextBudgetPolicy.admit，无需开启摘要。派发前在推理文件第 748 行复查来源。`tests/unit/test_m4d_context_budget.py:242,273` 检查整组淘汰和工具调用配对。`tests/integration/test_m4d_streaming_budget.py:285,359` 断言强制内容超限时网关零请求、流式工具循环产生两次预算事件。

### 部分生效

**历史与压缩 L3**　`packages/agent_runtime/runtime_graph_preparation.py:101,107,194` 默认走 _thread_history。自适应策略配合 history_policy=deterministic_history_v1 才规划冻结历史，摘要还需 summary_policy.enabled，见 `packages/agent_runtime/publish.py:1583`、`packages/agent_runtime/runtime_graph_summary.py:122`。`tests/integration/test_history_runtime_m3.py:125,239` 检查阻塞不派发和假网关收到计划历史。另在 working_state_enabled 开启且存在工作状态时，预算压力达到 85% 或特定准入失败可触发交接压缩，见 `packages/agent_runtime/runtime_graph_inference.py:1289–1316`。`tests/unit/test_micro_compact.py:35` 仅检查旧非检索工具结果折叠。

**五模块均为 L2**　应用与公共包内只发现两组内部导入，外部入口在评测脚本，未见生产开关。压缩和优选接收已经授权的时间序列，证据核验接收结构化版本记录和调用方给出的可见范围。两组函数不会自动串接，也不会从自然语言推断授权。

- `packages/agent_runtime/context/evidence_compaction.py:43` 的 select_events 保护用户、策略和状态，按相关性选完整事件。`scripts/ctx43_trial.py:206` 的 state、prompt 分支直调。`tests/unit/test_ctx43_select.py:13,87` 检查精确预算和跳过超长候选。
- `packages/agent_runtime/context/evidence_focus.py:28,63` 的 choose 沿完整编码双向扩展，超预算才转 select_events。witness 等策略从 `scripts/ctx43_trial.py:126` 进入。`tests/unit/test_ctx44_protocol.py:25` 检查前缀隔离、传递关联和无目标回退。
- `packages/agent_runtime/context/evidence_gate.py:18,36,51` 的 decide 先 resolve 再过滤可见项，最后 assess。`scripts/ctx44_session.py:468,478,494` 对普通基线与写入分别处理。`tests/unit/test_ctx44_gate.py:43,68` 检查证据可用不等于接受引用，隐藏新版本不能恢复旧版。
- `packages/agent_runtime/context/evidence_identity.py:31` 的 resolve 按工作区、主体、对象和生效时间选版本，同版撤销优先。`tests/unit/test_ctx44_identity.py:26,68` 检查同名隔离及冲突禁回退。
- `packages/agent_runtime/context/evidence_requirements.py:19` 的 assess 区分可见覆盖、所引支持和引用最小性。`tests/unit/test_ctx44_sufficiency.py:7,34` 分别核对覆盖差异与逐项删除结果。

另有一条溢出恢复路径。按 `packages/agent_runtime/runtime_graph_inference.py:772–782,1350`，模型报上下文溢出时可重建更小的请求。已有可见文字、选句任务、冻结引文或受限试点预算均阻止重试。该分支处理请求过大，未引入五模块的证据判断。

### 待验证

`packages/knowledge/retrieval.py:830,876` 配置 context_budget_bytes 后可按字节选检索记录。`tests/unit/test_knowledge_context_budget_selection.py:153,270` 检查跳过超长记录和未配置时保持原输出。该路径不判断跨轮版本或引用充分性。五模块尚缺从授权历史到最终请求及业务效果的 L5 证据。

### 优先风险

`tests/integration/test_ctx43_authority.py:45,78` 先取消运行，再手工指定保留审批与取消两项。该测试无法发现自动优选遗漏撤销事件。接入时应先在可信完整版本集上消解撤销，再对获准内容排序，最终按实际入模集合核验引用。写入仍须独立复核实时权限。建议优先验证同一对象的旧授权与新撤销分处预算边界的场景，分别断言旧记录未被重新选中、引用未被接受、工具没有执行。

## 知识库入库、检索与版本治理

下文 K、I、U 分别指 `packages/knowledge/`、`tests/integration/`、`tests/unit/`。

### 已解决

**L3　上传与修订分配。** `apps/api/routes/knowledge.py:282–345,353` 的新文档和新修订入口校验文件名、声明类型与首块签名，逐块累计限量，调用 `K/services.py:77–178,211–258` 的 upload_document。分别要求 knowledge_create、knowledge_edit，按工作区和库限定文档。先存文件，再锁文档分配修订号。服务提交修订、任务和审计后才入队。提交应答丢失时按原标识核实，无法确认则保留文件。入队失败仍保留任务，`apps/worker/celery_app.py:106–109` 每分钟调度补偿。`I/test_m3f_snapshot.py:332` 检查并发编号，`U/test_hidden_knowledge_upload_lifecycle.py:187–259` 区分提交前失败和应答丢失。

**L3　切片与索引。** `apps/api/schemas/knowledge.py:15` 默认 fixed_v1，上传可覆盖库策略。`K/chunking_policy.py:28–58` 的 resolve、build 支持结构和自适应切片。修订固化窗口与重叠量。`apps/worker/tasks/knowledge.py:431–471,322–357` 先落片，再分批写向量。`K/ingestion.py:243–301,304–370` 中切片与阶段推进同事务，索引确认后另起事务检查租约，只保留最高编号的当前就绪版。`I/test_revision_chunking_policy.py:88–209` 检查接管后切片一致，`I/test_m3c_indexing.py:237,530` 覆盖部分写入重放和乱序完成。

**L3　快照与建版。** `K/snapshots.py:136–197,263–293` 的 create_current_snapshot 按 ACTIVE 且 READY 的文档与修订成员计算摘要，保存点处理并发重复，外层拥有提交权。`apps/api/routes/knowledge.py:239–244` 显式提交。`packages/agent_runtime/publish.py:711–747` 固定 PINNED 标识与摘要，LATEST 在 `packages/agent_runtime/runtime_service.py:2416–2449` 按运行解析。实验变体由 `packages/evaluation/experiments.py:1575` 单独冻结。`I/test_k2_snapshot_transaction.py:40,133` 检查草稿锁与外层回滚，`I/test_m3f_snapshot.py:522` 检查旧版可读。

### 部分生效

**L2　文献导入。** `K/literature_library.py:689–736` 的 ingest_saved_paper_into_knowledge_base 将本工作区论文转成 Markdown 并指定结构切片，上传提交后另写文献索引。两次写入之间失败可能导致关联缺失。仅见 `U/test_literature_mcp_extended.py:415–462` 检查只读拒绝和替身传参，未见部署入口。

**L3　混合检索。** `packages/core/config/settings.py:61–78` 默认关闭 Office，PDF 用 plain，稀疏用 log_tf。`K/composition.py:165–225` 默认本地 BGE，可分别改用 openai_compatible 嵌入和重排。knowledge_sparse_mode 切到 bm25 会换集合，须重建索引。`K/retrieval.py:425,534,563,708` 双路召回后按倒数排名融合并重排。`U/test_rag_second_review.py:30` 检查读写集合一致。

### 优先缺陷或潜在风险

**L0　版本彻底删除仍缺入口。** `apps/api/routes/knowledge.py:413–465` 提供生命周期更新和修订列表，未见修订删除路由。`K/ingestion.py:351–361` 只退役旧版，历史快照仍能读取。向量回收单列 L3。`apps/worker/tasks/vector_gc_policy.py:12` 的 AGENTHUB_VECTOR_GC 默认空，`apps/worker/celery_app.py:82–90` 仅调度预览。`K/vector_gc.py:107–119` 要求单页摘要批准并复查引用，仅删向量。`K/vector_gc_postgres.py:128–162` 排除快照成员、未完成任务及历史引用。`I/test_rag05_gc_postgres.py:261,293` 覆盖隐藏引用保护，未证明源文件和切片清除。

**L3　授权依赖上层。** `K/retrieval.py:286–413,436` 查 knowledge_run，按工作区、库、快照和修订回表。`packages/tools/runtime.py:510` 查 tool_run，`packages/tools/builtins/search_knowledge.py:87–92,164` 内部补入 knowledge_run 并传预期摘要。检索器仅在传入预期摘要时重算成员哈希，调试入口 `apps/api/routes/knowledge.py:151–169` 未传该值。已有 `I/test_rag05_gc_postgres.py:210` 检查带标题过滤时仍校验完整成员，尚需核对调试入口遇到成员漂移时的行为。当前开发者同时拥有两权，见 `packages/control_plane/rbac.py:21–49`。若拆分权限，须验证仅有工具权时能否读取正文。`I/test_history_evidence_membership_m3.py:106–133` 验证历史撤权，未覆盖该组合。

### 待验证

`docker-compose.yml:64–72,108–125` 连接共享文件卷、Qdrant 和 Celery。`I/test_m3b_worker.py:44–50,292` 需数据库和 Redis 验证丢队补投。`I/test_m3c_retrieval.py:41–47,247–289` 用真实向量库和替身模型检查跨工作区隔离，仍需默认模型从上传到引用的整链验证。

## RAG 端到端问答与证据判定

引用编号可回查只说明来源可定位。判断材料是否足够、结论能否从所引段落推出，还需单独验证。

### 已解决

**L4 默认引用校验与空证据处理**　`apps/api/routes/citation_qa.py:32` 的 `POST /api/v1/knowledge/query` 传入工作区上下文、知识快照和模型配置。`packages/knowledge/citation_qa.py:699` 的 `CitationQaService.answer` 经 `retrieve_with_trace`、`_select_evidence` 选择材料，默认正文上限 16000 字符。无可用片段时直接返回证据不足。有材料时调用模型，`_validate_model_output` 核对正文编号、可见集合和引用清单，再回填修订、块及定位信息（同文件第 466、794、824、895 行）。`tests/integration/test_m3e_citation_qa.py:303` 使用 PostgreSQL、Qdrant 和替身网关，断言块号、快照和一次调用。第 361 行检查跨工作区模型拒绝。`tests/unit/test_citation_qa_pipeline_regressions.py:175` 检查空证据时答案生成调用为零。此前仍可能检索及计费，编号校验也不能证明逐句蕴含。

### 部分生效

**L3 拒答一致性与工具证据投影**　`packages/core/config/settings.py:126` 的 `knowledge_qa_contextual_abstention` 和 `knowledge_qa_answer_contract_v1` 均默认关闭。路由第 46 行传给服务，`resolve_citation_answer`（`packages/knowledge/citation_qa.py:538`）可修正纯拒答冗引，识别部分正文与状态矛盾。`tests/unit/test_citation_answer_contract_v1.py:26`、第 68、91 行分别覆盖纯拒答、部分作答保留来源和矛盾拒绝。另一路 `packages/tools/builtins/search_knowledge.py:413` 按快照检索，`packages/agent_runtime/runtime_graph_observation.py:207` 按工具配置 `evidence_projection=compact_v1` 启用登记投影。引用问答路由未传此配置。`tests/unit/test_runtime_rag_evidence_projection.py:225` 检查超预算跳过整条记录。

**L2 公共判定与 L1 冲突实验**　`packages/agent_runtime/context/evidence_identity.py:31` 的 `resolve` 处理生效版本、撤销与同版冲突，`packages/agent_runtime/context/evidence_requirements.py:19` 的 `assess` 检查路径充分性和引用极小性。`tests/unit/test_ctx44_gate.py:68` 覆盖先判版本再过滤可见性。`scripts/ctx46_conflict_control.py:36` 的 `propose` 仅在封闭单值读取中用已交付的冲突证据逐条阻断全部路径。`tests/unit/test_ctx46_conflict_control.py:30` 检查删去一方见证后放弃判定。普通文档没有天然可信的字段、版本和路径契约，默认问答未接此规则。

### 待验证

**L1 缺证与过度拒答**　`docs/reviews/context-evaluation-v46.md:5` 记录判断提示使缺证仍作答从 18/81 降至 4/81，但冗余引用增加，主卷严格通过仅净增三次，八轮连续三遍全过仍为 17/20，单位成功成本上升。第 7 行明确同版冲突判定和最小引用补测未用于该轮付费请求，改善不能归给这两项机制。该实验没有验证生产向量库召回。

**L1 跨记录推理**　`scripts/ctx50_protocol.py:29` 对照 `pathwise` 与 `factbound`，`scripts/ctx43_trial.py:394` 调用 `scripts/ctx50_binding.py:10` 的 `bind_reply`。`tests/unit/test_ctx50_projection_guard.py:94` 检查旧投影复用编号。分支报告 `docs/reviews/context-evaluation-v50.md:100` 记录正式卷 128 题两组实发输入相同，未增补记录，384 次候选均未改引，严格通过从 285 降至 280 次，无法归因于检索。第 130 行两批离线盲题即使给齐材料也各修复 0/48。

### 优先缺陷与潜在风险

**L5 真实业务链仍会漏答**　`docs/reviews/AGENTHUB_RAG_PROGRESS.md:39` 记录三篇论文经上传、索引、固定快照和真实模型后，仍漏掉 PO-EMO 混淆矩阵。第 45 行的表格问答虽有 10/10 重排首位命中，值与引用同时正确仅 7/10，缺条件正确拒答仅 2/4。

**L0 优先验证缺证误答和齐证错值**　`docs/reviews/context-evaluation-v50.md:104` 记录应答未知的 48 次中有 18 次直接作答，47 次错值中有 16 次引用集合正确。建议固定快照配对删证、换版和同版冲突，分别统计送达、拒答、值与引用。拦截单列，避免计作模型正确拒答。

## 工具调用、审批与写入恢复

### 已解决

**工具分流与审批身份 · L2，普通 Run 为 L4 候选**
`apps/agent_run_composition.py:155-195` 为读取与获批写入装配同一 MCP 执行器、审批服务和检查点。`packages/tools/policy.py:21-36` 的 ToolPolicy.decide 仅自动放行非高风险且审批策略为 NEVER 的读取。高风险调用和 MCP 写入要求人工审核。`packages/agent_runtime/runtime_graph.py:419-477,605` 先核发布定义，再经 create_or_get 建单并中断，审批或检查点缺失即阻断。`packages/approvals/contracts.py:103` 的 compute_logical_action_id 绑定工作区、Run、工具修订、规范参数摘要和提议序号，排除供应商调用号。`tests/unit/test_m5a_approval_domain.py:67` 检查身份稳定性，`tests/integration/test_enhancement3bc_mcp_write_approval.py:289,334` 分别断言批准后调用一次和拒绝后零调用。

**执行互斥与结果复用 · L4 候选**
`packages/agent_runtime/runtime_service.py:318,509` 调用 run_execution_lease。`packages/agent_runtime/graph/execution_lease.py:215-240` 遇过期所有者或未决动作先隔离，成功领取后续租。`packages/approvals/service.py:151,549,601,695` 将逻辑动作号用作幂等键，审批决定与执行状态分存。claim_execution 锁定 Run 和动作，authorize_dispatch 重验租约、参数及取消状态，消费派发权时先提交时间戳，再由 complete_execution 落结果。`tests/integration/test_m5a_approval_runtime.py:259,629` 检查并发单赢家及动作提交后崩溃复用结果。相同参数跨 Run 或提议序号不保证去重。

### 部分生效

**远端确认 · L3**
`packages/mcp/strategy.py:19` 的 forward_idempotency_key 默认关闭。`packages/mcp/runtime.py:307-314,448` 开启后转发键，另按 reconcile_tools 绑定写入与查询修订。`packages/tools/actions.py:466-489` 的 `_execute_remote` 在开启幂等键转发、绑定查询修订且为非 EVALUATION 时，对未决写入尝试限时五秒的只读核对。只有成功凭证才能转成功，Run 仍可能因租约过期或缺终稿无法关闭，见 `packages/approvals/service.py:1194–1213`。`tests/unit/test_mcp_write_strategy.py:124,148,160` 用替身检查默认不传键、错配保持未知和超时不重写。

**故障恢复 · L3**
`apps/worker/celery_app.py:110-113` 每三十秒调度，`apps/worker/tasks/approvals.py:42-57` 通过 PostgreSQL 检查点探针和 reconcile_candidates 补投恢复任务，依赖 Beat、Worker 和检查点可用。`tests/integration/test_m5a_approval_runtime.py:730,771` 分别检查缺检查点转人工处理、有效检查点恢复等待。

### 待验证

**取消与权限撤回边界 · L4 候选**
`packages/agent_runtime/runtime_graph.py:1211-1233` 的写入派发检查与审批领取分开。需复跑 `tests/integration/test_approval_resume_and_binding_safety.py:338` 的领取后撤权场景，以及 `tests/integration/test_enhancement3bc_mcp_write_approval.py:412,465` 的取消场景。预期派发前取消不产生远端调用，派发后取消且无法确认效果时保留未知。尚无本次真实服务断连及撤权并发的观测证据。

**动态菜单 · L1**
`scripts/ctx50_actions.py:17` 的 menu 仅在 clear 且 live 时列出写入，pending 只列 check。`scripts/ctx49_flow.py:159,258-297` 的 stateful 实验臂限制提议，写入仍需独立确认并由 move 消费凭证。`tests/unit/test_ctx50_actions.py:97,115` 检查确认不泄露和本地核对。未见普通 Run 接入该菜单，不能据此推定生产写入已获授权。

### 优先缺陷或潜在风险

**优先核对派发后失联及人工确认后的悬置状态 · L3**
`packages/agent_runtime/runtime_graph.py:813-819,1102-1110` 将 UNKNOWN_OUTCOME 对应的 Run 置为 NEEDS_ATTENTION，禁止静默重发。`packages/approvals/service.py:790,1194-1213` 的 reconcile 即使确认动作成功，仍可能因租约过期或缺终稿保留待处理状态。`tests/integration/test_arch_crash_windows.py:151,180` 覆盖中断前已建单、回执和人工确认应答先后丢失。应优先联验真实服务端幂等、回执可查期限及人工结案流程，避免把本地单次派发当成远端效果保证。

## 离线 Evaluation 平台生命周期与证据边界

### 已解决

**L4 数据版本与实验冻结。** `packages/evaluation/datasets/service.py:125,536` 的 create_version 校验条目，publish_version 锁定版本、重算含模式版本的内容摘要，拒绝重复发布。`packages/evaluation/experiments.py:292,383,695,926,1079` 的 create_experiment 只接受已发布版本，未指定策略且 legacy_mode 关闭时采用只读策略。add_variant 固定 AgentVersion、主备价格及知识快照，LATEST 在创建变体时解析一次。finalize_experiment 将构建 SHA、评估器清单等纳入冻结定义，转为 READY 后 create_run 复核绑定并创建 QUEUED 记录。`tests/integration/test_m7a_evaluation_datasets.py:202` 检查不可变性，`tests/integration/test_m7b_experiments.py:186,278,386,547` 检查草稿拒绝、运行摘要、备用模型定价和知识冻结。

**L4 留出集曝光。** `packages/evaluation/experiments.py:1141,1205,1218` 仅对 HOLDOUT 调用 HoldoutBudgetService.reserve，按工作空间、数据版本和正式发布周期共享额度，曝光序号与 Run 同事务提交。`tests/integration/test_eval_holdout_enforced_p3.py:131,195,274,419` 检查重复创建递增、跨用途并发争用、禁止放宽上限和 DEV 零曝光。

### 部分生效

**L3 计量与恢复。** `apps/worker/tasks/evaluation.py:95` 组装驱动并调用 ExperimentRunner.execute。`packages/evaluation/runner.py:384,467,672,944,1098,1144` 恢复已终止的 AgentRun，缺失关联或尚未终止时将普通案例标为失败。按冻结价格链核算模型尝试并合并模拟器、裁判费用。设置 max_cost_amount 或 max_tokens 后串行领取，已记用量触限或对应计量未知时阻止下一例，单例仍可能超出剩余额度。`tests/integration/test_eval07_runner.py:133,313,337` 检查旧租约拒写、触限停派和重排后取消。`tests/integration/test_e3_runtime_recovery_pg.py:85-133` 对照恢复前后得分、用量和费用，恢复时延仍为空。

**L3 指标可用性。** `apps/api/routes/evaluation.py:895,908` 分设 POST 生成与 GET 读取。`packages/evaluation/metrics_service.py:331,431,758,864` 要求原生运行及案例终止，复用已有快照，未生成时读取返回 404。`tests/integration/test_m7c_experiment_runner.py:557-576,639-646` 检查只读角色不能生成、重复生成摘要一致，且整体比较完成时跨币种成本仍不可比。

### 优先风险与待验证

**L3 题族隔离取决于标注。** `apps/api/routes/evaluation.py:376` 默认 strict=False。`packages/evaluation/datasets/validation.py:342-349` 重算摘要时仍检查已有题族标注，但 `packages/evaluation/datasets/families.py:82-98` 允许未标注的旧数据跳过题族检查。严格发布才强制题族与来源组双标注。`tests/unit/test_dataset_families.py:52,60,69` 覆盖缺标、规范化后跨集重合及旧草稿复查。未标注的近似题仍需独立排查，曝光计数无法反映这类泄漏。

**L3 提交后入队失败。** `apps/api/routes/evaluation.py:739-749` 捕获入队异常后仅增加进程内计数并返回已创建的 Run。客户端重新创建会再占一次曝光，应按原编号查询。`apps/worker/celery_app.py:123` 每 60 秒调度 reconcile_experiment_runs，`packages/evaluation/runner.py:2028,2168` 重投原编号，依赖 Beat 与工作进程可用。`packages/core/config/settings.py:161-164` 默认租约 300 秒、心跳及入队宽限各 30 秒。优先验证首次入队失败后仅恢复原 Run 且曝光不增。`tests/integration/test_eval_celery_real_visibility.py:25-30,105-114` 的一小时恢复测试需 AGENTHUB_TEST_REAL_VISIBILITY=1，覆盖崩溃重投，不能替代首次入队故障验证。

**L5 待验证。** `tests/integration/test_eval_http_api_e2e_final20.py:155-204` 经接口创建变体和运行后，由测试直接取队列编号、注入脚本化模型并手动生成指标。真实队列调度、供应商账单与结果快照逐案一致性仍缺业务证据。

## 在线评测与专家校准附表

### 已解决

**L3 普通线程真 Run 采样。** `apps/agent_run_composition.py:198` 有 broker 才注入观察器。`packages/agent_runtime/runtime_service.py:2973` 提交终态后调用 `_observe_terminal`，由 `apps/worker/tasks/evaluation_scoring.py:41` 转给 `observe`。`packages/evaluation/online/terminal.py:133、187、252` 排除 Coach、评测来源和试点预算工作区，仅接受完成时已发布、采样率为正的策略。`packages/evaluation/online/sampling.py:13` 按策略盐值、工作区和线程稳定分桶。同策略下同线程多轮共享入样决定，不能把多轮当作独立抽样。`tests/unit/test_eval_online_sampling_v26.py:8` 检查同线程一致性，`tests/integration/test_eval_online_origin.py:149` 检查行级隔离下直接投递与补扫均排除评测来源。

**L3 反馈标注。** `apps/api/routes/evaluation_v2.py:566` 接收样本反馈。`packages/feedback/online_inbox.py:44` 核对本人普通线程、Run、轮次和来源，`packages/feedback/service.py:218、243` 经审核后仅导入 DEV。`packages/evaluation/online/reuse.py:19` 还排除使用个人记忆、知识发布快照或命中敏感内容的来源，避免反馈授权被扩大。`tests/integration/test_eval_v3_inbox_feedback.py:28` 验重放及错线程拒绝，`tests/integration/test_mi2_feedback_evidence.py:217、313` 验留出隔离及审计失败回滚。

### 部分生效

**L2 评分器，L3 异步接入。** `packages/evaluation/online/terminal.py:58、303` 只取输出前 16385 字符判定截断，默认观察空答、失败、疑似敏感信息和延迟。`packages/evaluation/online/scoring.py:39` 对需参考答案的指标返回 NOT_APPLICABLE，缺拒答或安全观测返回 NOT_AVAILABLE。`tests/unit/test_eval_online_scoring_v26b.py:8` 覆盖参考依赖。`packages/evaluation/online/service.py:172` 仍会标记 SCORED，统计质量须另报可用分母。`packages/evaluation/online/service.py:18` 只要求存在受支持的评分器，单选正确性仍能发布。`tests/unit/test_eval_scoring_audit.py:102` 覆盖拼写和类型错误，未覆盖全项不适用时的提示。

**L3 文字和动态界面，L1 合成评测。** `apps/api/routes/coach.py:312、335` 通过 submit_coach_turn 提交文字，interactive-v1 无展示方案时仅发正文。`apps/api/routes/coach_runs.py:130、143` 仅在运行成功、无工具调用且终稿存在时投影组件。`tests/integration/test_coach_chat.py:44、103` 用替身核对三轮重放，`tests/integration/test_coach_interactive.py:150、189` 检查归属和错题降级。`scripts/coach_interactive_eval.py:9、80` 构造合成题并评分，不能据此推算线上出卡率。

**L3 语音独立统计。** `apps/api/coach_boundary.py:32` 要求 AGENTHUB_VOICE_ENABLED=1。`apps/api/routes/voice.py:382、438` 按模式计算规则信号并由 ledger.finish 结算。`apps/api/routes/voice_evaluation.py:76、121、177` 要求 EVALUATION_READ，汇总最近至多 2000 个终态 VoiceTurn，留出基准独立。项目追问针对性与封闭题参考检查分别统计，不能外推到开放面试正确率。`tests/unit/test_voice_online_v4.py:77、127` 检查观测分母和内容过滤。

### 待验证

**L3 专家校准。** `packages/evaluation/calibration/reviews.py:349` 要求指定评审组使用匿名键、样本族和参考答案。`packages/evaluation/calibration/ballots.py:75` 锁内复核选票，`packages/evaluation/calibration/reviews.py:492` 双评后独立裁决分歧，按留出集计算准入。`packages/evaluation/calibration/admission.py:13` 默认要求 κ≥0.6、宏 F1≥0.8、错误放行率≤5%。`tests/integration/test_e41_expert_panel.py:104、138` 使用本地替身裁判和构造票，未证明真人专家一致性或业务域达标。

### 优先缺陷与潜在风险

**L0 补齐全链验收方案。** `tests/integration/test_eval_celery_delivery.py:307、322` 直接插入合成 Run 再投递 16 次，断言只产生一个已评分样本且评分不含原文，未经过真实请求入口。应在已发布策略下追踪普通 API 新建 Run 到评分、反馈和复核，分别核对命中与排除样本。`packages/agent_runtime/runtime_service.py:1215` 未即时投递 NEEDS_ATTENTION，`packages/evaluation/online/terminal.py:124、222` 允许补扫近一天的此类终态，依赖 `apps/worker/celery_app.py:114` 每分钟调度。优先核验长时间停摆后的漏采。核算时应分列普通线程采样率、教练组件实际展示率、语音有效观测率和专家分歧率，避免将不同来源混用同一分母。当前证据不足以认定 L4 默认集成验证或 L5 真实业务闭环。

## 通用平台工程收敛附表

### 已解决

- **控制面与配置发布 · L3**　`apps/api/app.py:225` 默认挂载控制面，`apps/api/routes/product_control_plane.py:40` 注入工作区上下文。模型和工具配置经 `packages/agent_runtime/publish.py:457` 的 `_resolve_draft_spec` 解析，538 行计算规范摘要。预检与发布分别在 396、350 行调用，发布要求 agent_edit 并锁定草稿。`tests/integration/test_m75a_product_control_plane.py:107` 检查工作区隔离及密钥隐藏，201 行检查非法替换保留原绑定。
- **版本消费与切换 · L3**　`packages/agent_runtime/frozen.py:131` 的 `verified_agent_spec` 校验模式版本和摘要，`packages/evaluation/experiments.py:1841` 与 `packages/agent_runtime/release.py:276` 复用。后者 130 行的 `activate` 须显式调用，核对当前基线、评测资格、两版快照及候选依赖。`tests/integration/test_agent_release_activation.py:72` 覆盖两条提交路径切换与历史保留，445 行检查未正式通过时维持基线。`tests/integration/test_arch_published_consumers.py:291` 覆盖同版交接、审批恢复和评测。

### 部分生效

- **架构约束 · L1**　`.github/workflows/ci.yml:137` 调用 `scripts/architecture_dependencies.py:176` 的 `scan` 和 210 行的 `violations`。`tests/unit/test_architecture_dependencies.py:167` 检查小环，233 行覆盖字面量动态反向导入。扫描器 105 行仅接受常量模块名，动态拼接路径仍需复核。
- **运维观测 · L3**　`packages/core/config/settings.py:32` 默认关闭 Prometheus，199 行小时聚合工作区默认空。`apps/api/observability.py:53` 的 `install_observability` 要求开启且令牌非空才挂载指标端点。`apps/worker/celery_app.py:70` 按名单每分钟调度小时聚合。`tests/unit/test_plat03_telemetry.py:142` 断言缺令牌时返回 404，`tests/unit/test_plat07_hourly.py:37` 检查派发前复核名单。
- **数据库行级隔离 · L3**　`packages/core/config/settings.py:39` 的 `workspace_rls_enabled` 默认关闭。`apps/api/app.py:175` 条件安装 `install_workspace_rls`，102 行在非测试启动阶段建立会话。`tests/integration/test_workspace_rls.py:431` 检查缺少强制策略时阻止启动，468 行检查工作任务使用已核实的租户。控制面权限测试无法证明数据库已启用隔离，部署时还需核对数据库角色、策略覆盖表及工作进程使用的连接配置。

### 待验证

- **队列恢复 · L3**　`apps/worker/celery_app.py:53` 默认延迟确认、进程丢失拒收、预取为一，106 行安排每分钟对账，须有 Beat 运行。`apps/worker/tasks/knowledge.py:360` 的摄取流程领取并续租，592 行对账。`tests/unit/test_r8_knowledge_ingestion.py:48` 检查等锁后租约。评测队列另见 `tests/integration/test_eval_celery_real_visibility.py:20` 的两秒测试，25 行要求 `AGENTHUB_TEST_REAL_VISIBILITY=1` 才测默认一小时窗口的两次崩溃恢复。该证据不能外推到摄取任务。应分别核对故障后积压消退、重复投递时的最终写入次数和失效租约回收。

### 优先缺陷或潜在风险

- **优先复核发布预览漂移 · L3**　`apps/web/app/agents/[agentId]/agent-detail-client.tsx:562` 的 `startPreflight` 获取预览，590 行的 `runPublish` 另发请求。`apps/web/lib/api/agents.ts:344` 发送空请求体，未绑定用户确认的摘要。两次请求之间若他人改稿，发布锁只能保护重新解析时的版本。`tests/integration/test_m75b_control_plane_quality.py:213` 验证预检无写入和连续发布摘要一致，未覆盖双窗口并发修改。
- **探针误判 · L3**　`apps/api/app.py:237` 的 `ready` 只检查 PostgreSQL，295 行另探 Redis 和 Qdrant，305 行开启 Langfuse 后固定返回降级。`tests/unit/test_api_system.py:22` 覆盖数据库不可用时返回 503。上线验收还需独立确认消费者存活、积压及追踪实际送达。
