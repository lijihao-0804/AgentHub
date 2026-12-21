# AgentHub 状态与事务所有权

基线为 [5decd00d](https://github.com/lijihao-0804/AgentHub/commit/5decd00d738e330d25d06dffe526d52a83b8d9b2)。表中位置对应改造前写入点。后续迁移保留外层用例的事务边界。权限决定、派发许可、外部效果、图位置和费用是不同事实。

## 写入与恢复矩阵

| 事实 | 基线写入与锁 | 谁提交 | 重入或失败时的判据 |
|---|---|---|---|
| Run 创建与执行权 | `agent_runtime/runtime_service.py` 的 _create_run，`graph/execution_lease.py` 的 run_execution_lease。锁 Run 后认领，续租为有条件更新 | 运行服务和租约各用独立短事务 | 同一轮只允许当前 owner 持有效租期推进。替换执行者后旧协程的等待、失败和完成必须无效 |
| 首次队列投递与取消 | `apps/worker/tasks/agent_runs.py` 直接锁 Run，`runtime_service.py` 处理取消和恢复标记 | 任务或运行服务提交状态与结束事件 | 已有执行者优先。重复消息不能提前结束或重复发事件 |
| 人工决定与自动批准 | `approvals/service.py` 的 create_or_get、decide_batch。先 Run 后按 ID 排序的审批行，再校验当前权限和偏好 | 审批服务提交决定、审计与恢复标记 | 等待指针与候选审批一致，错误 ID 不破坏合法等待。批准不构成派发证据 |
| 动作认领与许可 | 同一服务的 claim_execution、authorize_dispatch、complete_execution，先 Run 后动作 | 认领、消费许可、完成各自提交，外部 I/O 不在长事务内 | 认领和许可分别校验 owner、租期与逻辑动作。未授权不能发送，可能已发且无凭据需要对账 |
| checkpoint 与动作回执 | `runtime_graph.py` 的 _await_approvals、_execute_claimed_tools 与 `runtime_service.py` 的 _validate_resume_checkpoint | checkpoint 适配器和审批库分别持久化 | 核实版本、分支、动作和已消费状态。只有可信回执可复用，不能从图位置推断发送成功 |
| 运行结束与子任务 | `runtime_service.py` 的 _complete_run 在行锁内查动作、子检查点和预算，投影 FINISH 与事件 | Run、用量、记忆任务意向和事件一起提交，提交后唤醒 | 父图没有观察到未知子结果也不能丢失未决证据。结算不明需保留预留 |
| 对账与过期恢复 | `approvals/reconciliation.py` 的 _reconcile_locked 及 `approvals/service.py` 的 reconcile，锁 Run 再锁审批 | 协调器或人工请求用例 | 核验中断前后证据，人工确认不能清除其他未决动作或未知委派。UNKNOWN_OUTCOME 对应 NEEDS_ATTENTION |
| 交互评测中的 Run | `evaluation/interactive_lifecycle.py` 的恢复、取消、异常及租期清理还有直接 ORM 与 UPDATE 写入 | 恢复由外层提交，清理由生命周期用例提交 | 复用 Run 判据，不能覆盖正在接管的执行者，不能在外层回滚前单独提交 |
| 变体与实验冻结 | `evaluation/experiments.py` 锁实验并刷新，启动时再锁数据集版本。`knowledge/snapshots.py` 只 flush 或使用保存点 | 变体、READY 各由应用用例提交。实验 Run 和留出曝光同事务 | LATEST 固定一次，历史不重解。嵌套失败整体回滚，旧草稿不能覆盖 READY |
| 案例、结算与取消 | `evaluation/runner.py` 按 owner、代次、租期更新，取消时锁实验运行再锁案例。`experiments.py` 也可收到 API 取消 | Worker、协调器或 API 用例 | 保留已完成结果、评分证据和费用。重新排队不等于尚无执行中案例，不能直接跳过结算 |
| 预算、尝试与观察 | `evaluation/case_budget_ledger.py` 锁账户，`case_budget_adapter.py` 协调尝试 | 派发前独立提交预留，响应观察在后续事务追加 | 无有效账单保留预留。重复观察核对身份和金额，不能重复计费 |
| 证据 | `evaluation/evidence/service.py` 写事实并 flush，`scenario_runner.py` 有独立事实提交路径 | 调用方负责提交。完成评估和案例用例共用事务 | 同一逻辑事实保持稳定身份，冲突不能覆盖旧证据。取消不能伪造成功评估 |

## 迁移前的验证点

1. Run 状态、租约与等待指针存在多处写入。普通 Worker、交互评测和人工对账都要进入同一套受保护的转换规则，调用方继续持有原事务。
2. 在未消费派发许可的情况下直接报告成功，以及未知子任务同时发生人工确认，均需要单独反例。旧记录缺时间戳不能据此认定从未发送。
3. 通过实际 API 取消入口验证重新排队但仍有案例运行的路径，分别对照首次排队、监控中断与已完成结算。
4. 现有短回归包括 [旧执行者](../../tests/integration/test_r8_run_boundaries.py)、[许可](../../tests/integration/test_r8_approval_claim.py)、[未知委派](../../tests/integration/test_r8_multi_terminal_pg.py)、[取消](../../tests/integration/test_r8_eval_cancel.py) 和 [冻结](../../tests/integration/test_r8_knowledge_freeze.py)。这些用例只约束可观测的窗口，不承诺外部系统恰好一次。

## 阶段 B、C 迁移结果

- [Run 转换](../../packages/agent_runtime/run_transitions.py)由 Runtime 维护。运行服务、普通 Worker、租约处理、审批人工对账与协调器调用同一组转换。Run 锁内加载子检查点，检查当前工作区、执行者与租期。图只提交观察结果。未决子回执优先于成功、取消和新等待。批准恢复消耗原指针前，租约过期只能释放本执行者的租约，且须有未认领的原动作、无未决结果。消费后的过期由租约模块保存原阶段，交协调器核实持久化中断。
- [审批动作](../../packages/approvals/claim_state.py)的未认领条件用于首次认领、取消、检查点和恢复。失去执行者且无法证明未发的认领统一转未知。认领后到实际派发前，工具围绕发送点一次性消费许可。完成时再锁 Run 和动作，核对同一逻辑身份和租约。未消费写许可不能报告写成功。已发布 READ 可按修订验证，不能凭同名工具放行。独立提交后再进行网络调用，人工确认亦先查询回执再入锁复核。详见[中断窗口](ARCHITECTURE_CRASH_WINDOWS.md)。
- [交互 Run](../../packages/agent_runtime/interactive_transitions.py)由 Runtime 对已锁定的行作条件更新，调用方负责外层提交。实验 API 与 Runner 复用[取消入口](../../packages/evaluation/cancellation.py)，先锁实验运行，再检查案例。重排队但有运行中案例时保留取消请求，协调器负责按已有证据结算。
- [快照与冻结](../../tests/integration/test_arch_snapshot_rollback.py)覆盖保存点内冲突、外层回滚以及旧草稿。冻结者先持有实验锁，内层知识快照不能替它提交。[预算](../../tests/integration/test_arch_budget_rollback.py)覆盖账户与绑定同回滚、观察与结算中断、未知预留和重复入账。用例中的提交边界不提供跨数据库原子性。
