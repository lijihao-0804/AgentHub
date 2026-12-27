# 用户隔离与历史审阅复核

**结论截至 `37a5dd3c`。** [103 条明细](review-status.csv)中，78 条维持修复，23 条受限，1 条需按设计判断，1 条架构待办。本次没有新增整条关闭。历史 16 个 P0 中，12 个在代码或原配置约定内已修，4 个仍受限。**生产工作区 RLS 与正式评测中断恢复仍各有一道发布门槛**，两者来自后续验收，不与 16 项相加。

收尾增量见[中断恢复与工作区复验](recovery.md)。补记需要原冻结计划及受信回执。本项没有改变历史整条问题的分类。

## 口径与变化

从[历史台账](../agenthub-remediation-20261227.md)逐行取 16 个阻断项、31 个跨模块项、50 个模块项和 6 个架构项。P0 保留编号，其他用原审阅行号 L 标识。复合项按整行判断。原稿的估算数和路线图重复项不进入分母。对照历史本地验收点 `98066ebc` 至本次基线的 67 个提交，逐项核对受管入口。CSV 中 16 行的主入口文件有变化，这只反映该文件的差异，不能据此推断全部依赖是否改变。

| 历史结论 | 本次有子项复测 | 仅静态 | 当前合计 |
|---|---:|---:|---:|
| 修复 | 39 | 39 | 78 |
| 受限 | 13 | 10 | 23 |
| 核实 | 0 | 1 | 1 |
| 待办 | 0 | 1 | 1 |

“修复”沿用既有整改范围，仅静态的行没有重新执行对应测试。“已复测子项”仅覆盖 CSV 所列场景。一项测试可支撑多行。以下变化影响判断。

- `1863b42a` 将[动作确认与用量核对](../../../packages/approvals/service.py#L1344)分开。动作成功不能清掉待核费用，缺终稿也不能重新写入。P0-04 保持修复。
- `9020997f` 限制写后角色刷新，[复测](../../../tests/unit/test_review27_team48_dispatch.py)覆盖撤权与权限变化。`d5bca5ab` 保留 MCP 导入快照，[复测](../../../tests/unit/test_review27_team56_mcp_import.py)覆盖重复导入与冲突。导入防重不能替代接收端的跨实例防重。
- `642e314d` 收紧语音派发前补偿与迟到用量核对。`84cd3a6c` 把完整材料重新绑定到当轮。两项均有本次单测。前者没有统一所有业务账本，后者不能证明外部仓库当前授权。
- P0-15 原“连续 30 次跳过”已中断，[工作流](../../../.github/workflows/ci.yml)仍有推送和合并请求入口。67 个提交中 `1291408d`、`b2069d47`、`37a5dd3c` 使用 `[skip ci]`，仅涉及 README 与 docs，含一份复算脚本。没有核验远端强制检查，不能声称基线全量 CI 通过。

## 九项重点与剩余条件

| 项目 | 当前保护和未完成条件 |
|---|---|
| 1 · 历史 P0 | 已修 01–07、09、12–15。08、10、11、16 受限，分别见本表第 2、3、8 项。01、02 的代码修复须配合第 7 项现场验收。 |
| 2 · Vector GC | [盘点](../../../packages/knowledge/vector_gc.py#L119)即使摘要相符仍返回 `apply_disabled`。[Worker](../../../apps/worker/tasks/vector_gc.py)只预览。先让新引用、在途索引写与删除共享同一代次检查，再用合成并发验证任一引用变化即中止。未执行物理删除，不能声称已释放空间。 |
| 3 · 预算及跨币种 | [语音](../../../packages/voice/ledger.py)与[运行](../../../packages/agent_runtime/run_budget_ledger.py)分别留账。原币分项保留，不能把 CNY 直接算入 USD 上限。无价选择器不作已计费调用。Memory、Wiki、摘要、重试与小时汇总仍需按请求、来源、价格快照、币种逐笔核对。缺回执保留未知，按[人工核账入口](../../../scripts/reconcile_case_budget.py)处理适用类型。 |
| 4 · MCP 跨实例 | [接收端](../../../packages/mcp/auth.py#L227)在实例内消费 nonce。L178 保持受限。改为共享存储原子登记受众、密钥版本与 nonce，期限覆盖签名有效期。用两个实例并发验收仅一次准入，存储不可用时拒绝。业务动作幂等仍独立。 |
| 5 · 语音隔离 | [面板](../../../apps/api/voice_interview.py#L80)保留进程内状态，错实例拒绝，需粘性路由。[授权](../../../apps/api/voice_access.py#L143)仅在有停止监听的连续音频上短时复用，窗口 200 毫秒，终态重验。L201、202 仍缺跨进程连续性和数据库异常时的即时收口。 |
| 6 · 正式评测中断 | [正式运行器](../../../packages/evaluation/runner.py#L417)已有租约和案例恢复，[Worker](../../../apps/worker/tasks/evaluation.py#L184)按旧代次处理可核对的单轮审批。[恢复计划](../../../packages/evaluation/statistics/recovery_plan.py#L67)仍是只读函数，未见 apps 或 packages 调用该函数。现有案例认领不等同于逐次外部请求的原子认领。 |
| 7 · RLS 与角色 | [Close33](../close33/README.md#L76)最后记录生产总开关关闭。应用校验、专库与角色策略存在，不能代替强制生效验证。独立验收见下。 |
| 8 · 历史环境 | `ce76a440` 固定 [0112 迁移作用域](../../../migrations/versions/0112_knowledge_retention.py)。历史盘点的 194 个非模板库中 57 个仅名字符合且当时空闲，不代表可删除。按[升级手册](../../deployment/review27-upgrade.md)核对所有者、版本、卷与回退副本，未重新盘点现场。 |
| 9 · 架构与大模块 | L219、223 受限，L222 待办，L225 保留设计判断。[运行服务](../../../packages/agent_runtime/runtime_service.py) 3,216 行，[评测运行器](../../../packages/evaluation/runner.py) 2,420 行。先固定历史读回、发布和恢复契约，再分别抽离派发与结算。行数只用于定位，通用 REST、POLICY 需另定合同。 |

### 正式评测的停止和恢复条件

[Close30](../close30/TODO.md#L21)提出中断防重，[Close31](../close31/README.md#L37)提供离线核对。[Close32](../close32/README.md#L19)六批 996 个位置中 995 次有用量，1 次未决，0.05 元已含在预占内。后续批次回执齐全不能替这笔销账。本次未接触题本、未重新曝光。

下一步沿用正式运行器，用合成案例逐段中断。冻结计划、数据库身份、执行键、请求及结果摘要独立核对。仅明确未发的 `UNSENT` 在实时账本原子认领后可派发。预占、已派发、缺账本或计量失败先停下核账。已返回但无计量时保留回执，禁止重发。已计量但缺结果时只从可信记录修复。已保存未评分时只补评分，已评分只读回。摘要冲突冻结整批。核验每槽实际调用、计量、评分与[曝光记录](../../../tests/integration/test_eval_holdout_enforced_p3.py)均不重复，开发模式曝光为零。`COMPLETE` 只表示摘要相符且已保存。

## 用户隔离的证据边界

下表分开看工作区和工作区内个人。生产数字均来自历史合成账号，不代表本次在线复测。最近记录的专服为 `a2657ff1`，站点为 `93d81d2c`。专服版本至本次基线的 apps、packages、migrations 无文件差异，不推断当前机器配置。

| 边界 | 已核对的控制 | 证据与缺口 |
|---|---|---|
| 用户与工作区 | [成员接受邀请](../../../packages/control_plane/services.py#L193)与工作区授权分开。站点通过服务身份访问，[会话绑定](../../../packages/threads/coach_binding.py#L39)同时核对工作区、调用者、业务主体、Agent 和会话。 | [绑定复测](../../../tests/unit/test_coach_binding.py)覆盖归属错位、幂等及撤销墓碑。工作区级 RLS 无法单独区分同一工作区的学习者。 |
| GitHub 私库 | [边界合同](../../deployment/coach-privacy.md#L163)由 IF 管理 GitHub App 同意、仓库和版本、只读 MCP 及权限复核。平台只使用用户确认材料。范围摘要参与请求身份。 | 本次不访问 GitHub。无范围摘要时相同摘录无法独立判别换库，平台须收到站点撤销才能感知授权变化。 |
| 项目、简历与学情 | [当轮材料](../../../packages/agent_runtime/turn_material.py#L79)在绑定、准备、恢复时核对项目原始事实。[学情证明](../../../apps/api/coach_learning.py)另限主体、会话和有效期。合同要求原始文档留在站点。 | [来源复测](../../../tests/unit/test_project_binding_source.py)拒绝同投影换来源，[并发复测](../../../tests/unit/test_coach_material_isolation.py)检查取消和上下文释放。没有读取用户原文。 |
| 跨号、跨会话与历史 | [请求预留](../../../packages/threads/coach_requests.py)和绑定共同限制复用，撤销时[停止订阅](../../../apps/api/coach_revocation.py#L175)。 | [Close32](../close32/release.md#L21)两批跨号历史和状态各 20 次均 404，4 次同键重放无新增运行或扣额。跨会话结论限本次绑定单测，不拿跨号次数代替。 |
| 登录、重放与缓存 | 授权失效后拒读，导出按工作区复核并禁用缓存。[单连接池导出测试](../../../tests/integration/test_close31_rls.py#L94)要求合法 200、错区 404、降权 403、移除成员后 404。 | [Close33](../close33/README.md#L91)异号历史与请求号各 4 次均 404，原键重放 2 次无新增扣费，4 条绑定撤销，2 账号停用，旧登录 14 次均 401。必要审计仍保留。 |
| 音频、转写与临时会话 | [语音合同](../../deployment/voice.md)限制指标内容，音频、转写与业务原文不得进入指标。面板按线程维护，重新交付前校验绑定。 | [访问复测](../../../tests/unit/test_voice_access.py)覆盖错连接、删除、超时和持久复核。未核验真实设备、第三方留存或故障转移。 |
| 评测与业务 | [审批](../../../packages/approvals/service.py#L65)查询先排除评测，驱动需核对工作区、执行人及租约。 | [评测复测](../../../tests/unit/test_review27_team17_evaluation.py)覆盖撤权和单次等待回收。旧缺绑定、多步与互动执行不可套用单次回收。 |

[Close33 隔离复测](../close33/README.md#L75)首批 19/22，三条流提前结束，新环境同断言 22/22。缺逐请求时钟，根因未定。若再现，记录脱敏的授权检查耗时、异常类型、终态及重放增量，不放宽授权窗口或自动重发。

## 独立 PostgreSQL 与 RLS 验收

[Close31](../close31/release.md#L11)临时库两套 23 项通过。[Close33 备份记录](../close33/README.md#L95)还原比对 113 表、207 策略，两个成员策略表达式曾需在临时库重放。这个数量统计全库对象。[角色手册](../../deployment/workspace-rls.md)的 100 个工作区关系包括 97 张普通表、2 张引导表和 1 张小时表，另有 3 张检查点表。两种口径不可计算覆盖率。

以下为主线程独立复测入口，本次 466 项不含独立 PG 结果。仅在隔离测试机使用本机已缓存的 PostgreSQL 16 Alpine 和 Redis 7 Alpine 镜像。各组分别确认退出码和跳过原因。PowerShell 无配置文件会话从仓库根运行。

```powershell
$env:AGENTHUB_TEST_RLS_DOCKER = '1'
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -ra tests/integration/test_workspace_rls.py tests/integration/test_close31_rls.py tests/integration/test_review27_team18_vector_gc_rls.py tests/unit/test_workspace_rls_composition.py
$env:AGENTHUB_EVAL07_DOCKER = '1'
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -ra tests/integration/test_eval_online_worker_rls.py tests/integration/test_eval_celery_delivery.py -k rls
```

1. 用[独立角色夹具](../../../tests/integration/test_workspace_rls.py#L41)验证 0091 往返、升级至 head、非法角色和缺策略拒启。另在受控隔离库运行[保留约束往返](../../../tests/integration/test_review27_team27_retention_pg.py#L227)，其中迁移用例只使用独立回环管理员环境变量 `AGENTHUB_TEST_ADMIN_DATABASE_URL`。应用进程不建表。
2. 在隔离恢复副本由迁移所有者执行升级与 [checkpoint 初始化](../../../scripts/bootstrap_checkpoint.py)。逐表比较策略表达式、适用角色、强制标记与授权。API 使用 workspace 角色，Worker 另分 control 查询归属和 worker 执行维护，两者不得交给 API。运行角色无所有权和绕过权限。核实小时表失效、检查点、盲审及全局语音计数权限。
3. 按[启停手册](../../deployment/workspace-rls.md#L116)模拟排空流量、暂停生产者与 Beat。已升级的库使用事务内 `set_enforcement`，再同步启用进程配置并重建池。以双工作区、同区不同主体和单连接轮换验证合法读写、降权、撤销、审批恢复、导出、小时任务、[向量预览](../../../tests/integration/test_review27_team18_vector_gc_rls.py)与[队列恢复](../../../tests/integration/test_eval_online_worker_rls.py)。要求跨区数据零返回、合法任务零缺失、重投不重复结算。
4. 在副本注入切换中止并验证事务回滚，再演练已启用后的退回。排空后由所有者关闭强制策略，恢复匹配的原角色与进程配置，重启连接池并重复授权检查。任一权限、策略、回退结果不符均停止切换，不用提权连接兜底。需另行批准生产变更。

## 本次验证与滚动更新

使用项目虚拟环境 Python 3.12.10、pytest 8.4.2，禁用字节码和 pytest 缓存。以下四组文件互不重叠，均退出 0，合计 **466 项通过**，出现 Starlette 依赖弃用提示。未跑全量 CI、生产操作、外部模型或正式留出。文件在 `tests/unit`，下表省略 `test_` 与 `.py`，数字开头的名称另加前缀 `review27_team`。

| 批次 | 通过 | 入口 |
|---|---:|---|
| 1 | 116 | eval_recovery_plan、5_voice、13_billing、1_approvals、18_vector_gc、4_vector_gc、9_mcp 仅选 `test_team9_fresh_signed_context_and_scoped_profile` |
| 2 | 167 | coach_binding、coach_material_isolation、voice_access、3_memory、17_evaluation、48_dispatch、project_binding_source |
| 3 | 123 | intent27_boundaries、11_runtime、24_stream、10_online、10_gates、20_boundaries、56_mcp_import |
| 4 | 60 | team8_tenancy、2_runtime、17_artifacts、10_observability、10_ticket_scope、47_summary_review |

后续按原编号更新同一行。保留历史结论，变更基线、验证方式、覆盖范围及受管证据。新增的独立库结果注明版本、隔离条件、通过与跳过，不能替代现场启用证据。全项限制满足后才改结论，并按唯一编号重算分组。
