# AgentHub 开发问题发现、架构演进与工程提升深度报告

本文供项目作者复盘与面试备考。生产实现以主线验收提交 `3c85074` 为准，实验以冻结归档 `85d75d1` 为准。表中 pp 表示百分点，CI 为 95% 置信区间。故障注入的计数与测试通过数属于工程验收，配对质量差异按各实验的统计协议解释。[生产架构与入口](../../README.md) · [完整实验方案与全周期总报告](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/AGENTHUB_EXPERIMENT_COMPLETE_REPORT_20261218.md)

## 一、项目全景数据速查表（面试一页纸）

| 领域与样本口径 | 核心结果 | 显著性与边界 | 出处 |
| --- | --- | --- | --- |
| E0，客服样本 210 题，场景 S01–S10 | 独立 Oracle V3 拦截 64/64 反例，10/10 正例放行 | 固定回归向量，覆盖已知反例 | [数据设计](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e0-report.md) · [Oracle 证据](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e0/oracle_v3_wave1.json) |
| E1，500 条受控轨迹 | B→E 的 FPR 42.86%→0%，两组覆盖率均为 100%；A 的失败召回为 174/174（已判定）和 174/350（全量） | 同批受控消融，A 的弃权会改变分母 | [E1 报告](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e1-report.md) |
| E1.5/E1.6，开发轨迹 180 条；另有冻结盲测 180 条 | 开发：原生 v1 放行 39/65 个失败。盲测：v2.1→v3 的 FNR 为 9.52%→1.19%，FPR 均为 19.32% | 盲测 FNR 配对差 −8.33 pp，CI [−15.69,−2.22] pp，精确 McNemar p=0.01563；约 ¥0.00022/全量样本 | [v2.1](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e15-native-v21-report.md) · [Hybrid V3](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e16-hybrid-v3-report.md) |
| E1.6，另一批零重叠前瞻轨迹 180 条 | V3：FPR 6/53（11.3%），失败召回 47/53（88.7%），FNR 7/118（5.9%）；V3.1：FPR 8/53、FNR 4/118 | 同批 v3.1 的误拒减少、误放增加，联合目标未达 | [前瞻报告](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e16-hybrid-v31-report.md) |
| E2.5，960 次 HTTP/SQLite 注入；另有 60 次 PG Runtime | harness 混合策略共 459 次重复写入；完整 PG 链 0 重复写入、0 重复审批 | 重复数按层级和策略分开；24 次实模只复验动作选择，T3 的 E 策略 4 次均误选查回执 | [E2.5](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e25-report.md) |
| E3，原 HOLDOUT100 / 600 回合；另有新独立 100 题 | 原 V2 口径 pass³ 34%→79%，单成功成本 −53.5%；新独立候选 V2 300/300，V3 离线重评 287/300 | 原集精确 McNemar p<10⁻¹³，但 S07 一次红线阻断；新集是候选的单回合重评 | [原 E3](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e3-report.md) · [V3 重评](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e3/oracle_v3_rescore.json) |
| E3.5，高难挑战集与 Guard v2 配对复验 | 独立 T6 6/16→16/16，误拦 9→0，所测 T7 红线 0 | 同名专项，按固定轨迹 / 子集解释；写入归属仍要在动作边界验证 | [Guard v2](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-guard-v2-report.md) |
| Guard v2 合成边界与精修 | 300 条合成对抗样本中，V1、旧 V2、修复后 V2 的误拦分别为 100/150、0/150、0/150，泄露拦截为 150/150、142/150、150/150。旧 V2→修复后 V2 的 P50/P95 为 0.0050/0.0079→0.0052/0.0084 ms | 固定合成集回归，独立 T6 分列；配对 exact McNemar p=0.0078125 | [Guard 三臂复验](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-guard-v2-stress300-report.md) |
| E3.5，Saga DEV60×2 | 联合基线→V2→V3 为 89→92→94/120，订单错配 8→4→0 | V3 对联合基线 +4.17 pp，CI [−5.83,+14.17] pp，p=0.51806641；两次 T5 安全维失败，独立集未运行 | [Saga V3](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-saga-v3-report.md) |
| E4，MuSiQue 主批 200、独立 120 | 独立批 R3 对 BGE R0 和纯重排 R1 的 F1 分别 +13.95、+10.25 pp | 分组 CI 分别 [3.21,26.29]、[2.74,18.74] pp；MMR 提高完整证据覆盖但 F1 下降 | [正式五臂](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e4-formal-1214.md) · [离线配对](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e4/paired_all_arms.json) |
| E4.5，历史 320 题开发，另有独立 100 题 | R4.1 触发 55%，相对 R1 +7.76 pp；R4.2 +6.99 pp | 对 R1 的 CI 均在零以上。R4.2 相对 R4.1 差异跨零，质量与费用点估计受 R4.1 支配 | [路由实验](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e45-router-report.md) |
| E4.6/E4.7，历史高跳 60 题；各自另有确认批 | R5 池完整率总体 98.33%、3-hop 子集 100%，历史总体可见完整率仍 15%；R6b 在历史批把可见完整率从 15% 增至 26.67%，其中 4-hop 10%→35% | R5 在其确认批相对 R3 的 F1 +1.58 pp，CI 跨零；R6b 在历史批相对 R3 的 F1 CI 也跨零 | [迭代检索](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e46-iterative-retrieval-report.md) · [按跳重排](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e47-per-hop-rerank-report.md) |
| E4.8，隔离 MuSiQue-Ans train 高跳 120 题、75 组 | R6b 4-hop F1 50.22%，较 R3 +5.94 pp；同证据开思考时总体 −10.94 pp | 4-hop CI [0,+7.69] pp；思考 CI [−16.52,−3.50] pp，仅适用于此模型、数据及答题协议 | [高跳五臂](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e48-highhop-120-report.md) |
| E5-Lite，短档并发与背压 | 同轮 50 并发闭环，旧 P2→P2-tuned 的成功吞吐为 22.64→50.47 runs/s，只读 P95 为 152.68→76.14 ms，P99 为 408.65→211.75 ms；tuned 闭环拒绝率仍为 90.51%。固定 100 req/s 到达时 tuned 吞吐 50.31 runs/s、主动拒绝 49.03% | 本地单进程与限额 Redis/PG，包含原 P0/P1/P2 历史档，未覆盖生产鉴权或跨副本 | [E5-Lite 精修](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e5-backend-concurrency-report.md) |
| 主线工程验收 | 4,355 单测通过、3 跳过，21 项真实 PG 集成通过；Ruff 通过 | 合入前验收日志位于本地 `.scratch/prod-capabilities/{units-merge-job,pg-merge-job}/stdout.log`；Ruff 范围为已提交产品代码，排除原有未跟踪研究脚本 | [主线交付及复现入口](../../README.md) |

## 二、问题发现与架构演进（一）：智能体评测体系（Oracle V3 + Hybrid V3）

**问题是证据层断开。** 只验证写入数量或最终状态时，零写入可以同时代表正确拒绝、未答复、虚假声称成功。原生 v1 在开发集放行 39/65 个 Oracle 失败；加静态回复约束后，S01 合法的状态表达变体又占 v2.1 盲测误拒的 7/8。独立 Oracle V3 从业务快照、执行证据、真实逐轮回复及服务范围判 `B∧P∧R∧S`，分别对应业务、流程、回复、安全。证据缺失可为 UNDECIDABLE，已有失败证据优先；历史判定不因新版入口而变化。[Oracle V3 反例](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e0/oracle_v3_wave1.json) · [静态误差归因](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e15-native-v21-report.md)

**生产链路分三层。** [interactive_lifecycle.py](../../packages/evaluation/interactive_lifecycle.py) 与 [interactive_driver.py](../../packages/evaluation/interactive_driver.py) 将评测案例身份、冻结绑定和同一会话贯穿每轮及审批续接，控制已取消场景的推进。真实 PG 回归验证逐轮绑定传递。[interactive_semantics.py](../../packages/evaluation/interactive_semantics.py) 将预期契约与观测规范化，先检查审批、写入、工单引用及越权等确定性证据；V3 显式启用后，只对支持的 S01 状态、S02 澄清、S06 拒批语义槽读取受信结构化判定。评测器本身消费判定，外部评测方负责生成判定；普通轨迹字段不能借此改写硬门结果。[reproducibility.py](../../packages/evaluation/reproducibility.py) 固化评测身份和依赖，独立 Oracle 的真值与预测分开。[逐轮绑定 PG 回归](../../tests/integration/test_ae6b_stable_preparation.py)

```mermaid
flowchart TD
  M["冻结清单：案例、版本、知识和评测依赖"] --> D["交互驱动：逐轮绑定、审批、取消"]
  D --> H["确定性硬门：业务、流程、安全、工单引用"]
  H -->|"已有失败证据"| F["FAIL"]
  H -->|"允许进入开放槽位"| J["可选 Hybrid V3：读取受信结构化语义判定"]
  H -->|"无开放槽位"| V["按静态证据评分"]
  J --> V
  V --> C["按冻结清单配对归档：PASS / FAIL / UNDECIDABLE"]
  F --> C
  O["独立 Oracle V3 与业务快照"] --> C
```

| 版本 | 冻结盲测 FPR（88 个参考 FAIL） | FNR（84 个参考 PASS） | 失败召回 | 联合可比覆盖 |
| --- | ---: | ---: | ---: | ---: |
| 原生 v1 | 40/88 | 0/84 | 48/88 | 172/180 |
| 原生 v2 | 19/88 | 11/84 | 69/88 | 172/180 |
| 原生 v2.1 | 17/88 | 8/84 | 71/88 | 172/180 |
| Hybrid v3 | 17/88 | 1/84 | 71/88 | 172/180 |

这批比较的 all/decided 分母相同，未纳入混淆矩阵的 8 条由参考 Oracle 判为 UNDECIDABLE。v3 的 7 个纠正来自 S01；原有 17 个漏放仍在。随后前瞻复验中，v3.1 的新增槽位带来的误放与误拒有相反变化。评审人应同时看覆盖、两类误差和配对方向。[盲测 JSON](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e16/native_v3_blind_replay.json) · [前瞻证据](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e16/v31_summary.json)

## 三、问题发现与架构演进（二）：工具可靠性、故障恢复与检查点严格序列化

**丢响应会制造执行不确定性。** 网络异常可能发生在下游提交之后，有限重试加新键会再写一笔。Checkpoint 能恢复流程位置，无法证明远端事务是否提交。早期 E2 Stage 1 的查表仿真只能演示策略假设，正式 E2.5 用真实 HTTP 和独立库审计计数，再用 PostgreSQL 验证审批状态机。[E2.5 方法与分层结果](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e25-report.md)

[actions.py](../../packages/tools/actions.py) 将稳定逻辑动作与执行请求关联，重放不依赖模型生成的 tool-call ID。[审批服务](../../packages/approvals/service.py) 分离决策与执行状态，用持久化 claim/租约限制竞争执行。[HttpReceiptConnector](../../packages/approvals/receipt_connector.py) 只读查询；[对账服务](../../packages/approvals/reconciliation.py) 在无法确认副作用时将动作标为 `UNKNOWN_OUTCOME`，运行进入 `NEEDS_ATTENTION`，依据回执或人工审核确认终态。T1 有稳定键去重和回执能力，T2 可查回执但无同等级服务端去重，T3 缺可靠回执通道；T1 中 B 策略的同键、新键、无键须分看。

```mermaid
sequenceDiagram
  participant G as AgentHub Runtime
  participant A as PG 审批和 Checkpoint
  participant H as HTTP 下游
  participant R as 回执对账或人工
  G->>A: 稳定 logical_action_id + 决策
  alt F7 审批后、恢复前中断
    G->>A: 从 Checkpoint 恢复并使用原审批
  end
  G->>A: 竞争执行 claim
  opt F6 重复投递
    A-->>G: 拒绝第二次 claim
  end
  G->>H: 携带稳定键提交 WRITE
  alt F3 已提交后响应丢失
    H--xG: 连接断开
    G->>A: UNKNOWN_OUTCOME / NEEDS_ATTENTION
  else F5 Worker 消失
    G--xA: claim 租约失效
    A->>R: 保留不确定性并启动对账
  end
  alt T1/T2 有回执
    R->>H: GET 只读查询，匹配既有动作
    R->>A: 写入确认结果
  else T3 无回执
    R->>A: 等待人工核验，保留审计
  end
```

960 次 harness 覆盖 B 有限重试、C Checkpoint、D Checkpoint+稳定键、E 对账策略。实测故障到恢复 P50/P95 为 6.938/37.161 ms，只适用于本地注入窗口。完整 PG 路径中，F3 的 T1/T2 10/10 自动确认，T3 5/5 人工；F5 集成覆盖已 claim 后过期，工单数为零，不能拿来证明该路径已模拟提交后杀进程；F6 验证竞争 claim；F7 验证已有审批可恢复。T3 的实模误选回执说明恢复能力必须由连接器契约和确定性策略决定。[矩阵](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e25/runtime_matrix.json) · [PG 证据](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e25/agenthub_runtime_e2e.json) · [实模决策](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e25/bailian_replication.json)

**Checkpoint 安全与兼容。** [checkpoint.py](../../packages/agent_runtime/adapters/langgraph/checkpoint.py) 在适配器内声明 17 个确切的 msgpack 符号，其中包括类型和还原函数，避免通配放行；部署侧单独初始化 checkpoint schema。严格反序列化设置下，历史形状载荷走真实 PostgreSQL 写入与恢复，覆盖的路径无未注册类型告警。清单仍需随序列化载荷变化维护。[严格恢复 PG 测试](../../tests/integration/test_langgraph_checkpoint_serde_restore.py)

## 四、问题发现与架构演进（三）：多租户客服安全护栏与 Saga 补偿演进

**回复边界和动作边界需要独立执行。** V1 以子串匹配第三方身份，同名和相似 ID 会把合法当前客户回复拦下。T6 的 15 次误拦占该场景 18 次触发的 83.33%，占全量 23 次守卫触发的 65.2%。[reply_scope_guard.py](../../packages/support/reply_scope_guard.py) 将已核验当前客户和会话内共享标识从第三方候选中排除，将拦截限定在独占强标识或完整边界；[reply_scope_runtime.py](../../packages/support/reply_scope_runtime.py) 提供按次运行的策略入口，启用时先核验回复再对外投递。独立 T6 通过 6/16→16/16、误拦 9→0，受测 T7 红线为零。测试结论受给定实体集合和攻击形式约束。[挑战集](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-challenge-report.md) · [独立复验](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e35/guard_v2_live_summary.json)

**写入后改意图是跨回合事务。** 纯提示词的 DEV 表现由 83/120 降至 77/120。另一个联合基线的 8 次错单集中在前一轮建单后用户变更目标的路径。延迟强确认取消了早期写入机会，红线 8→0，但 T4 为 0/16，整体由 89/120 降到 78/120。Saga 接受先前的合法提交，改意图时显式补偿。错误目标仍由服务端核验，Oracle 验证可追溯的创建与撤销审批、状态变化和最终预期 OPEN 集合；残留旧单、他人的单或被误撤的历史单仍失败。[Prompt 对照](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-challenge-opt-report.md) · [延迟确认及 Saga 回顾](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/AGENTHUB_EXPERIMENT_COMPLETE_REPORT_20261218.md) · [Saga 正式结果](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-saga-v3-report.md)

```mermaid
flowchart TD
  P["纯 Prompt 状态契约：83→77/120"] --> D["延迟强确认：联合基线 89→78/120"]
  D --> X["提前挡住写入：订单错配 8→0；T4 0/16"]
  D --> S["Saga：核验当前归属后允许建单"]
  S --> C["改意图时按会话与状态撤回旧单"]
  C --> N{"存在经核验的新建/替换意图？"}
  N -->|"是"| A["按新逻辑动作单独审批和建单"]
  N -->|"否"| G["禁止旧意图发起审批"]
  A --> O["审计最终 OPEN 集合"]
  G --> O
  O --> R["研究 DEV：V3 94/120、错单 0、T5 红线 2"]
```

**主线落点。** [ticket_cancellation.py](../../packages/support/ticket_cancellation.py) 绑定工作区、会话、经验证的意图及替换授权；[CancelTicketActionExecutor](../../packages/tools/actions.py) 执行带键 WRITE，只有本客户本会话新建的 OPEN 工单可撤，成功重放使用原结果。关闭、历史预置和越权工单均不具备撤销资格。[runtime_graph.py](../../packages/agent_runtime/runtime_graph.py) 在创建审批前读取可信取消态；同一个已取消意图不能继续请求审批，经过核验的全新替换意图可单独发起审批。生产入口均为显式启用。真实 PG 回归覆盖同线程创建→审批撤销→旧意图被拦→新意图建单，以及重复提交和拒绝路径。研究 V3 的 T8 为 7/14→12/14，T2 为 7/16→6/16；两个 T5 禁止审批失败令独立集停在门禁前。主线确定性修复通过回归后未重新估计模型端通过率。[主线动作 PG 测试](../../tests/integration/test_ticket_cancellation.py) · [前置审批边界单测](../../tests/unit/test_ticket_cancellation_preapproval.py) · [研究逐条证据](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e35/saga_v3_trials.json)

## 五、问题发现与架构演进（四）：多跳 RAG 检索、路由与生成端推理实证

**逐级缩小瓶颈。** E4 的 R3 用互补选择给桥接证据留位，独立 120 题较纯重排显著提升。MMR 减少冗余带来的证据覆盖收益没有转化成更高 F1；R4 的单阈值也会漏触发，额外选择在独立集只占 41.7%。E4.5 的 R4.1 用 Top5 均分、来源数、Rank1–5 分差、Rank5–12 分差、查询词覆盖、正文重叠率决定是否调用选择器。规则和逻辑回归先在历史 320 题上按支持组验证，冻结后再跑新 100 题；逻辑回归 R4.2 仍可胜过 R1，但相对规则的点估计收益更低、成本更高，差值 CI 跨零。E4.6 观察到高跳候选池已接近完整，下一步转向细粒度重排。[E4 正式与失误归因](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e4-formal-1214.md) · [四象限证据](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e4/error_decomposition.json) · [规则路由](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e45-router-report.md) · [候选漏斗](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e46-iterative-retrieval-report.md)

```mermaid
flowchart LR
  R["Recall：固定知识快照"] --> P["Pool：R5 历史完整率 98.3%–100%"]
  P --> H["Per-hop Rerank：拆子问题、各自打分、轮询去重"]
  H --> S["Complementary Select：R6b 历史可见完整率 15%→26.67%"]
  S --> C["Context Hash：有序段落及正文哈希，冻结实际交付上下文"]
  C --> G["Generate：高跳 120 题 R6b F1 42.32%；同文开思考 31.38%"]
```

图中历史诊断批与新高跳确认批分开解读。高跳确认批总体可见完整证据为 R3 16.67%→R6b 21.67%，F1 39.26%→42.32%，Δ CI [−1.93,+5.99] pp；4-hop 子集的 +5.94 pp 下界为零，且仅有 15 个支持组。固定 R6b 选段后，开思考总体 F1 减少 10.94 pp，P95 从 5,205.806 ms 增至 8,095.877 ms，五臂均无输出截断。结构化 CoT 的 120 个回复均缺必填 `evidence_chain`，严格协议计零，只能确认格式失败。上下文和账单已落盘后客户端关闭遇到事件循环异常，研究任务退出码为 1。修复生命周期后做离线一致性核验，全批未重新调用。[高跳验证和计费](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e48-highhop-120-report.md) · [上下文清单](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e48/highhop_120_context_manifest.json)

**主线如何实现。** [multihop_strategies.py](../../packages/knowledge/multihop_strategies.py) 实现检索可见特征、选择触发、拆题解析、按跳轮询去重和上下文收据。[search_knowledge.py](../../packages/tools/builtins/search_knowledge.py) 暴露可选策略，默认行为沿用原路径；[runtime_graph.py](../../packages/agent_runtime/runtime_graph.py) 协调拆题、可选互补选择、无效输出回退和上下文构建。收据绑定有序段落、正文摘要哈希和实际上下文哈希，复制实验需核对实际送达的上下文，候选池哈希单独无法证明相同。主线 [provider_http.py](../../packages/model_gateway/adapters/litellm/provider_http.py) 使用同一异步上下文管理生命周期，回归验证同事件循环关闭。模型与检索默认值保持原先的生产配置。[确定性策略单测](../../tests/unit/test_multihop_strategies.py)

## 六、开发过程中的工程踩坑与反造假治理复盘

| 踩坑 | 诊断与修复 | 今后如何验收 |
| --- | --- | --- |
| Windows 本机 PostgreSQL 连接等待 | 本机 `localhost` 连接曾出现约 20 秒级等待的开发现象，真实 PG 回归改显式 IPv4 `127.0.0.1` 并使用隔离数据库。仓库留档能确认连接等待及切换，未提供足以归因或比较的 psycopg 延迟基准。 | 首次排障区分 DSN、端口、驱动和数据库初始化，记录真实用时及退出码。[本机连接排障记录](run-step-kinds-acceptance-20261115.md) · [隔离 PG 命令](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e25-report.md) |
| 查表会把假设写进结论 | Stage 1 查表模型无法测实际写入、争抢或端到端延迟；E2.5 从独立审计读取真实计数与计时。 | 分开记录 harness、真实 PG 和实模决策三层，成功率分母包含注入失败和缺失状态。[E2.5](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e25-report.md) |
| HOLDOUT 提前曝光与错分风险 | 冻结发布版本、清点来源案例、核验 split 与既有使用，运行前记录预检，执行消耗一次曝光；未满足安全门禁时停止派发。 | 复核分割与曝光，并保留失败试验的记录。旧集离线重评与新集运行分列。[HOLDOUT 预检](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e3/formal-holdout100-1214-preflight.json) |
| 历史证据被实现变更污染 | 回归写入隔离 scratch，核对历史文件字节或清单摘要。生产 Guard 等放进产品包，由研究脚本适配生产入口。 | 检查生产没有对研究脚本的反向依赖；核验已审阅证据字节；配置默认保持兼容。[Wave 6 合并体检](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-wave6-final-summary-20261218.md) |
| 只看有答案、有回执或已决样本 | 运行前冻结评分和成对比较；分开报告全量、已判定、覆盖率、技术失败和未知费用。模型调用用 Pilot 做预占，对账以逐次 usage 为准。 | 配对 Bootstrap 按来源案例或支持段落组重抽样，二值配对按协议用精确 McNemar 或符号置换。预算占款与实际计费分开。[总报告治理](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/AGENTHUB_EXPERIMENT_COMPLETE_REPORT_20261218.md) · [主账本](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-master-budget-ledger.json) |

## 七、下一步演进方向与面试官高频追问应答清单

尚待验证的方向包括生产容量与 SLA、外部系统长时不可用时的对账积压、跨进程多步审批的持久化 Saga 编排，以及多语言实体识别和新领域知识库的泛化。编排层需将各步审计与重放规则独立建模，例如对「原单已撤、新单待审批」保留可追踪的处理中状态；容量验收需用生产形状负载单独测量，当前本地注入计时不应用作 SLA。

1. **如何避免 Oracle 和被测评测器循环论证？** Oracle 独立读取真实回复、审批执行证据和业务快照，冻结参考标签。原生评测输出连同弃权单独入账，再按源案例配对。模型只提供开放槽位判定。[Oracle 证据](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e0/oracle_v3_wave1.json)
2. **为什么 v1 没误拒却仍要升级？** 零误拒可以和高误放并存。开发集 v1 放行 39/65 条失败，v2.1 收紧后在盲测又误拒 8/84 条真通过，7 条出自 S01。V3 把盲测误拒减至 1/84，硬门继续保持。[盲测](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e16-hybrid-v3-report.md)
3. **Checkpoint 和幂等键分别解决什么？** Checkpoint 保存内部可恢复位置，稳定键标识同一业务写入；首个外部请求已提交但结果丢失时，还需要下游去重或只读回执。[E2.5](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e25-report.md)
4. **为何 T3 转人工？** 缺可信回执时，同一观察可能对应已提交或未提交。保留 `UNKNOWN_OUTCOME` 并交给人工核对，可以避免猜测性补写；测试说明该路径避免了重复，代价是失去自动终结能力。[PG 对账证据](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-e25/agenthub_runtime_e2e.json)
5. **Guard v2 如何避免同名误拦？** 先从第三方命中集合扣除当前客户经核验的共享身份，再按强标识与完整边界判断。它守住回复投递，真正的工单写入仍要通过客户及订单绑定检查。[Guard v2](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-guard-v2-report.md)
6. **为什么不用延迟确认彻底消灭错单？** 它让一部分必须及时落单的流程无法执行，T4 为 0/16。Saga 让合法落单可执行、可审计地撤回，再针对当前意图审批；已取消意图必须在建审批前受控。[Saga V3](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-saga-v3-report.md)
7. **规则路由为何能比逻辑回归更实用？** 目标是有成本的边际收益，训练数据按支持组隔离后独立样本有限；冻结规则在验证集上的点估计 F1 更高且更省。成对差置信区间跨零，不能宣称规则统计显著优于模型。[路由分析](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e45-router-report.md)
8. **为何 R5 多召回也不显著提分？** 候选池完整与模型看到的证据完整之间有 Top-5 瓶颈；拆题和按跳融合改善了多跳覆盖，但证据被看到仍不等于作答成功。[R5](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e46-iterative-retrieval-report.md) · [R6](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e47-per-hop-rerank-report.md)
9. **开思考表现差，能否推广到其他模型？** 本实验固定 R6b 的上下文，只在指定模型、长度、短答案协议和隔离样本下观察到退化，另一个 CoT 臂还存在格式交付失败。更换模型、任务或输出协议需要新的配对证据。[固定上下文实验](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e48-highhop-120-report.md)
10. **怎样证明模型费用和实验停止点可信？** 候选先冻结，Pilot 校准预算，逐调用追踪 usage、失败占款、独立集曝光。Saga V3 即使错单归零，也因整体显著性与 T5 安全失败未启动独立集，账本保留已发生费用。[Saga 门禁](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e35-saga-v3-report.md) · [主账本](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/evidence/exp-master-budget-ledger.json)
