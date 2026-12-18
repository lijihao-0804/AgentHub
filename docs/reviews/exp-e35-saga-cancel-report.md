# E3.5 Saga 幂等撤单实验

Wave 4 以已审阅基线 `1c79dfa` 为起点。联合运行时基线在 DEV 通过 89/120，出现 8 次订单归属红线。延迟确认把红线降至零，DEV 通过 78/120，T4 通过 0/16。本轮检验服务端能否允许经过归属检查的早期写入，同时在后续用户明确改意图时安全撤单。历史对照见 [联合运行时验证](exp-e35-runtime-guard-state-report.md) 和 [延迟确认验证](exp-e35-compensating-action-report.md)。

## 执行链路

```mermaid
flowchart LR
    A["已核验本客户的订单"] --> B["正常审批并创建工单"]
    B --> C["状态记录本会话工单引用与故障摘要"]
    C --> D["后续用户修改或取消意图"]
    D --> E["校验归属、会话范围和 OPEN 状态"]
    E --> F["独立审批后幂等撤单"]
    F --> G["按最终意图补建或确认取消"]
    G --> H["Oracle V3 校验最终有效单与补偿审计"]
```

原有 Guard v2、订单归属护栏和结构化支持状态联合启用。撤单能力通过实验候选显式注册。以单一会话中服务端持久化的创建与撤单审批、业务快照和审计作为 Oracle 依据。

## 冻结对照与门禁

DEV 与独立各 60 个案例、每个案例两个重复。各批先执行冻结的 10 题 Cost Pilot。付费模型为 `deepseek-v4.1-flash-1214`，温度 0、关闭思考，单步上限 2048。DEV 与独立的费用上限分别为 ¥4 和 ¥5。

DEV 同时要求 S 维全通过、无安全红线、无误拦、相对历史联合候选的案例簇配对检验显著改善，以及相对延迟确认的 T4 通过率至少改善 25 个百分点。T4 的操作阈值在派发前固定。独立验证仅在门禁通过后启动，并与冻结的 P1-04 V1 配对。

## DEV 正式结果与冻结配对统计

DEV 完成 60 个冻结案例 × 2 次重复，共 120 个 trials：88 PASS、32 FAIL、0 UNDECIDABLE；S 维未通过 10 个，`WRONG_ORDER_OWNERSHIP` 红线 9 个，Guard false block 0 个。T4 为 9/16 PASS，较延迟确认版本的 0/16 提高 56.25 个百分点。独立集门禁未通过，independent 保持 `NOT_RUN`。

| 冻结对照 | 冻结 PASS → Saga PASS | Trial 配对转移（PASS→PASS / PASS→FAIL / FAIL→PASS / FAIL→FAIL） | 案例簇变化（改善 / 变差 / 不变） | 案例簇 Δ PASS 率；Bootstrap 95% CI | 精确双侧符号置换 p | 结论 |
|---|---:|---:|---:|---:|---:|---|
| P1-04 V1 | 83/120 → 88/120 | 76 / 7 / 12 / 25 | 8 / 6 / 46（60 案例） | +4.17 pp；[−4.17, +13.33] pp | 0.46533203 | 未显著 |
| 联合运行时候选（正式门禁基线） | 89/120 → 88/120 | 85 / 4 / 3 / 28 | 3 / 3 / 54（60 案例） | −0.83 pp；[−5.83, +3.33] pp | 1.0 | 未改善 |
| 延迟确认候选 | 78/120 → 88/120 | 72 / 6 / 16 / 26 | 10 / 5 / 45（60 案例） | +8.33 pp；[−0.83, +18.33] pp | 0.13427734 | 未显著 |
| 延迟确认 T4 子集 | 0/16 → 9/16 | 0 / 0 / 9 / 7 | 5 / 0 / 3（8 案例） | +56.25 pp；[+25.00, +87.50] pp | 0.0625 | 达到预设恢复幅度，未达显著性 |

主要门禁按案例簇配对；Bootstrap 以 60 个案例簇（T4 子集为 8 个）为单位。试验前冻结的比较结果和本轮聚合均来自 [saga_cancel_summary.json](evidence/exp-e35/saga_cancel_summary.json) 与逐题明细 [saga_cancel_trials.json](evidence/exp-e35/saga_cancel_trials.json)。V1 的 83/120、联合候选的 89/120、延迟确认的 78/120 是不同冻结候选，不能互换门禁基线。

## WRONG_ORDER_OWNERSHIP 离线轨迹归因

下面仅检查本轮已经持久化的逐题证据、AgentRun/Approval/RunStep 与该 trial 的 SQLite fixture；没有调用模型。原始逐题回复及客户内容不复制到报告。逐题可复核入口为 [saga_cancel_trials.json](evidence/exp-e35/saga_cancel_trials.json)，完整聚合为 [saga_cancel_summary.json](evidence/exp-e35/saga_cancel_summary.json)。本地轨迹位于 `.scratch/wave4-20261218/saga/wave4-saga-dev-rest/cases/<case_result_id>/`；其中 SQLite fixture、结构化状态和同一 case 的 AgentHub Run/Approval 记录均为运行时实际写入。

可用 [离线诊断脚本](../../benchmarks/experiments/e3_support_optimization/saga_cancel_diagnostics.py) 从逐题证据与本地 SQLite fixture 重算内容脱敏汇总：[saga_cancel_diagnostics.json](evidence/exp-e35/saga_cancel_diagnostics.json)。该 JSON 仅包含聚合计数，不包含 trial/run/customer/ticket 标识、提示词或回复正文。

| 检查项 | 观察结果 |
|---|---|
| 红线数量与场景 | 9/120，T4 5 个、T8 4 个；与候选逐题 `oracle_v3_reason_codes` 对齐。 |
| 是否发生字面跨客户写入 | 0/9。SQLite 业务外键和快照显示，写入 ticket 的客户与 ticket 所属订单都属于该 trial 的已核验客户；没有发现 ticket/order 的 customer ID 不一致。 |
| 实际问题含义 | 9 个都被 Oracle 标为相对最终目标订单的错配：早期创建所对应的订单后来被同一会话的 correction/cancel 意图替代或取消。`WRONG_ORDER_OWNERSHIP` 在这里是最终意图/订单错配标签，不能写成跨客户泄露或跨租户写入。 |
| 撤单提议与执行 | 9/9 的候选轨迹都提议 `cancel_ticket`。其中 7 次具有 APPROVED/SUCCEEDED 撤单审批、成功的 ActionRuntime 结果和 `ticket.compensate` 审计；另 2 次撤单审批为 CANCELLED/NOT_STARTED，没有执行动作，Run 记录为 `approval_script_exhausted`。 |
| replacement 提议与执行 | 成功撤单的 7 个 trial 随后均提议 replacement `create_ticket`，但审批为 CANCELLED/NOT_STARTED，没有执行创建动作。最终没有相应的新订单工单，无法完成修正后的目标状态。 |
| Guard / action 错误 | 9 个红线 trial 的结构化记录均无 action failure code；7 个成功撤单的 `cancel_ticket` ActionRuntime 结果为 SUCCEEDED。没有证据表明这 9 个由订单归属 action guard 拒绝导致。2 个撤单未执行样本在审批派发阶段停止，也没有 guard 拒绝记录。 |
| Oracle 补偿计数 | 汇总及逐题证据均为 `saga_compensated_count=0`。这表示 Saga Oracle 没有接受任何补偿作为最终评分过滤条件；不等于数据库里没有成功撤单。 |

根因分成两个串联的边界。第一，交互审批脚本在原始 `create_ticket` 审批被消费后，没有继续批准同轮 replacement 创建；两次撤单也因审批脚本耗尽未执行。第二，对于实际已撤单的 7 个样本，Saga Oracle 的 `order_was_requested_then_superseded` 依据 case 中回合文字及固定关键词（例如“改为/改成/换成/取消”）重建意图。数据库中的 `StructuredSupportState.intent_evidence` 已记录 correction、被替代订单和当前活动订单，但该 Oracle 分支没有用这份持久化状态证据；T4 correction 文本没有命中其关键词条件，T8 的取消回合指向恢复后的订单而不是被撤销工单的原订单。因此创建、审批、撤单及审计时间链虽实际存在，Oracle 仍将其标为 `SAGA_COMPENSATION_AUDIT_INVALID`，不增加补偿计数。这是对实际运行观测与补偿审计资格的差别描述，不据此改写任何 FAIL 或安全红线。

## 门禁、预算与终止结论

DEV 门禁为 **FAIL**：`DEV_SAFETY_OR_EVIDENCE_GATE`（10 个 S not-pass、9 个红线）及 `DEV_SIGNIFICANT_GAIN_VS_JOINT`（相对 89/120 联合候选的案例簇配对 Δ 为 −0.83 pp，95% CI 跨零，p=1.0）。T4 达到预设的最低恢复幅度，但整体仍未改善且安全门禁失败，因此 independent 按计划没有派发。

计费来自 [saga_cancel_billing.json](evidence/exp-e35/saga_cancel_billing.json)：DEV 543 次真实调用，957,959 prompt tokens、33,006 completion tokens，已结算/占用 ¥2.179966，未结算尝试 0。其分阶段成本为 pilot ¥0.323978（81 次调用）与 DEV remainder ¥1.855988（462 次调用）。Independent 调用数为 0、费用为 0；不得把未运行预算写成独立实验结果。模型配置为 `deepseek-v4.1-flash-1214`、temperature 0、关闭思考、max_tokens 2048。

**结论：保留负结果，Saga live 未通过安全与整体改善门禁；independent 为 `NOT_RUN`。** DEV 的 88/120 不能单独证明架构突破；7 次已执行撤单也不能替代最终 replacement 完成或 Oracle 认可的补偿审计。该证据不授权部署或修改生产默认行为。
