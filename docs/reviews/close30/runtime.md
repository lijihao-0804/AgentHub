# 运行时恢复与性能证据复核

**结论**　隔离故障矩阵中，C、E 各 240 轮，自动恢复从 60 轮变为 180 轮，重复写入从 180 轮变为 0 轮。E 仍有 60 轮转人工。另有 60 轮 PostgreSQL 集成验证，其中 30 轮实际产生工单。Worker 和事件送达的 P95 来自两项历史微基准，不能直接推算当前线上响应时间。

## 960 轮里，哪些操作算恢复

从[逐轮计数][rows]检查故障、策略、能力和重复号的组合，4 × 4 × 3 × 20 共 960 个唯一槽，逐格对齐[48 格汇总][matrix]。每轮重置 HTTP 服务背后的 SQLite 库。[判定代码][runner]将无人工标记且恰有一张工单记作自动恢复，超过一张记为发生重复写入，人工标记优先。未测无故障基线，重复的是固定分支，频率由等权设计决定。

| 策略 | 自动恢复 | 发生重复写入 | 转人工 | 未恢复 |
|---|---:|---:|---:|---:|
| B 有限重试 | 21 | 159 | 0 | 60 |
| C Checkpoint，重放换键 | 60（25%） | 180（75%） | 0 | 0 |
| D Checkpoint，复用稳定键 | 120 | 120 | 0 | 0 |
| E 先核对结果 | 180（75%） | 0（0%） | 60（25%） | 0 |
| 全部 960 轮 | 381 | 459 | 60 | 60 |

这里的 459 是发生重复的**轮数**。按每轮超出首张的工单数相加，B、C、D、E 各多出 319、180、120、0 张，共 619 张。B 在部分条件下会多次重试。

[业务服务][biz]提供三种能力。T1 同键去重且可查结果，T2 可查但不去重，T3 两者都没有。F3 提交后断开连接、F5 提交后写入中断标记、F6 重复投递，每类每策略 60 轮。C 换键导致三类各 60 轮重复。D 只在 T1 免重。E 每类在 T1、T2 合计 40 轮确认，T3 的 20 轮交人工。F7 约定审批已保存但尚未派发，C、D、E 各发一次，均自动恢复 60 轮。

**应弱化的主张**　C 是脚本规定的换键重放策略，无法据此断言 Checkpoint 自身会造成 75% 重复。E 的自动恢复率高 50 个百分点，重复率低 75 个百分点，代价是四分之一转人工。F3 有真实断连，F5 用审计标记，F6、F7 的注入成功标志由分支直接置真，不能称为 960 次进程崩溃。E 在 F6 可查且已成功时不再发送，查不到时脚本仍有补发分支，不能拿它证明所有未知结果都不会重试。

## 60 轮 PG 集成覆盖了什么

[历史集成脚本][pgtest]接入 AgentRun、审批、动作执行、LangGraph Checkpoint 和隔离 PostgreSQL，模型用测试替身，工单仍落到本地 HTTP/SQLite。按[历史运行记录][pg]复核 4 个窗口 × 3 种能力 × 5 次重复，12 格均齐。每轮按工单数复算重复写入，按同 Run 审批记录是否超过一条核对重复审批，均为 **0/60**。库级附录的 70 个 Run、69 条审批不用于计算这 60 轮。

| 窗口 | 每组 15 轮的实际结果 | 证明边界 |
|---|---|---|
| F3 提交后丢响应 | 15 轮各 1 张，Run 均先进入 `NEEDS_ATTENTION`。T1/T2 共 10 轮查证，T3 共 5 轮由测试代码模拟人工确认 | 记录混合了对账前的 Run 和对账后的动作状态。不能计作 15 次自动完成整条工作流 |
| F5 领取后租约过期 | 15 轮均 0 张，动作 `UNKNOWN_OUTCOME`，Run `NEEDS_ATTENTION` | 主动改过期时间，无提交后杀进程。旧脚本此处把重复标志写死为假，本次另核对工单数 |
| F6 两方竞争领取 | 15 轮均一胜一负，0 张 | 验证领取互斥，未让两个执行器同时发外部写入 |
| F7 审批后恢复 | 15 轮各 1 张，恢复成功 15/15 | 同一服务对象调用 `resume`，没有真实重启进程 |

因此有写入的 30 轮中观测到重复写入 0/30。其余 30 轮验证阻断或领取，不能说“60 次写入全部成功”。两套实验的 F5、F6、F7 条件不同，分母不能合并。没有证据保证任意外部系统恰好执行一次。

## E52 延迟口径

[历史聚合][perf]提供分位数、任务总时长或接收计数，没有逐条耗时。本次用聚合复算 `1 − 后值 / 前值` 和吞吐比，未重新采样。脚本[按排序下标取值][workerbench]，P95 下标为 `round(0.95 × (n−1))`，从零起算。

| 比较 | 前后各自规模 | 报告 P95（毫秒） | 复算降幅 |
|---|---|---:|---:|
| Worker 单次数据库任务 | 各 100 次串行查询 | 49.114 → 4.481（约 49.1 → 4.5） | 90.88% |
| 事件流密集发送 | 各 60 个事件，发送间隔设为 60 毫秒 | 270.815 → 5.691（约 270.8 → 5.7） | 97.90% |

- **Worker**　先预热 PG。旧路径每次创建事件循环和引擎，执行 `SELECT pg_backend_pid()` 后销毁。新路径在计时前初始化并预热持久池。100 次总耗时 4510.419 → 388.079 毫秒，22.171 → 257.679 次/秒，约 11.62 倍。不同 PG 后端 PID 为 100 → 1。连接数用任务数或 PID 数推断。结果反映冷建与热复用的组合差异，未覆盖队列调度、并发业务或模型推理。
- **事件流**　[脚本][ssebench]在同一进程用异步任务生产事件、两个 Redis 客户端收发通知，对比 250 毫秒轮询和 Redis 唤醒加 2 秒兜底。起点为 `arecord` 返回后，已越过[提交和通知][store]，终点为 `attach_stream` 迭代取到事件。两侧各按序收到 60/60。仅当起点已登记才计时，聚合没记有效计时样本数。应表述为服务内持久事件跟随延迟，不能宣称测得跨进程、HTTP 到浏览器或模型首字延迟。
- **代价与降级**　密集场景 `read_after` 调用反而从 19 增至 63。另跑的稀疏场景各 12 个事件、间隔设为 450 毫秒，才有 22 → 15（减 31.82%）。这是读取方法调用数，不能当全部 SQL 条数。[断连检查][disconnect]人为让订阅等待抛异常，50 毫秒轮询兜底，10/10 按序收到。不能外推所有断连均不丢帧。

## 当前修复与可讲解案例

对照本仓 `ff4741c3` 的实现，历史数字不自动适用于当前代码。

1. [逻辑动作标识](../../../packages/approvals/contracts.py#L103)取工作区、Run、工具版本、规范参数摘要和提议序号，不依赖供应商调用号。[领取和派发](../../../packages/approvals/service.py#L597)分两步加锁，到写入边界再核租约、身份、授权与派发标记，避免旧执行者继续发送。
2. [中断处理](../../../packages/approvals/claim_state.py#L29)要求有正面证据才能认定未派发。单凭缺时间戳不能重发。[恢复决策](../../../packages/approvals/reconciliation.py#L755)将未决动作留给核对。[只读核验](../../../packages/approvals/receipt_connector.py#L84)要求工作区、逻辑动作、幂等键一致。[当前集成测试](../../../tests/integration/test_e25_agenthub_runtime.py#L151)增加了对账前动作未知、查询响应和实际工单数的断言。
3. [已完成动作恢复](../../../packages/agent_runtime/completed_action_recovery.py#L67)重验运行归属、版本、有效租约、Checkpoint 与已存结果。[整轮收尾](../../../packages/approvals/service.py#L1229)还需独立判断。当前 [Worker](../../../apps/worker/runtime.py#L116)限制并发占用并按配置复用池，[事件跟随](../../../packages/agent_runtime/runtime_service.py#L1730)在订阅前后按游标补读，订阅失效回退轮询。

**案例**　用户批准创建工单，业务库提交后连接断了。此时审批已通过，客户端没收到结果。换键再发会再建一张，原键重发也依赖下游去重。先让动作进入未知、Run 等待核对，用原绑定只读查证。若有匹配的成功记录，确认该动作，再检查能否恢复整轮。若没有可信记录，保留未知并交人工。向用户说明“提交结果待核对”，避免把网络错误说成创建失败。

**本次验证**　离线重算 960 行、48 格和 PG 60 行、12 格。当前[派发权限](../../../tests/unit/test_convergence_approval_dispatch.py)、[恢复竞态](../../../tests/unit/test_convergence_approval_recovery.py)、[已执行动作恢复](../../../tests/unit/test_review_completed_action_recovery.py)及[池复用和唤醒降级两个用例](../../../tests/unit/test_backend_performance_optimizations.py)合计 45 项通过。使用合成替身或内存环境，未重跑 PG、Redis、故障服务或性能压测。历史部分只读核对固定 Git 对象，归档公开来源对象编号及汇总。

[rows]: https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/evidence/exp-e25/runtime_matrix_rows.jsonl
[matrix]: https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/evidence/exp-e25/runtime_matrix.json
[runner]: https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/benchmarks/experiments/e2_fault_recovery/e25_matrix_runner.py#L76-L207
[biz]: https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/benchmarks/experiments/e2_fault_recovery/e25_business_service.py#L120-L175
[pgtest]: https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/tests/integration/test_e25_agenthub_runtime.py#L144-L282
[pg]: https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/evidence/exp-e25/agenthub_runtime_e2e.json
[perf]: https://github.com/lijihao-0804/AgentHub/blob/f91ccfb96d89e6499bf02c461088c92597d3e82a/docs/reviews/evidence/exp-e52/backend_benchmark.json
[workerbench]: https://github.com/lijihao-0804/AgentHub/blob/f91ccfb96d89e6499bf02c461088c92597d3e82a/benchmarks/experiments/e5_backend_concurrency/exp_e52_backend_benchmark.py#L57-L181
[ssebench]: https://github.com/lijihao-0804/AgentHub/blob/f91ccfb96d89e6499bf02c461088c92597d3e82a/benchmarks/experiments/e5_backend_concurrency/exp_e52_backend_benchmark.py#L521-L635
[store]: https://github.com/lijihao-0804/AgentHub/blob/f91ccfb96d89e6499bf02c461088c92597d3e82a/packages/agent_runtime/event_store.py#L329-L335
[disconnect]: https://github.com/lijihao-0804/AgentHub/blob/f91ccfb96d89e6499bf02c461088c92597d3e82a/benchmarks/experiments/e5_backend_concurrency/exp_e52_backend_benchmark.py#L637-L768
