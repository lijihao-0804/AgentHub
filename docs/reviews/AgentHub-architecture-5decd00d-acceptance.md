# AgentHub 模块化单体架构验收

基线 [5decd00d](https://github.com/lijihao-0804/AgentHub/commit/5decd00d738e330d25d06dffe526d52a83b8d9b2)。按 A 至 E 顺序推进 24 项，阶段内按写入所有者并行。沿用[原 38 项的验收](AgentHub-review-468f4c82-acceptance.md)和[二轮复核](AgentHub-review-468f4c82-second-audit.md)。本轮新增发现另列，保持原编号和原验收时点。未拆服务，未增加数据库迁移、发布开关或线上依赖。

## 结构结果

[依赖检查](../../scripts/architecture_dependencies.py) 对基线 Git 树和交付源码使用相同 AST 规则。保留包级导出，跳过显式类型检查分支，全图保留函数体。第二种口径去掉函数体，不能替代新进程测量。

| 口径 | Python 文件 | 包 | 包间边 | 双向对 | 包间导入点 | 最大分量 |
|---|---:|---:|---:|---:|---:|---:|
| 基线全图 | 486 | 18 | 110 | 30 | 973 | 16 |
| 交付全图 | 509 | 18 | 104 | 24 | 987 | 14 |
| 基线去函数体 | 486 | 18 | 102 | 22 | 914 | 16 |
| 交付去函数体 | 509 | 18 | 100 | 20 | 953 | 14 |

两种口径均未新增包间边。全图删除 Runtime、Tools、Approvals、Threads 到 Evaluation 的四条边，原 19、9、3、3 处均归零。Core 到 Control Plane 的 4 处、到 Knowledge 的 1 处也已消除。去函数体口径删除 Runtime 到 Evaluation 和 Core 到 Control Plane。Knowledge 到 Apps 保持为零。Feedback 在大环外，仍通过两处导入使用数据集模型和服务。

增加了显式契约与校验调用，总导入点增加 14 处。Evaluation 到 Runtime 从 52 处增至 58 处，第二阶段的 56 处见[逐点清单](ARCHITECTURE_EVALUATION_DEPENDENCIES.md)。收尾增加 `evaluation/cancellation.py` 的 AgentRun 类型与 `cancel_locked_wait`。评测持有实验与案例事务，调用 Runtime 关闭已核验的等待，审批域处理未决决定。没有在评测模块中自行推进图或给审批写回执。

两张图中 Core、Evaluation、Feedback、Agent Templates 各自为单包分量。其余 14 个包为 `agent_runtime, approvals, artifacts, control_plane, handoffs, knowledge, mcp, memory, model_gateway, observability, support, threads, tools, wiki`。其中有保留的契约引用，也有实际跨包调用。具体见[网关观测、Memory 治理及导出决策](ARCHITECTURE_CONTRACT_DECISIONS.md)和[状态所有权](ARCHITECTURE_STATE_OWNERSHIP.md)。本轮没有消除全部包间环。

| 新解释器入口 | 基线模块数 | 交付模块数 | 说明 |
|---|---:|---:|---|
| tools.contracts | 10 | 12 | 共用 Core canonical JSON，增加 canonical 子包及 json_hash，不加载工具执行器 |
| observability.contracts | 3 | 3 | 保留空实现 |
| evaluation.models | 6 | 6 | 不拉起裁判、策略或实验服务 |
| agent_runtime.runtime_service | 264 | 247 | Evaluation 模块从 25 降至 0，应用装配仍按职责引入适配器 |

[独立进程模块清单](AgentHub-architecture-5decd00d-imports.json)只统计 `packages.*`，每个入口使用独立解释器。模块数仅作趋势，验收看禁止加载项、公开对象身份、可达性与实际调用。

## 24 项交付与回退单位

每行列出负责提交与生产路径，测试名省略 `test_` 和扩展名。U 对应 [tests/unit](../../tests/unit)，I 对应 [tests/integration](../../tests/integration)。按提交回退时须遵守文末的依赖顺序。跨行复用的测试不重复累计。

| 项 | 提交 | 生产入口或检查点 | 正例与拒绝路径 |
|---|---|---|---|
| A01 | `62a6ad66`、`b9b7df0f` | [静态图](../../scripts/architecture_dependencies.py) | U/architecture_dependencies 比较绝对、相对、导出、函数体和类型分支，新增反向边可定位到文件、行及最短回路 |
| A02 | `62a6ad66`、`b9b7df0f` | [独立解释器](../../tests/unit/test_review_cold_contracts.py) | 检查公开对象同一性，错位导出、缺项、加载具体服务会失败 |
| A03 | `62a6ad66`、`3a5e622e` | [常规装配](../../apps/agent_run_composition.py)、[评测 Worker](../../apps/worker/tasks/evaluation.py) | U/arch_entry_composition、arch_eval_composition、arch_run_composition 验证真实实例、首次和恢复，评测不自动学习 |
| A04 | `62a6ad66`、`363dcffb` | [写入与提交矩阵](ARCHITECTURE_STATE_OWNERSHIP.md) | U/arch_transition_baseline 与 I/r8_run_boundaries、r8_eval_cancel 对照失权、取消、重复消息 |
| B01 | `9835c03b`、`382e1240` | [应用装配](../../apps/run_policies.py)与六类消费方契约 | U/arch_run_governance、arch_composition_guards 对照普通与评测来源，缺少策略不得按线上请求派发 |
| B02 | `9835c03b`、`382e1240` | [发布资格](../../packages/evaluation/release_adapter.py)与 [Runtime 激活](../../packages/agent_runtime/release.py) | I/agent_release_activation、eval_activation_negative_ic17 对照幂等激活、变更证据与不可用决定，同一事务复核 |
| B03 | `18cc688e`、`382e1240`、`2d3c83a3` | [来源及试点](../../packages/evaluation/run_adapter.py)、推理与委派 | I/support_pilot_total_budget、case_budget_worker 和 U/arch_delegation_guards 核对首次与恢复预留、绑定消失、未决费用 |
| B04 | `9835c03b`、`382e1240` | [价格查询](../../packages/evaluation/pricing_adapter.py)、摘要服务 | U/summary_snapshot_pricing、I/summary_budget_bridge_m4、summary_dispatch_security_m4 核对生效顺序、快照重放和旧 owner 失权 |
| B05 | `382e1240`、`71bcec55`、`d5ad63d7` | [工具策略](../../packages/evaluation/tool_adapter.py)、Tools 两类执行器与独立脚本 | 真实 READ、模拟与拒绝、绑定合成工单的已批写、同名 MCP 分离。I/r8_alias_resume、case_budget_worker、eval_dispatch_permit_v21g |
| B06 | `9835c03b`、`382e1240` | 审批、线程 API 和审批通知 Worker | U/arch_approval_evidence、arch_thread_protection 覆盖错执行者、凭据缺失与保留证据保护 |
| B07 | `de6fc356`、`57f4ced3`、`af0dcc7d` | [反向调用清单](ARCHITECTURE_EVALUATION_DEPENDENCIES.md)与 Runtime 交互状态服务 | U/arch_interactive_transitions 和 I/arch_cancel_settlement 核验接管、边界及已发生用量，不另建评测运行器 |
| C01 | `d5ad63d7` | [锁内转换规则](../../packages/agent_runtime/run_transitions.py) | U/arch_run_transitions、arch_approval_receipts 分开测试决定、认领、执行者、租期、回执与未决子任务 |
| C02 | `d5ad63d7`、`e76861ee` | [租约](../../packages/agent_runtime/graph/execution_lease.py)、运行服务与普通 Worker | I/r8_run_boundaries、r8_multi_terminal_pg，旧执行者不能完成，误投保留原等待，重复任务不重复收口 |
| C03 | `d5ad63d7`、`e76861ee` | [审批服务](../../packages/approvals/service.py)、图节点、ActionRuntime | U/arch_dispatch_fence、I/review_dispatch_authority 核对一次许可，未发送与已发送但丢回执分流 |
| C04 | `363dcffb`、`e76861ee` | [协调恢复](../../packages/approvals/reconciliation.py)与人工确认 | [五个中断窗口](ARCHITECTURE_CRASH_WINDOWS.md)，I/r5_reconcile_replay_pg、U/arch_recovery_guards 核对双路径收口和事件去重 |
| C05 | `1e072a28`、`af0dcc7d` | 知识快照、实验冻结、预算账本及 [取消结算](../../packages/evaluation/cancellation.py) | I/arch_snapshot_rollback、arch_budget_rollback、arch_requeued_cancel、r8_knowledge_lock_wait 验证外层回滚、重排队、重放、锁等待跨租期 |
| D01 | `2b34bdb0` | [认证实现](../../packages/control_plane/auth.py)及注册、登录、刷新、登出 API | U/arch_auth、I/auth_token_revocation 核对正常调用、失效用户、令牌重用、单端及全端撤销 |
| D02 | `2b34bdb0` | [证据上限](../../packages/core/evidence_limits.py)、Settings 与兼容导出 | U/arch_evidence_limit 接受 1999、2000，启动时拒绝 2001 |
| D03 | `4713ad40`、`2c163362`、`2d3c83a3` | [历史授权](../../packages/agent_runtime/context/history_authorization.py)、[间接引用](../../packages/agent_runtime/context/indirect_history.py)、记忆、知识、工具与网关 | U/arch_wire_projection、arch_memory_projection、arch_context_authorization，I/history_rag_pipeline_m3、arch_linked_history 验证原始位置、正文、当前权限和编码 |
| D04 | `3a5e622e` | [发布与解码共用字段](../../packages/agent_runtime/spec_fields.py)、检查点适配器 | U/arch_frozen_contract、arch_frozen_replay 与 I/arch_published_consumers 对照历史 v1、同一版本跨入口、Wiki 撤权、快照替换、工具修订、研究偏好和读取额度 |
| D05 | `1e9508d8`、`4713ad40` | [保留决策](ARCHITECTURE_CONTRACT_DECISIONS.md)与 Memory 到期规则 | U/arch_contract_exports、memory_governance 核对冷导入、观测故障降级、到期即排除 |
| E01 | `b9b7df0f` | [快速检查](../../.github/workflows/ci.yml)在 Celery 启动前执行 | 18 包最低清单、新包参与可达性、六条反向边、导出和漏注入反例。两张图均无目标回路 |
| E02 | `e76861ee`、`af0dcc7d`、`6b02d981`、`2d3c83a3` | 原五组组合、二轮增补、G1–G7 与 E6 | 定向 Python、PostgreSQL 与 Web 的范围见下，保留初次失败与修正 |
| E03 | 本报告所在提交，产品截至 `2d3c83a3` | 本表、模块清单与 [RAG 记录](AGENTHUB_RAG_PROGRESS.md) | 文件白名单、工作区、差异与凭据模式检查。远端分支提交另由 Git 核对 |

## 功能结果与负面记录

采用合成数据、脚本网关和本机临时 PostgreSQL。下面的批次有重叠，数字只表示各次退出码为 0 的测试范围。完整 CI、真实供应商、真实留出集、线上部署、双机恢复、长测和压测均不在本次范围。CI 工作流在本机验证了对应命令，未把 GitHub Actions 远端结果计入。

| 阶段 | 实际通过的代表批次 | 初次失败或边界 |
|---|---|---|
| A | 单测 31，隔离 PG 25 | 基线保留原有回路，使用负例证明检查有效 |
| B | 单测 334，入口补测 52，隔离策略 40，预算和审批定向 PG 7 | 早期预算清单不识别已冻结测试实例。摘要用例曾期待旧执行者覆盖接管结果，修正为原错误仍可见、旧 owner 不得改状态。一次合并批次超时退出 1，临时容器已清理，改用分批及定向复验，不计该次通过 |
| C | 单测 263。PG 事务 19、状态与恢复 22、中断 4、跨入口 10 | 首轮 22 例中 6 例失败，认领上下文提前退出、租约过期改写原等待。修正后整批通过。旧模拟发送改用真实许可消费点 |
| D | 契约 271、历史及绑定 87。认证、发布和 Wiki 等 17 个首轮通过，另 1 个历史夹具修正后通过，最终跨入口 PG 12 | 手工替换知识绑定时未同步工具快照。夹具改用发布器同一投影，矛盾规格仍拒绝。恢复时两个绑定类型退化为字典，已补精确类型白名单和往返验证 |
| E | 快速检查 75、五组单测 477，结算及派发两批 PG 各 25。最终合并单测 888、PG 30。Web 回归 9 组退出码全部为 0，另跑盲审 3 项通过 | 新反例见下。间接来源第一版在文本校验与位置映射联调时误拒合法记录，改用实际摘录摘要并重新通过授权与撤权两条分支 |

### 组合复查与新增发现

1. R1、R4、T1、T2 对照取消发生在认领前、消费前、外部发送后。已证实未发的动作可取消，可能已发送的动作不自动重发。使用 I/review_dispatch_authority、U/mcp_review_t1_t2_dispatch。
2. R2、R3、R5、M1 对照审批中断、可信回执、重复人工结论及未知委派。使用 I/arch_crash_windows、r5_reconcile_replay_pg、U/r8_approval_recovery、m1_research_dispatch_identity。
3. E1–E4、K2 对照构建、指标可比性、费用、曝光和冻结。使用 I/e1_worker_build_pg、e2_cost_gate、e3_runtime_recovery_pg、e4_wiki_variant_worker_pg、k2_snapshot_transaction、r8_eval_cancel。E6 另跑 I/eval_run_blind_review、U/eval_run_blind_model 和前端直达盲审入口。
4. C1、C2、L1、L2、K1 对照初次命中私有记忆、两轮混合文档、超限拒绝与原始位置。使用 I/history_rag_pipeline_m3、c1_history_memory_pg、arch_linked_history、U/c2_auxiliary_input_limits、k1_office_projection。一个并行复核任务未返回结果，主审直接核查本组并补了间接来源实测。
5. G1、G2、G4、M2 覆盖工作区配额、断开与重复取消、四入口和父子读取。补 G3 日志、G5 当前权限、G6 错误分类、G7 SDK 用量。使用 U/r8_web_stream、review_run_admission_asgi、r8_safety_g3_g6、r8_gateway_sdk、r8_gateway_budget、I/review_read_budget_pg、review_sse_unstarted_pg、review_research_profile_pg、r8_gateway_ledger。

| 新编号 | 复现与处理 | 验证 |
|---|---|---|
| AR-01 | 重新排队后仍有 RUNNING 案例，API 取消曾略过结算。共享锁内取消并交协调器继续 | I/arch_requeued_cancel |
| AR-02 | 认领后未消费许可可报告写成功。绑定逻辑动作、owner 和许可，READ 复核发布修订 | U/arch_approval_receipts、arch_dispatch_fence |
| AR-03 | 中断后未派发已明确，或人工结论已提交时，租约与协调器可能作出不同判断。统一凭据验证和终态事件 | U/arch_recovery_guards |
| AR-04 | 冻结来源可缺失或被替换，绑定反序列化后丢类型。恢复和实际消费前比对，保留原始 LATEST | U/arch_frozen_replay、arch_published_consumers |
| AR-05 | 旧版记忆、敏感条件、到期等时刻和读入投影不一致。统一原位置与可见投影，拒绝不合格记录 | U/arch_memory_projection、memory_governance |
| AR-06 | 无历史的评测和委派在绑定消失后可能继续派发。入模再次确认来源，已发出的调用保留回执和未决费用 | U/arch_context_authorization、arch_delegation_guards |
| AR-07 | 搜索命中只有位置校验，间接引用可能在原文删除后继续回放。验证正文和工具结果，沿较早轮次逐批核验原来源，限制来源数，缺证明时拒绝 | U/arch_context_authorization、I/arch_linked_history |
| AR-08 | 审批已决定但还未恢复时取消会漏账。锁定绑定和等待动作，保留已批事实及 15 token 合成用量，活跃与租期已过两条路径只结算一次 | I/arch_cancel_settlement |
| AR-09 | 流式同索引分片可混用不同工具身份。身份冲突按 MODEL_BAD_RESPONSE 拒绝，正常分片保持兼容 | U/arch_gateway_guards |
| AR-10 | 再次取消可能早于 UNKNOWN 持久化退出。等待同一个结算任务结束再传播取消 | U/arch_gateway_guards |

## 复验与回退

在仓库根目录使用项目虚拟环境。PG 用例需在一次性本机测试库上运行，使用既有隔离脚本加载测试清单，不能拿业务库复验。脚本仅在本次 Python 进程内替换测试列表。模块清单只含包名和源码版本，按需用冷导入测试顶部命令复算。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.architecture_dependencies --check
.\.venv\Scripts\python.exe -B -m pytest -q tests/unit/test_architecture_dependencies.py tests/unit/test_review_cold_contracts.py tests/unit/test_arch_contract_exports.py tests/unit/test_arch_entry_composition.py tests/unit/test_arch_eval_composition.py tests/unit/test_arch_run_composition.py tests/unit/test_arch_composition_guards.py tests/unit/test_h1_production_composition.py tests/unit/test_evaluation_memory_composition.py
& 'C:\Program Files\nodejs\node.exe' scripts/test_web_regressions.cjs
& 'C:\Program Files\nodejs\node.exe' --test apps/web/blind-review.test.cjs
```

最后两批数据库验收分别通过 30 和 21 项。第一批复核运行、审批、取消与间接证据，第二批补测真实入口的合成预算、单次派发许可和 SDK 流。二者与前面阶段重叠。可用以下 PowerShell 复跑。

```powershell
@'
from scripts import run_p0_pg_integrations as pg
pg.SUITES = [
    "tests/integration/test_arch_linked_history.py",
    "tests/integration/test_arch_published_consumers.py",
    "tests/integration/test_arch_cancel_settlement.py",
    "tests/integration/test_review_dispatch_authority.py",
    "tests/integration/test_r8_eval_cancel.py",
    "tests/integration/test_review_delegated_publication_pg.py",
    "tests/integration/test_r8_memory_history_pg.py",
    "tests/integration/test_r5_reconcile_replay_pg.py",
    "tests/integration/test_history_rag_pipeline_m3.py",
]
raise SystemExit(pg.main())
'@ | .\.venv\Scripts\python.exe -B -
if ($LASTEXITCODE) { throw "PG suite failed" }
@'
from scripts import run_p0_pg_integrations as pg
pg.SUITES = [
    "tests/integration/test_case_budget_worker.py::test_budgeted_approval_resumes_under_the_same_case_hold",
    "tests/integration/test_case_budget_worker.py::test_budgeted_script_cannot_approve_a_write_outside_its_fixture",
    "tests/integration/test_support_pilot_total_budget.py::test_support_pilot_shares_stage_limits_and_stops_after_unknown",
    "tests/integration/test_eval_dispatch_permit_v21g.py",
    "tests/integration/test_review_stream_gateway_pg.py",
]
raise SystemExit(pg.main())
'@ | .\.venv\Scripts\python.exe -B -
```

- **兼容与权限**　原 `core.auth.service.AuthService` 保留协议，直接构造方改用 `control_plane.auth.build_auth_service(settings)`。独立 Run、工具、审批、线程和发布服务须显式提供所需策略。历史 v1 可按原记录读取，缺少知识库身份的快照不能据此升级为可复现的正式评测。已发布内置检索和 Wiki 对下层读取的既有内部授权桥仍保留，工具准入、历史重读、实际来源和当前权限分别检查。未开放新的检索默认项。
- **历史边界**　无转录、无登记且无直接检索痕迹的旧回答不能反推当时的来源。旧 ID 记忆可复核当前行，不能证明历史文本完全相同。无绑定的历史命中、无法独立证明的跨轮历史附件切片、缺失或矛盾的已登记来源拒绝重放。间接核验限于已记录的线程搜索引用，不能识别模型任意转述的全部来源。普通历史查看接口保持原样。
- **外部效果**　未知外部写入和无法确认的费用继续保留，需查可信回执或人工确认。Wiki 在发送之后、回执持久化之前的崩溃，以及无幂等保证的第三方操作，仍不能承诺恰好一次。模拟供应商与本机 PG 无法证明真实网络分区、跨机恢复或线上吞吐。
- **回退**　先停止受影响消费者并清点未决动作、费用和运行中的图。按上表倒序回退相互依赖的变更。E 的等待关闭依赖相同审批规则，D 的发布与读取配套回退。C 的认领、许可消费、回执判断和恢复器整体切换。B 的上层装配与适配器一起切换，之后才可移除契约。CI 和报告可独立回退。已有新格式检查点、未决授权或结算记录时保留兼容读取器，禁止用旧版本盲目重放或双写。
