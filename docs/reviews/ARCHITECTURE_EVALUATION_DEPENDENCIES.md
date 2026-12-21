# B07 · Evaluation 对 Agent Runtime 的依赖

**第二阶段工作区实测 56 处，查询 26、契约 21、执行 9、直接跨域写 Run 0。** 第一阶段提交 `62a6ad66332880d33cab7ba1929eeb369e8829d4` 为 52 处，查询 24、契约 19、执行 8、跨域写 1。按 [依赖扫描器](../../scripts/architecture_dependencies.py) 的 `full` 统计导入语句，含函数内导入。同一语句多个名称计一次，同一文件重复导入分别计。

## 判定规则

- **查询**限读取、锁定和复核已有事实。工作区、版本、执行权按用途核验，来源标记不授予权限。
- **契约**含类型、常量、纯解析与预算策略。**执行**通过 Runtime 服务或账本接口发起，状态变化由接口实现负责。**跨域写**指评测直接改其他域的行，列为 C 阶段移交项。混合点按写、执行、查询、契约顺序归类。
- 下表源文件相对 `packages/evaluation/`，目标省略 `packages.agent_runtime.`。测试列 `U/x`、`I/x` 分别指 `tests/unit/test_x.py`、`tests/integration/test_x.py`，是静态核对的复查入口，不代表已运行或逐行覆盖。

## 第二阶段增量与重分类

| 当前导入点 | 类别 | 公开边界与事务归属 | 测试 |
|---|---|---|---|
| release_adapter.py:9 | 契约 | ReleaseQualification 实现 release_contract.ReleaseQualificationPort，返回 QualifiedRelease，使用 ReleaseEvidence、ReleaseVariant 绑定资格证明。激活写入和提交归 Runtime | I/agent_release_activation、I/eval_activation_negative_ic17 |
| pricing_adapter.py:9 | 契约 | SnapshotPricing 实现 summary_pricing.SnapshotPricingReader，只向调用方返回 SummaryPrice。按生效时间、创建时间、ID 降序选价，历史快照按工作区和 ID 加共享锁 | U/summary_snapshot_pricing、I/summary_budget_bridge_m4 |
| interactive_lifecycle.py:22 | 执行 | 消费方 InteractiveRunOperations 调用 interactive_transitions.InteractiveRunTransitions。Runtime 条件更新 Run，沿用调用方事务 | U/arch_interactive_transitions、I/ae6b_stable_preparation |
| tool_adapter.py:10 | 查询 | 交互沙箱派发复核 AgentRun 的所属线程、创建者、状态及版本，只读匹配当前案例的合成客户与已认领审批 | I/case_budget_worker、I/eval_tool_pep_v21d |

四个新增点均无 Runtime 私有名称导入。run、approval、thread 三个适配器未新增此方向的导入。原 `interactive_lifecycle.py:22` 的 models 导入移至 23 行，四组写入已交给 Runtime，改列查询。原 23 行的账本查询移至 24 行。下方 52 处保留基线行号与分类。

**公开契约与装配**

- `case_budget_ledger.py:16` 通过 `run_budget_ledger.__all__` 导出的十个 `validate_*` 函数校验预算键、UUID、金额、币种、尝试与证据标识、必填与可选文本、必填与可选非负整数。原函数直接改为公开名称，Run 和案例账本共用同一实现，保留返回值和异常语义。
- `run_budget_ledger.CaseBudgetParentAccount` 与 `runtime_projection.CaseRunBudget` 均已显式导出。U/budget_public_contract 核对导出、函数复用和输入边界，3 项通过。数据库并发与结算仍由下列集成测试覆盖，本次未运行。
- `interactive_lifecycle.py:364–391` 通过 InteractiveRunOperations 接受可替换的构造参数，默认使用 Runtime 公开应用接口 InteractiveRunTransitions。

## 第一阶段基线 · models · 22

| 导入点 | 类别 | 使用的事实或边界 | 测试 |
|---|---|---|---|
| ablation.py:13 | 查询 | AgentVersion 基线与候选规格，验证消融差异 | I/m7ef_ablation_release_gate |
| business.py:11 | 查询 | AgentRun 状态约束业务断言 | I/eval_business_evidence_ic13 |
| case_budget_adapter.py:12 | 查询 | AgentVersion 核对预留所用模型路由 | I/case_budget_gateway |
| case_budget_execution.py:13 | 查询 | AgentRun 标识子账户，AgentVersion 核验计费声明 | I/case_budget_worker |
| case_budget_fence.py:15 | 查询 | 锁定并刷新 AgentRun，复核执行者及租期 | I/case_budget_fence |
| case_budget_ledger.py:15 | 查询 | AgentVersion 校验开户依据，AgentRun 校验案例绑定 | I/case_budget_ledger |
| datasets/service.py:16 | 查询 | 从 AgentRun、RunStep 提取数据集样本 | I/enhancement2_run_to_eval |
| drivers.py:15 | 查询 | Run、步骤和版本重建结果与用量 | I/m7c_experiment_runner |
| evidence_view.py:14 | 查询 | Run 与步骤投影为受限证据 | I/ae10_evidence_view |
| experiments.py:15 | 查询 | 按工作区加载变体的 AgentVersion | I/eval_experiment_runtime_binding_ic01 |
| interactive_driver.py:24 | 查询 | 逐轮读取终态及有序步骤 | I/ae6b_interactive_driver |
| interactive_lifecycle.py:22 | 跨域写 | 版本、步骤及 Run 核验后直接改 Run，见移交表 | I/ae6b_lifecycle、I/ae6b_queue_cleanup_cancel |
| online/terminal.py:14 | 查询 | 扫描终态 Run，按 PREPARE 标记排除评测来源 | I/eval_online_recovery |
| policy/binding.py:132 | 查询 | RunStep 的 PREPARE 标记辅助恢复来源，不能替代绑定 | I/eval_run_binding_v21b |
| prefix_driver.py:21 | 查询 | 加载前缀决策绑定的 AgentVersion | U/e1_prefix_regression |
| run_reviews.py:9 | 查询 | 读取 Run 输出与版本作者，约束盲审分配 | I/eval_run_blind_review |
| runner.py:25 | 查询 | AgentRun 终态恢复及 AgentVersion 结算核验 | I/r8_eval_cancel |
| runner.py:1502 | 查询 | 局部重复导入 AgentVersion，派发前核对版本哈希 | I/eval07_runner |
| scenario_driver.py:12 | 查询 | 核对版本、首轮 Run 与已启动步骤，防重复执行 | I/scripted_scenario_driver |
| scenario_runner.py:9 | 查询 | 按序读取 TOOL_PROPOSAL 步骤 | I/scripted_scenario_driver |
| statistics_service.py:21 | 查询 | 校验变体版本哈希，生成裁判模型同族报告 | U/eval_production_paths、U/eval09_10_judge_statistics |
| support_pilot_dev.py:11 | 查询 | Agent、版本识别试点，锁 Run 校验执行权 | I/support_pilot_total_budget |

## frozen · 9

除最后一行仅引用 `FrozenAgentSpec` 类型外，均用 `parse_frozen_agent_spec` 解释发布快照。保留同一解析规则，不能从当前配置重建历史规格。

| 导入点 | 类别 | 消费目的 | 测试 |
|---|---|---|---|
| case_budget_adapter.py:10 | 契约 | 派发前复核路由 | I/case_budget_gateway |
| case_budget_admission.py:21 | 契约 | 准入校验支持的规格子集 | U/case_budget_admission |
| case_budget_execution.py:12 | 契约 | 从版本核验交互计费路径 | I/case_budget_worker |
| case_budget_ledger.py:14 | 契约 | 案例账户与冻结规格一致 | I/case_budget_ledger |
| drivers.py:14 | 契约 | 用冻结重试限制判断回执完整性 | I/m7c_experiment_runner |
| experiments.py:14 | 契约 | 变体冻结及定价链校验 | I/eval_experiment_runtime_binding_ic01 |
| prefix_driver.py:20 | 契约 | 前缀决策使用冻结输入 | U/e1_prefix_regression |
| runner.py:24 | 契约 | 执行计划和结算复核 | I/m7c_experiment_runner |
| support_pilot_dev.py:9 | 契约 | 普通试点 Run 的规格入参 | I/support_pilot_total_budget |

## 账本与试点 · 11

| 导入点 | 类别 | 目标模块与职责 | 测试 |
|---|---|---|---|
| case_budget_adapter.py:13 | 查询 | run_budget_ledger 的 RunBudgetAttempt，按案例核对历史尝试 | I/case_budget_gateway |
| case_budget_ledger.py:16 | 执行 | run_budget_ledger 的父账户端口、尝试、快照、校验与结算，见下 | I/case_budget_ledger |
| evidence_view.py:15 | 契约 | run_budget_ledger 的 CaseBudgetAccountSnapshot 仅作展示输入 | U/ae10_evidence_view |
| experiments.py:1125 | 契约 | run_budget_ledger 的 RunBudgetLedgerError 转准入错误 | I/support_pilot_total_budget |
| interactive_lifecycle.py:23 | 查询 | run_budget_ledger 的 RunBudgetAttempt 判断未决执行 | I/case_budget_worker |
| support_pilot_dev.py:12 | 执行 | run_budget_ledger 的 create_account 建 DEV 子账户 | I/support_pilot_total_budget |
| case_budget_adapter.py:14 | 执行 | support_pilot_budget 绑定阶段并记录回执 | I/support_pilot_total_budget |
| experiments.py:1126 | 查询 | support_pilot_budget 锁试点、读取限额并检查可用余额 | I/support_pilot_total_budget |
| support_pilot_dev.py:14 | 执行 | support_pilot_budget 应用 DEV 上限、绑定并记回执 | I/support_pilot_total_budget |
| case_budget_adapter.py:11 | 执行 | model_budget_adapter 复用单次预留及未知结果处理 | I/case_budget_gateway |
| support_pilot_dev.py:10 | 执行 | model_budget_adapter 的 DEV 子类复核执行权后预留 | I/support_pilot_total_budget |

## 上下文、执行与配置 · 10

| 导入点 | 类别 | 目标模块与职责 | 测试 |
|---|---|---|---|
| calibration/prediction.py:7 | 契约 | context_budget 的 ContextBudgetPolicy 约束校准预测请求 | U/eval05_drift_worker |
| dynamic_simulator.py:12 | 契约 | context_budget 限制模拟用户请求 | U/eval_p1c2 |
| interactive_layer2.py:13 | 契约 | context_budget 限制第二层裁判输入 | U/interactive_layer2 |
| judge_billing.py:116 | 契约 | context_budget 在裁判派发前检查输入 | U/judge_case_billing |
| drivers.py:16 | 执行 | runtime 的 AgentRunService 准备、执行、恢复及取消 | I/m7c_experiment_runner、U/eval_driver_unexpected_approval |
| interactive_driver.py:25 | 契约 | runtime 仅导入 AgentRunExecutionOverrides.for_evaluation，服务经场景对象调用 | I/ae6b_interactive_driver |
| scenario_driver.py:13 | 执行 | runtime 的 AgentRunService 与评测覆盖参数驱动多轮执行、审批恢复 | I/scripted_scenario_driver |
| case_budget_admission.py:22 | 契约 | runtime_config 的运行、上下文及记忆默认值用于准入比较 | U/case_budget_admission |
| support_pilot_dev.py:13 | 契约 | runtime_config 的默认 max_steps 用于 DEV 总预留上限 | I/support_pilot_total_budget |
| scenario_driver.py:14 | 契约 | runtime_projection 的 CaseRunBudget 传递开户与尝试预算能力 | I/case_budget_worker |

## 两个继承点的结论

1. **CaseBudgetLedger 暂留继承。** `case_budget_ledger.py:54,216–220` 已通过构造参数注入父账户实现。`agent_runtime/run_budget_ledger.py:60,554,747,812,1044` 定义并调用 CaseBudgetParentPort，复用绑定校验、预留和结算。案例侧维护父余额，Runtime 持有子账本算法。改组合需转发同一套方法，当前没有第二套结算逻辑。输入校验已切换到公开契约。复查 I/case_budget_ledger 的父子回滚、并发余额、重放及高低账单，另查 I/case_budget_bill_import 的并发发票去重。
2. **CaseBudgetAttemptAdapter 暂留继承，限制在适配器内部。** 网关只需 `model_gateway/run_budget_adapter.py:92` 的 ModelAttemptBudget。该协议没有预留事务内的证据钩子。`agent_runtime/model_budget_adapter.py:145,192` 在预留前调用 `_reservation_evidence`，`case_budget_adapter.py:89–133,268–328` 复用父类提交预留、再验执行权、保留未知预留、另记响应。外层包装无法直接替代事务内检查。私有钩子及父类字段变化时连查 `support_pilot_dev.py:156`。复查 I/case_budget_fence 的旧执行者、I/case_budget_gateway 的先提交后调用、超时与重放。独立预留事务不能提交调用者的业务事务。

## 交互恢复变化与 C 阶段移交

当前 `interactive_lifecycle.py:989` 调用 mark_unknown，2110 行调用 fence_expired，2149、2477 行调用 cancel_drafts。前两者条件更新失配即报冲突，后者仅返回实际取消的无执行者活动 Run ID。派发及未知证据由调用方在锁内判断，Runtime 不提交。**相邻域仍有直接写入**，2501 行更新 Approval，788、2351 行写 ThreadTurn.agent_run_id，留给 C 阶段复核。

下表均在基线 `interactive_lifecycle.py`。同一导入可触发多次写入，Approval 和 ThreadTurn 属于相邻域，未计入 52。现有测试指向相关链路，不能据此断言锁后复核或所有竞态已覆盖。

| 行号 | 直接写入 | 复查入口 |
|---|---|---|
| 967–968 | record_turn 遇未知执行改 AgentRun 为 NEEDS_ATTENTION 并补失败码 | I/ae6b_lifecycle |
| 2086–2092 | 准备期恢复发现有执行者但租期缺失或过期，写 NEEDS_ATTENTION、清执行权并补结束时间 | I/ae6b_cleanup_reconcile |
| 2131–2143 | 批量取消无执行者且判为安全的准备中 Run | I/ae6b_queue_cleanup_cancel |
| 2471–2474 | 逐项取消 RESERVED、BOUND 对应的可取消草稿，清执行权并写结束时间 | I/ae6b_queue_cleanup_cancel |
| 2486–2496 | 将 PENDING 且 NOT_STARTED 的 Approval 决定改为 CANCELLED | I/ae6b_cleanup_reconcile |
| 766、2340 | 首次绑定及恢复时写 ThreadTurn.agent_run_id | I/ae6b_interactive_driver |

移交时由各状态所有者在调用方事务内复核工作区、来源状态、执行者、代次或租期及未知证据。关注锁等待跨租期、取消与结算换序、重复恢复和外层回滚。[第一阶段写入矩阵](ARCHITECTURE_STATE_OWNERSHIP.md) 记录提交边界。基线未发现直接操作 Runtime 图内部状态。

复查时在仓库根目录运行下列只读命令，按目标模块、源文件、导入符号对齐，行号仅辅助定位。对新增或移动项追到实际使用点，检查 ORM 属性赋值、批量更新、私有钩子和经注入对象的调用。扫描器只计导入，不能证明写入所有权。新增能力按消费方窄契约显式注入，核验未装配时拒绝，禁止靠局部导入隐藏依赖。

```powershell
.\.venv\Scripts\python.exe -B -c "from pathlib import Path; from scripts.architecture_dependencies import scan; from collections import Counter; e=scan(Path('.'))['full']['edges']['evaluation > agent_runtime']; print(len(e), Counter(t for _,_,t in e)); print(*sorted(e), sep='\n')"
```
