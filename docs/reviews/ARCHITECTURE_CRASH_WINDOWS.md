# C04 审批与 checkpoint 中断窗口

核查基线为 `57f4ced3`。依据[双持久化约束](../../plan/plan.md#L1269)，审批事务和 LangGraph checkpoint 分开核验。阶段 C 在本机一次性 PostgreSQL 上执行新增两例和既有 `interrupt-None`、`success-None`，四例均通过。回执丢失和人工确认丢失响应在同一用例连续注入。表中另外列出的损坏参数等场景不计入这四例。

| 中断位置 | 注入与可见证据 | 重启后应有行为 |
| --- | --- | --- |
| 审批提案已提交，interrupt 尚未写入 | [新增 proposal](../../tests/integration/test_arch_crash_windows.py#L151) 在审批提交返回后退出。父进程查到一条 PENDING，Run 无等待指针，已有 checkpoint 中没有 interrupt。 | 过期租约回收后应为 NEEDS_ATTENTION / APPROVAL_CHECKPOINT_INVALID。重复恢复不得调用模型或执行动作。[双提案重入](../../tests/integration/test_rt06_approval_round.py#L322) 另测重建有效 interrupt 时复用原审批 ID。 |
| interrupt 已写，Run 指针尚未提交或刚提交 | [既有 interrupt、waiting](../../tests/integration/test_review_approval_crash.py#L191) 在写等待指针前后退出，核对持久化载荷、动作 ID、参数及工具版本。 | 匹配时恢复原等待，决策后仅执行一次。身份受损时不得自动恢复。 |
| 工单已提交，成功回执尚未提交 | [新增 receipt](../../tests/integration/test_arch_crash_windows.py#L180) 在审批会话 flush 后读回 SUCCEEDED 和工单 ID，提交前退出。独立会话应看到工单和派发时间，动作仍为 CLAIMED，无成功回执。 | 回收后动作 UNKNOWN_OUTCOME，Run 为 NEEDS_ATTENTION / ACTION_RECONCILIATION_REQUIRED。重复恢复不得重发。 |
| 成功回执已提交，图节点尚未返回 | [既有 success](../../tests/integration/test_review_approval_crash.py#L142) 在 complete_execution 返回后退出，核对 action_execute checkpoint 与已提交工单。 | 原回执匹配时复用并完成，派发一次。缺回执或参数被改时停在 NEEDS_ATTENTION。 |
| 人工确认已提交，调用方尚未收到响应 | [新增 manual](../../tests/integration/test_arch_crash_windows.py#L180) 接续丢失回执的同一动作，在 CONFIRMED_SUCCEEDED 与审计提交后退出。 | 新实例重放同一结论保留原证据，冲突结论被拒。缺少最终输出时 Run 仍需关注。只允许一次派发、一张工单、一条确认审计和一个终态事件。 |

## 并发与适用范围

- [租约回收与探测竞态](../../tests/integration/test_r2_expired_approval_recovery_pg.py#L60) 覆盖探测期间新出现的未知结果。[旧执行者认领](../../tests/integration/test_r8_approval_claim.py#L26) 和[人工确认后并发重放](../../tests/integration/test_r5_reconcile_replay_pg.py#L58) 分别检查接管与确认未执行后的失败事件去重。
- [摘要 checkpoint 延迟](../../tests/integration/test_summary_checkpoint_durability_m4.py#L25) 和[摘要派发前后接管](../../tests/integration/test_summary_dispatch_security_m4.py#L448) 检查写入时序与执行权变化。两者使用同进程注入，不能代替审批进程退出测试。
- [新增注入器](../../tests/integration/test_arch_crash_windows.py#L67) 仅替换子进程审批服务的会话工厂。三个退出码 84、85、86 分别标识提案、回执、人工确认。父进程只推进目标 Run 的租期，使用真实 checkpoint 探测，重复派发在工单幂等查询前计数。
- 工单由本地执行器独立提交，模型使用脚本响应。人工确认依据合成工单，未验证第三方回执查询、网络分区、数据库宕机或跨系统恰好一次执行。单动作测试也不覆盖多动作部分提交的所有排列。

## PG 复验

仅在已配置 `AGENTHUB_TEST_DATABASE_URL` 的一次性本机 PostgreSQL 测试库执行。沿用现有迁移夹具。以下命令合并新增窗口和已有的 checkpoint、回执进程测试。

```powershell
.venv\Scripts\python.exe -m pytest -q tests/integration/test_arch_crash_windows.py tests/integration/test_review_approval_crash.py
```
