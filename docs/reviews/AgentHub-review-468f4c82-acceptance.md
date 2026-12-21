# AgentHub 合并后审阅验收记录

**38 项均已修复并通过定向验证**，其中 P1 共 20 项，P2 共 17 项，P3 共 1 项。反证排除、仍待验证和未处理各 0 项。结论限于下列功能测试范围。

- 基线为 `main` 的 `468f4c826cf67b7b1236da6527c21d497dc83bf9`。本轮产品代码截至 `55e3f4f8033099d78d3ded347e30d3dacd9f93a9`，分支为 `codex/post-merge-review-468f4c82`。
- 各阶段通过后再进入下一阶段，共 10、8、10、6、4 项。第 3 阶段结束时，20 项 P1 都有正反对照。下表沿用原编号，每行链接主要修复提交与可重复执行的测试。
- 收尾两批单元测试分别通过 342、242 项。四批集成测试分别通过 38、67、36、57 项，其中网关与 Run 的 8 项重复运行。去重后为 **584 个单元用例和 190 个集成用例**。早期各阶段的重复测试不计入该数字。Web 原有 9 组另行通过。
- 使用本机独立的临时 PostgreSQL、合成数据、模拟下游和真实 SDK。没有调用付费模型、操作线上业务库、消耗真实留出集曝光或部署。未执行全量 CI、长测、跨主机测试或大规模压测。测试中仍可见 Alembic 配置和第三方 SDK 使用 Pydantic 的弃用告警。

## 五组组合回归

| 组合 | 通过的关键判据 |
|---|---|
| R1、R4、T1、T2 | 取消或失权后，旧执行者新增派发为 0。连接查询失败可确认未发送。发送后丢失响应时，无法确认就转人工对账。 |
| R2、R3、R5、M1 | 进程退出后复用原审批和可信回执。恢复成功的每例仅写入 1 张工单。冲突与未知结果保留待关注状态。 |
| E1–E4、K2 | 构建不符时派发 0 个案例。必选指标不可比时不放行。恢复复用评分和结算，冻结结果通过 Worker 复核。 |
| C1、C2、L1、L2、K1 | 同一线程两轮读取 TXT 和 HTML，私有偏好、两项引用及第二轮回放可核验，敏感标记未进入消息。辅助请求超限时发送 0 次。 |
| G1、G2、G4、M2 | 两个工作区的限流互相隔离，断开后归还名额，四个创建入口一致限流。两名 Worker 共享实际读取计数和并发许可。 |

## 分阶段验收

表中 PG 表示使用隔离 PostgreSQL 的集成测试。部分测试文件同时包含纯逻辑对照。

### 阶段 1　写入安全、评测放行与隐私（10 项）

旧执行者被隔离后仍尝试写入观察结果，初次回归暴露了这一问题。修复后，审批、MCP 与评测等 48 个集成用例通过。评测夹具在 `56c56409` 中显式关联测试构建。外部系统若不支持幂等或代次校验，仍无法保证跨系统恰好执行一次。

| 编号 | 主要修复 | 验证结果 | 测试入口 |
|---|---|---|---|
| R1 · P1 | [41cd9d28](https://github.com/lijihao-0804/AgentHub/commit/41cd9d2837243ac7e3073a06653cda8a8f53ed25) | 实际发送前核对执行者、代次、租期和逻辑动作。认领后取消或隔离旧执行者，新增派发为 0。 | [PG](../../tests/integration/test_review_dispatch_authority.py) |
| R4 · P2 | [41cd9d28](https://github.com/lijihao-0804/AgentHub/commit/41cd9d2837243ac7e3073a06653cda8a8f53ed25) | 取消先提交且无其他未决动作时结束为 `CANCELLED`，不误报认领丢失。 | [PG](../../tests/integration/test_review_dispatch_authority.py) |
| T2 · P2 | [41cd9d28](https://github.com/lijihao-0804/AgentHub/commit/41cd9d2837243ac7e3073a06653cda8a8f53ed25) | 本地解析和查询超时按 `NOT_DISPATCHED` 记录，适配器调用为 0。 | [单测](../../tests/unit/test_mcp_review_t1_t2_dispatch.py) |
| T1 · P1 | [41cd9d28](https://github.com/lijihao-0804/AgentHub/commit/41cd9d2837243ac7e3073a06653cda8a8f53ed25) | 保存和操作回执同事务。对照提交前拒绝、回读失败与响应丢失，无法证明成功时保留未知，查账不会重复保存。 | [单测](../../tests/unit/test_t1_literature_receipts.py) · [单测2](../../tests/unit/test_mcp_review_t1_t2_dispatch.py) |
| M1 · P1 | [00c40c70](https://github.com/lijihao-0804/AgentHub/commit/00c40c70268997d1d84cc27daed17dc6ed5f303b) | 按派发时的可信定义归并。替换目录、有无账本四种组合都保留未知及子检查点，父模型不再发送。 | [单测](../../tests/unit/test_m1_research_dispatch_identity.py) |
| E6 · P3 | [ba2f50fe](https://github.com/lijihao-0804/AgentHub/commit/ba2f50fe483fb366b3ae30105b7514aafcc4a931) | 修复相对路径解析，真实盲审组件能加载。AE-10 全部 6 条检查及原 Web 9 组通过，盲审入口未请求分数。 | [Web](../../scripts/test_ae10_ui.cjs) |
| E1 · P1 | [7a06355e](https://github.com/lijihao-0804/AgentHub/commit/7a06355e7d481b58ecc3c69c17ea23894cca7e9b) | 首次及恢复均核验 Worker 实际构建。缺失或不同则案例零派发，匹配才执行，历史构建不改写。 | [PG](../../tests/integration/test_e1_worker_build_pg.py) |
| E2 · P1 | [7a06355e](https://github.com/lijihao-0804/AgentHub/commit/7a06355e7d481b58ecc3c69c17ea23894cca7e9b) | 币种或评估器不匹配时，必选阈值与回归规则为 `INCONCLUSIVE`，独立安全失败仍优先。 | [PG](../../tests/integration/test_e2_cost_gate.py) · [单测](../../tests/unit/test_e2_gate_comparability.py) |
| L2 · P1 | [570d9ef8](https://github.com/lijihao-0804/AgentHub/commit/570d9ef8c0e3cd3e3cd9755e5dd293c3c17728e3) | 暂存、旧载荷和最终写入都检查正文与原文证据。合成敏感标记未进入读取结果，同批合法项保留。 | [PG](../../tests/integration/test_l2_private_memory_persistence.py) · [单测](../../tests/unit/test_l2_private_memory.py) |
| G3 · P1 | [570d9ef8](https://github.com/lijihao-0804/AgentHub/commit/570d9ef8c0e3cd3e3cd9755e5dd293c3c17728e3) | 数据库隐藏绑定参数，异常链、日志参数、嵌套值和追踪移除业务内容，保留安全标识与错误类别。 | [单测](../../tests/unit/test_g3_logging.py) · [单测2](../../tests/unit/test_backend_performance_optimizations.py) |

### 阶段 2　崩溃恢复、结算与冻结事务（8 项）

6 个独立进程退出用例覆盖中断落盘、等待提交、写成功提交三个时点，以及三种证据损坏。复测另发现同一任务重入后可能保留早先的错误记录，修正后 20 个审批用例通过。R3 只自动续跑证据完整的唯一动作。无法还原的历史裁判、业务状态或账单保持缺失，禁止重调模型填补。

| 编号 | 主要修复 | 验证结果 | 测试入口 |
|---|---|---|---|
| R2 · P1 | [813f5947](https://github.com/lijihao-0804/AgentHub/commit/813f5947e6352d515bfe3fab069d55071312fdde) | 分别在中断落盘和等待提交后退出进程，隔离旧执行者后恢复原审批与 `WAITING_APPROVAL`。仅接受同任务的历史错误，冲突仍阻断。 | [PG](../../tests/integration/test_review_approval_crash.py) · [PG2](../../tests/integration/test_r2_expired_approval_recovery_pg.py) · [PG3](../../tests/integration/test_rt06_approval_round.py) |
| R3 · P1 | [813f5947](https://github.com/lijihao-0804/AgentHub/commit/813f5947e6352d515bfe3fab069d55071312fdde) | 写成功提交后进程退出，凭单动作检查点及回执从原节点继续，工单累计 1 张。身份、参数或回执损坏均不重发。 | [PG](../../tests/integration/test_review_approval_crash.py) · [单测](../../tests/unit/test_review_completed_checkpoint.py) |
| R5 · P2 | [813f5947](https://github.com/lijihao-0804/AgentHub/commit/813f5947e6352d515bfe3fab069d55071312fdde) | 同一人工结论在释放执行权前后可重放，只记一次审计。无未决项时收口为 `FAILED`，其余继续待关注。 | [PG](../../tests/integration/test_r5_reconcile_replay_pg.py) |
| K2 · P1 | [fc04f0e5](https://github.com/lijihao-0804/AgentHub/commit/fc04f0e5cc78011f347f243c4f920328d70e90e4) | 外层事务管理快照。首次、复用、并发唯一冲突和外层回滚经独立会话验证，定稿与冻结变体一致。 | [PG](../../tests/integration/test_k2_snapshot_transaction.py) |
| E4 · P1 | [50e30daa](https://github.com/lijihao-0804/AgentHub/commit/50e30daaaae3fe6267427a4f0a0f9e15c8c930b2) | 定稿与 Worker 使用同一变体投影。空 Wiki 兼容旧哈希，固定和冻结后的最新绑定均通过，篡改被拒。 | [PG](../../tests/integration/test_e4_wiki_variant_worker_pg.py) · [单测](../../tests/unit/test_e4_wiki_variant_worker.py) |
| E3 · P1 | [50e30daa](https://github.com/lijihao-0804/AgentHub/commit/50e30daaaae3fe6267427a4f0a0f9e15c8c930b2) | 案例提交前中断后复用正常结算，核对摘要、轨迹、分数、用量、冻结价格和剩余额度。重复恢复无额外扣费。 | [PG](../../tests/integration/test_e3_runtime_recovery_pg.py) · [单测](../../tests/unit/test_e3_runtime_recovery.py) |
| K4 · P2 | [fc04f0e5](https://github.com/lijihao-0804/AgentHub/commit/fc04f0e5cc78011f347f243c4f920328d70e90e4) | 同一文档的两次索引完成按文档统一加锁。验证实际等待后两修订均完成，最新有效修订可见。 | [PG](../../tests/integration/test_review_knowledge_concurrency.py) |
| K3 · P1 | [fc04f0e5](https://github.com/lijihao-0804/AgentHub/commit/fc04f0e5cc78011f347f243c4f920328d70e90e4) | 两个手动重试者只有一个入队。工作进程已认领或完成时，迟到重试返回 409，任务状态不回退。 | [PG](../../tests/integration/test_review_knowledge_concurrency.py) |

### 阶段 3　多轮检索、输入预算与租户隔离（10 项）

默认回放、提前断流和旧执行者竞争分别暴露了历史授权、未启动任务收口和计数问题。历史、流式回放、读取预算三批复测分别通过 17、19、12 项。熔断按进程隔离，并行许可约束同一活跃执行图。物理次数已预扣而进程在发送前退出时，可能少用一次额度。

| 编号 | 主要修复 | 验证结果 | 测试入口 |
|---|---|---|---|
| K1 · P1 | [41bb08a5](https://github.com/lijihao-0804/AgentHub/commit/41bb08a5b5bb7b61f1ffff671fbe866718e8bd04) | HTML、DOCX、PPTX 和 XLSX 单独及混排时保留受准许位置字段。引用错配和投影失败与零命中分开。 | [单测](../../tests/unit/test_k1_office_projection.py) |
| C1 · P1 | [41bb08a5](https://github.com/lijihao-0804/AgentHub/commit/41bb08a5b5bb7b61f1ffff671fbe866718e8bd04) | 送入历史规划的记忆标有 `UNTRUSTED`。空、单条和多条在预算内均通过，真实超限、身份错位或条目丢失仍阻断。 | [PG](../../tests/integration/test_c1_history_memory_pg.py) · [单测](../../tests/unit/test_c1_history_memory.py) |
| L1 · P1 | [41bb08a5](https://github.com/lijihao-0804/AgentHub/commit/41bb08a5b5bb7b61f1ffff671fbe866718e8bd04) | 默认、紧凑及选择器各运行两轮，历史独立登记和重新授权。撤权或文档删除后新模型调用为 0，混合 TXT 与 HTML 保留两项引用。 | [PG](../../tests/integration/test_history_rag_pipeline_m3.py) · [单测](../../tests/unit/test_review_history_rag_projection.py) |
| C3 · P2 | [41bb08a5](https://github.com/lijihao-0804/AgentHub/commit/41bb08a5b5bb7b61f1ffff671fbe866718e8bd04) | 工具参数用同一套稳定编码。汉字、英文、嵌套及转义内容在准入临界点与网关文字一致。 | [单测](../../tests/unit/test_c3_tool_argument_budget.py) |
| C2 · P1 | [90d9421c](https://github.com/lijihao-0804/AgentHub/commit/90d9421cde690dee540f51dcac301241c8fd49c2) | 按辅助调用自己的输出预留重算冻结上限。部署或工作区容量不足时路由、拆题和选择均在派发前降级。 | [单测](../../tests/unit/test_c2_auxiliary_input_limits.py) |
| K5 · P2 | [90d9421c](https://github.com/lijihao-0804/AgentHub/commit/90d9421cde690dee540f51dcac301241c8fd49c2) | 发布值传到实际选择器。按跳互补关闭与开启分别调用 1、2 次，顺序及引用保留。实验策略未开放发布。 | [单测](../../tests/unit/test_k5_published_per_hop.py) |
| G1 · P1 | [dad11fd6](https://github.com/lijihao-0804/AgentHub/commit/dad11fd683b983aa9c5afb2e4b984bbacd37aae0) | 同名模型下一个工作区连续三次限流，另一工作区仍可发送。覆盖半开探测、路由故障与状态淘汰。 | [单测](../../tests/unit/test_review_model_circuit.py) |
| G2 · P1 | [dad11fd6](https://github.com/lijihao-0804/AgentHub/commit/dad11fd683b983aa9c5afb2e4b984bbacd37aae0) | 头部、首帧、中途和正常结束都归还名额。未启动的本地任务有唯一可重放终态，已入队任务不误取消。 | [PG](../../tests/integration/test_review_sse_unstarted_pg.py) · [单测](../../tests/unit/test_review_run_admission_asgi.py) |
| G4 · P2 | [dad11fd6](https://github.com/lijihao-0804/AgentHub/commit/dad11fd683b983aa9c5afb2e4b984bbacd37aae0) | 版本和线程的同步、流式创建饱和时均在鉴权、数据库和排队前返回 429，只读跟随可用。 | [单测](../../tests/unit/test_review_run_admission_asgi.py) |
| M2 · P1 | [90d9421c](https://github.com/lijihao-0804/AgentHub/commit/90d9421cde690dee540f51dcac301241c8fd49c2) | 父子共享实际读取次数和并发许可。覆盖双 Worker、单槽、缓存命中、旧执行者，以及陈旧状态并发争用最后两次读取额度。 | [单测](../../tests/unit/test_m2_run_read_budget.py) · [PG](../../tests/integration/test_review_read_budget_pg.py) |

### 阶段 4　工具发布、路由与委派（6 项）

真实发布及工具调用 51 项、审批与共享读取 33 项、跨阶段复查 38 项分别通过。使用模拟发现结果检查四个 MCP 目录的 31 个工具，未修改运行中的真实目录。无法安全封闭的动态参数定义会被拒绝。M5 在缓存未命中时注入修订错配。

| 编号 | 主要修复 | 验证结果 | 测试入口 |
|---|---|---|---|
| T3 · P2 | [313078cb](https://github.com/lijihao-0804/AgentHub/commit/313078cb30c41eec5eb6a3c0b7038e955d5f80ec) | 普通对象、本地根引用和 `allOf` 走发布、模型声明、审批和真实 READ 校验。合法输入仅送一次，多余字段被拒，无法安全封闭的定义拒绝发布。 | [PG](../../tests/integration/test_review_tool_publication_pg.py) · [单测](../../tests/unit/test_review_effective_input_schema.py) |
| T4 · P2 | [313078cb](https://github.com/lijihao-0804/AgentHub/commit/313078cb30c41eec5eb6a3c0b7038e955d5f80ec) | 新发布拒绝占用 `search_thread_history`。有无线程时旧 MCP 工具均按冻结修订分派，只有受信定义能读取历史。 | [单测](../../tests/unit/test_t4_thread_history_binding.py) · [PG](../../tests/integration/test_review_tool_publication_pg.py) |
| T5 · P2 | [953a78d9](https://github.com/lijihao-0804/AgentHub/commit/953a78d96ee5fd1b49dbb91ebafbde759a4d63bd) | 三项文献写工具的导入要求统一为 `WRITE / HIGH / ALWAYS`，模拟发现走真实导入校验。验证重复导入、缺项和治理漂移的退出码。 | [单测](../../tests/unit/test_t5_bootstrap_literature.py) · [单测2](../../tests/unit/test_support_commerce_mcp_e2e.py) |
| M3 · P2 | [4efa7f0a](https://github.com/lijihao-0804/AgentHub/commit/4efa7f0a85124174d8751483afe747d6a635ec93) | 共享读取超时清理对应等待项。跟进请求可读，已结算子任务不重放，父级取消能传递，模型发送未知仍阻断。 | [PG](../../tests/integration/test_review_shared_read_recovery_pg.py) · [单测](../../tests/unit/test_m3_shared_read_cancellation.py) |
| M4 · P2 | [4efa7f0a](https://github.com/lijihao-0804/AgentHub/commit/4efa7f0a85124174d8751483afe747d6a635ec93) | 同一版本开启互补选择，普通 MCP 读取在直调、双 Worker 下均可达，内置嵌套选择受限。实际读取总量仍受 M2 约束。 | [PG](../../tests/integration/test_review_delegated_publication_pg.py) · [单测](../../tests/unit/test_m4_research_selector.py) |
| M5 · P2 | [4efa7f0a](https://github.com/lijihao-0804/AgentHub/commit/4efa7f0a85124174d8751483afe747d6a635ec93) | 缓存未命中时注入修订不一致，父子均保留原始错误码，工具派发和父模型追加调用均为 0。覆盖普通可恢复错误与未知结果优先。 | [单测](../../tests/unit/test_m5_research_terminal_errors.py) · [PG](../../tests/integration/test_review_delegated_publication_pg.py) |

### 阶段 5　事实核验、研究偏好与流式链路（4 项）

首次复查发现，直接恢复成员权限会扩大较窄的请求权限，且订阅端可能在执行权释放之前收到结束通知。前者在三种历史检索配置上失败，后者在四种流式路径上失败。改为取权限交集并在释放执行权后通知，相关 38 项集成用例通过。保留旧数据允许的标签类型，v2 无法解释的标签记为 `INCONCLUSIVE`。

| 编号 | 主要修复 | 验证结果 | 测试入口 |
|---|---|---|---|
| E5 · P2 | [72d1b677](https://github.com/lijihao-0804/AgentHub/commit/72d1b6778fb38c2d42fbbc99cc4125f8b78899e5) | SciFact 合成样例经导入、驱动、落库与重放。模型收到声明和文本证据，未收到期望标签。v2 正反例依次得 1、0，旧版 v1 原样重放仍为 0、0。 | [PG](../../tests/integration/test_review_fact_check_pg.py) · [单测](../../tests/unit/test_review_fact_verification.py) |
| G5 · P2 | [d19fbfa7](https://github.com/lijihao-0804/AgentHub/commit/d19fbfa748e9d3214fa6a61a39df12ee32e55281) | 本地、首次队列消费和审批恢复均把 Run 的 `biomed` 传给工具。空偏好不借用请求值，成员撤权后不派发，首次执行保留请求的权限限制。 | [PG](../../tests/integration/test_review_research_profile_pg.py) · [单测](../../tests/unit/test_g5_run_actor_context.py) |
| G6 · P2 | [357f5ff7](https://github.com/lijihao-0804/AgentHub/commit/357f5ff76fc4c6b576fb37b5c5cb529d2654c26d) | 引用问答、Wiki 问答和冲突审查共 12 组 HTTP 对照。限流 429 附 `Retry-After`，费用超限 429，未知 409，供应商不可用 503。未知编译结果不重投。 | [单测](../../tests/unit/test_review_qa_quota_api.py) · [单测2](../../tests/unit/test_g6_model_service_errors.py) |
| G7 · P2 | [55e3f4f8](https://github.com/lijihao-0804/AgentHub/commit/55e3f4f8033099d78d3ded347e30d3dacd9f93a9) | 真实 SDK 与合成 HTTP 字节流核对终帧。文本后静默断流、传输异常和缺终帧的工具片段均不能完成。可见增量后不切备用，有其他完成证据时允许空结束原因。 | [单测](../../tests/unit/test_review_sdk_stream_http.py) · [PG](../../tests/integration/test_review_stream_gateway_pg.py) · [单测2](../../tests/unit/test_g7_litellm_stream_end.py) |

## 架构与上线边界

- `2e048500` 收窄契约导入的依赖，`d8c301ff` 将学科目录放到知识包并保留旧入口。[冷导入测试](../../tests/unit/test_review_cold_contracts.py)在新解释器中检查应用服务没有被提前加载，原包导出仍兼容。
- 流式完成判定与 SDK 版本有关。详见 [G7 的原始事件、误判样例和修复后验证](review-stream-contract-468f4c82.md)。检索改动同步到 [RAG 进度](AGENTHUB_RAG_PROGRESS.md)，未做召回率、模型质量或吞吐量比较。
- 部署时先由迁移流程运行 `alembic upgrade head`，再启动同一构建的 API 和 Worker，并核对实际构建标识。新增 [0099](../../migrations/versions/0099_approval_dispatch.py) 记录审批已开始派发的时间，[0100](../../migrations/versions/0100_run_physical_reads.py) 持久化 Run 实际读取预留次数。两项迁移已在临时数据库执行。既有记录的空时间不能证明没有发送，旧 Run 在迁移前的实际读取次数也无法追溯。
- 发布前需单独核对现存未决写动作及实际部署环境。保持 `UNKNOWN_OUTCOME` 到 `NEEDS_ATTENTION` 的映射，未确认的写入禁止自动重试。此次验证未修改生产开关或合并主分支。
