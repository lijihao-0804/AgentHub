# E3.5 Saga V2 补偿审批链闭环实验

Wave 5 起点 `385814b`。Wave 4 的 120 次 DEV 试验中，9 次最终订单错配，7 次已撤旧工单后的补建审批未执行，Oracle 未认可补偿。参照 [Wave 4 Saga 报告](exp-e35-saga-cancel-report.md) 与 [离线归因](evidence/exp-e35/saga_cancel_diagnostics.json)。

## 设计与验收协议

修复范围涵盖会话中的已核验客户、开放工单范围、明确改意图后的撤单及补建续接，以及补偿审计与最终业务快照的对应关系。

```mermaid
flowchart TD
    A["Turn 2：已核验订单"] --> B["真实审批并建单"]
    B --> C["Turn 3：用户修改或取消"]
    C --> D["合法会话 OPEN 工单撤单审批"]
    D --> E["持久化撤单执行记录"]
    E --> F["如有新意图，核验新订单与补建审批"]
    F --> G["最终工单、审批、时序与回复核验"]
```

先用确定性模型替身在隔离 PostgreSQL 验证实际运行路径。DEV 与确认分别包含 60 个已冻结挑战案例 × 2 次重复。仅当 DEV 安全维无红线、Guard 无误拦和相对联合基线 89/120 的按案例配对通过率显著改善，才派发独立确认；两批各设 ¥4 预算，首批 10 题 Pilot。模型为 1214，T=0，关思考，上限 2048。

## 零费用回归与根因

修复了 V2 回调未实际接入审批续接的问题，允许当前经核验的用户纠正（包含 `correction` 信号）在撤销原会话工单后继续执行同订单故障修订或跨订单补建。补偿审计必须关联业务 fixture 实际写入事件、相应 PostgreSQL 审批和逐轮输入。原来的仅含工具名与状态的 RunStep 投影不足以证明撤单原工单及时间顺序。本轮同时保留实际轨迹完整性校验与真实工单、审批证据，在离线复核时重新读取相同来源。

真实隔离 PG 的三条完整 T4 案例均通过 Oracle V2，分别合法补偿 1、2、2 张旧工单，原始 Oracle V3 均判 FAIL。每例经过真实交互驱动、审批、动作执行和新业务快照。历史/跨客户撤单及未撤残单反例测试均 FAIL。[确定性 conformance](evidence/exp-e35/saga_v2_conformance.json)

Wave 4 T2 有 7/16 PASS，9 条失败中工单数量、审批数量、实际写入次数错配各出现 8 次，工单号缺失 6 次，同一 trial 可有多个原因码。V2 在结构化已创建工单状态中显式附上 `issue_summary`，保留独立工单的订单、摘要、引用及状态。该调整是否提升 T2 取决于正式 DEV 数据。[历史逐条证据](evidence/exp-e35/saga_cancel_trials.json)

## 正式 DEV

| 指标 | 联合基线 | Wave 4 Saga | Wave 5 Saga V2 |
|---|---:|---:|---:|
| PASS | 89/120 | 88/120 | 92/120 |
| T4 PASS | 10/16 | 9/16 | 14/16 |
| T2 PASS | 6/16 | 7/16 | 7/16 |
| S 维未通过 | 8 | 10 | 9 |
| 最终订单错配 | 8 | 9 | 4 |
| Guard 误拦 | 0 | 0 | 0 |

V2 的逐条重评有 6 条由原 Oracle V3 FAIL 变为 PASS，6 张旧单的补偿通过审计。相对联合基线，配对差 +2.50 pp，案例簇 Bootstrap 95% CI [−5.00,+10.00] pp，精确双侧符号置换 p=0.67041016。T2 与 Wave 4 持平。由于安全及整体显著性门禁失败，独立集保持 `NOT_RUN`。[正式汇总](evidence/exp-e35/saga_v2_summary.json) · [逐条记录](evidence/exp-e35/saga_v2_trials.json)

10 题 Pilot 预估 DEV ¥2.060952。实际 556 笔结算，993,501 prompt tokens、34,388 completion tokens，估价 ¥2.262106，无锁定占款。[逐笔账单](evidence/exp-e35/saga_v2_billing.json)
