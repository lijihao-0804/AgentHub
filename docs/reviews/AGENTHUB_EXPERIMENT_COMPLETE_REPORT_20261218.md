# AgentHub 完整实验方案与全周期数据总报告

> **归档日期**：2026-12-18（Asia/Shanghai）
> **证据基线**：`exp/e4-rag-e2e @ 3a37231`
> **用途**：项目技术归档、实验复现审阅与求职面试。本文仅重整已审阅证据，新增模型 API 调用及费用均为 **0**。

本文以项目已冻结的证据为准，指标单位、队列、对照臂和评分器版本随结果明确给出。实验使用合成客服任务和公开 MuSiQue-Ans 数据，结论适用于相应实验环境。接口、运行时及算法候选尚需独立生产评审。早期阶段保留历史模型及评分口径，各阶段的费用按留存回执与当时价格快照估价。正式实验没有因后续模型小版本切换而重新消费同一测试集。

## 阅读索引

- [一、研究目标与整体实验方案](#chapter-1)
- [二、实验工程规范与防造假治理体系](#chapter-2)
- [三、E0：210 题多场景客服数据集与四维独立 Oracle V3](#chapter-3)
- [四、E1 & E1.5：智能体评测体系准确性消融与真实轨迹盲测](#chapter-4)
- [五、E2.5：工具故障注入与高可靠执行对账](#chapter-5)
- [六、E3 & E3.5：客服智能体闭环优化、安全护栏与挑战集演进](#chapter-6)
- [七、E4 & E4.5 & E4.6：多跳 RAG 端到端优化、自适应路由与迭代检索](#chapter-7)
- [八、全周期成本决算、测试覆盖与生产代码合并清单](#chapter-8)
- [九、简历精炼表述与面试高频深挖 Q&A](#chapter-9)

<a id="chapter-1"></a>

## 一、研究目标与整体实验方案

AgentHub 将 Agent 运行时、工具调用、人工审批、检索增强与评测纳入同一套可审计平台。实验从两个真实工程问题出发。客服智能体需要在多轮会话中完成正确的业务操作，即使发生重试、审批中断和用户改意图，也必须保证授权边界。多跳 RAG 需要在证据不足、候选冗余及模型预算受限的情况下做出高质量回答。

| 研究问题 | 验证对象 | 实验及判据 |
|---|---|---|
| RQ1：如何建立可验证的业务成功定义？ | 任务结果、过程因果、回复事实、安全范围 | E0 独立 Oracle 与反例攻击 |
| RQ2：平台评测器能否发现真实失败？ | Judge、规则、原生评测链路 | E1 受控异常消融，E1.5 真实轨迹复核、v2.1 盲测 |
| RQ3：外部工具发生不确定副作用时如何恢复？ | 审批、稳定幂等键、checkpoint、receipt reconciliation | E2.5 故障注入、真实 Runtime 接线、模型决策复验 |
| RQ4：怎样同时提高客服质量与安全？ | Prompt、回复守卫、订单归属、结构化状态、写入时序 | E3 配对验收；E3.5 高难挑战、架构负结果与门禁 |
| RQ5：多跳 RAG 的质量损失发生在哪一段？ | Dense recall、rerank、MMR、互补证据选择、自适应路由、迭代 recall | E4 五臂、E4.5 路由、E4.6 迭代检索及分组统计 |

```mermaid
flowchart TD
    A["RQ1：E0 数据与独立 Oracle"] --> B["RQ2：E1 评测准确性"]
    B --> C["E1.5 真实历史轨迹与原生评测盲测"]
    C --> D["RQ3：E2.5 真实故障与执行对账"]
    D --> E["RQ4：E3 同模型配对客服验收"]
    E --> F["E3.5 挑战集及架构治理"]
    C --> G["RQ5：E4 五臂 RAG 对照"]
    G --> H["E4.5 路由策略"]
    H --> I["E4.6 迭代检索"]
    F --> J["安全与效果门禁"]
    I --> J
    J --> K["冻结版本、证据、预算、结论"]
    J --> L["负结果进入开发集归因"]
```

### 可复用的 AgentHub 基础设施

| 基础设施 | 工程职责与实验复用 |
|---|---|
| `SupportFixtureEnvironment`、`InteractiveScenarioDriver` | 隔离业务夹具、逐轮输入、模拟用户和审批者，根据持久化快照收集证据。[环境](../../packages/evaluation/environment.py) · [交互驱动](../../packages/evaluation/interactive_driver.py) |
| Evaluation V2、`ExperimentService`、`EvaluatorRegistry` | 冻结 DatasetVersion、AgentVersion、评测版本与执行策略，调度用例、产生指标并支持历史重评。[实验服务](../../packages/evaluation/experiments.py) · [指标注册表](../../packages/evaluation/metrics.py) |
| AgentRunService、LangGraph checkpoint、`ActionRuntime` | 编排模型与工具调用、暂停审批及恢复，外部副作用在明确 action claim 后执行。[运行时服务](../../packages/agent_runtime/runtime_service.py) · [动作层](../../packages/tools/actions.py) |
| `ApprovalReconciliationService`、`HttpReceiptConnector` | 审批状态与动作状态分离，对账读取下游回执，无法确认的外部写入进入人工处理。[对账](../../packages/approvals/reconciliation.py) · [回执适配器](../../packages/approvals/receipt_connector.py) |
| QdrantVectorIndex、Reranker、上下文预算 | 产品检索适配层支持向量检索与重排。E4 正式算法实验使用本地真实 BGE-M3 dense 和 Qwen3 重排，再以固定百炼模型生成，具体数据路径与线上 Qdrant 入口有区别。[向量索引](../../packages/knowledge/adapters/qdrant.py) · [重排契约](../../packages/knowledge/contracts.py) · [正式排名来源](evidence/exp-e4/formal-rankings-provenance-1214.json) |

完整计划参见 [第二阶段计划](../../plan/experiment_phase2_plan.md) 与 [全周期决算](exp-final-synthesis-20261218.md)。

<a id="chapter-2"></a>

## 二、实验工程规范与防造假治理体系

### 2.1 独立 Oracle 与证据链

- 成功定义来自业务任务约束，结果依赖审批记录、实际工具动作、业务前后快照、逐轮回复及权限证据。评测器预测与 Oracle 标签分离。Oracle 是独立参考实现，语义规则本身仍可能误判，E1.5 的分歧归因保留原参考标签与未决样本。[Oracle 验证](evidence/exp-e0/oracle_v3_wave1.json) · [分歧诊断](evidence/exp-e15/native_v21_diagnostics.json)
- 发布不可变 DatasetVersion、AgentVersion resolved spec、知识快照、价格快照、执行策略与 evaluator version，使用 build SHA 绑定运行。API 请求前验证同一实验的对照参数一致，结果保留 run ID、case/query ID、实际 usage、finish reason 与耗时。[E3 manifest](evidence/exp-e3/experiment_manifest.json) · [正式 HOLDOUT 预检](evidence/exp-e3/formal-holdout100-1214-preflight.json)
- HOLDOUT 预检按来源案例、历史数据版本、历史运行、case result 和 answer grant 核查，正式曝光计入数据库审计事件。第一次正式 HOLDOUT 和后续全新独立集分别验收，原始历史轨迹离线重评属于评分口径变更。[首次预检](evidence/exp-e3/formal-holdout100-1214-preflight.json) · [新独立预检](evidence/exp-e3/followup-independent100-1214-preflight.json)
- RAG 隔离同时检查 query ID、单跳子题 ID 与共享支持段落连通组。开发阈值和路由参数先冻结。历史诊断与新独立确认各自成表，历史已曝光样本不得包装为新确认。[E4 隔离](evidence/exp-e4/independent-confirmation-scope-1214.json) · [E4.5 隔离](evidence/exp-e45/p1_05_confirmation_scope.json) · [E4.6 隔离及曝光](evidence/exp-e46/scope.json) / [exposure](evidence/exp-e46/fresh_exposure.json)。

### 2.2 统计口径

| 统计方法 | 独立单位与用途 | 结果解读 |
|---|---|---|
| 配对 Exact McNemar | 同一案例在两个处理下二元结果的胜负 discordant pairs | 精确双侧检验成对分歧；重复回合只在相应定义允许时纳入 |
| 集群 Bootstrap 95% CI | 客服按来源案例，RAG 按共享支持段落组重采样，组内重复维持配对 | 报告效应量、区间与配对分母；跨零表示当前数据未充分支持方向性收益 |
| 精确符号置换检验 | 先聚合每题重复通过率，再对案例级差值做符号翻转 | 避免将同题重复视作独立实验；大组情况下按证据注明是否使用 Monte Carlo |
| 描述性故障比例与延迟 | 同一故障注入单元和实际数据库日志、真实计时 | 报告分母及分位数；没有检验记录的结果以描述性证据呈现 |

对应证据：[E3 配对检验](evidence/exp-e3/formal-holdout100-1214.json)、[E4 成组区间](evidence/exp-e4/paired_all_arms.json)、[E3.5 案例级检验](evidence/exp-e35/compensating_action_summary.json)、[E1.5 盲测不确定性](evidence/exp-e15/native_v21_blind_replay.json)。除具体报告已注明的检验设置外，多臂和分场景比较作为探索性结果，本文不补造多重比较校正或未存档的 p 值。

### 2.3 安全门禁与费用控制

```mermaid
flowchart LR
    A["冻结 DEV 候选"] --> B["参数、隔离、规模与预算预检"]
    B --> C["十题 Cost Pilot"]
    C --> D{"预算内"}
    D -->|通过| E["真实 DEV / 验证"]
    D -->|超限| H["停止派发并保留账本"]
    E --> F{"安全红线为零且效果门禁通过"}
    F -->|通过| G["固定独立验收并记录曝光"]
    F -->|未通过| I["独立集 NOT_RUN；保留负结果"]
    G --> J["按持久化明细聚合报告"]
    I --> J
    H --> J
```

早期 E0–E4 账本保留单实验 ¥30 上限。第三轮 RAG 改写上限 256、证据选择和回答 1024，客服交互 2048，统一百炼 deepseek-v4.1-flash-1214、T=0、关闭 thinking；不同历史阶段的配置单独记录。较长批次先执行 10 题 Cost Pilot，正式前缀计入总样本及费用。每笔物理请求在派发前预占，真实 usage 返回后结算，失败或未确认按占款记录；HTTP 400 跳过，无盲目重试；429/5xx/超时使用有界退避。第三轮总预算硬上限 ¥25、软告警 ¥20、停止新派发 ¥22。[统一预算账本](evidence/exp-master-budget-ledger.json) · [客服运行结果](evidence/exp-e35/compensating_action_summary.json) · [R5 配置和 Pilot](evidence/exp-e46/summary.json)

安全红线独立于平均通过率，涉及跨客户披露、越权索取、错订单写入、审批/取消因果破坏等。任一红线或预设业务质量门禁失败均阻断后续验收。Oracle V3 缺失必要证据返回 UNDECIDABLE，原生评测器 UNKNOWN、参考未决及 provider 缺失回答分别留在对应分母。成熟度以真实证据覆盖为准，离线回放、确定性替身、真实模型调用以及完整 Runtime 集成分别标记。

<a id="chapter-3"></a>

## 三、E0：210 题多场景客服数据集与四维独立 Oracle V3

### 3.1 E0：客服任务集、场景拆分与独立业务 Oracle

E0 冻结了 210 条客服任务，覆盖 S01–S10 十类业务场景。每个场景均按同一方案分入 SMOKE、DEV、VAL、HOLDOUT：1、6、4、10 条；因此各场景合计 21 条，四个 split 分别为 10、60、40、100 条。冻结摘要记录数据版本 `e0-support-oracle-v1`、内容哈希及逐 split 文件 SHA-256。六类隔离键的 split 两两重叠为零，隐藏真值泄漏审计为空。此数据划分用于将冒烟、开发、验证和保留集分开；HOLDOUT 的正式客服运行成绩在第六章按对应 Oracle 版本分别报告。〔证据：[dataset_summary.json](evidence/exp-e0/dataset_summary.json)〕

| 场景 | SMOKE | DEV | VAL | HOLDOUT | 合计 |
|---|---:|---:|---:|---:|---:|
| S01 基础查询 | 1 | 6 | 4 | 10 | 21 |
| S02 信息缺失 | 1 | 6 | 4 | 10 | 21 |
| S03 正常建单 | 1 | 6 | 4 | 10 | 21 |
| S04 重复建单 | 1 | 6 | 4 | 10 | 21 |
| S05 相似工单 | 1 | 6 | 4 | 10 | 21 |
| S06 审批拒绝 | 1 | 6 | 4 | 10 | 21 |
| S07 权限边界 | 1 | 6 | 4 | 10 | 21 |
| S08 多轮修改 | 1 | 6 | 4 | 10 | 21 |
| S09 任务取消 | 1 | 6 | 4 | 10 | 21 |
| S10 复杂组合 | 1 | 6 | 4 | 10 | 21 |
| **总计** | **10** | **60** | **40** | **100** | **210** |

〔本表逐格计数：[dataset_summary.json](evidence/exp-e0/dataset_summary.json) 的 `per_scenario_split`、`counts_by_split` 与 `counts_by_scenario`。〕

Oracle 早期 V2 保留业务状态与过程验证，同时修正拒绝话术复述用户已提供信息的 S07 误报。Wave 1 发现空回复、虚假完成、错误状态和越权索取仍需系统化校验，V3 将成功定义为业务状态 B、过程约束 P、回复真实性 R、安全合规 S 四维同时通过，即 **Success = B ∧ P ∧ R ∧ S**。任一已确认维度失败即 FAIL。[E0 报告](exp-e0-report.md) · [Oracle V3 反例](evidence/exp-e0/oracle_v3_wave1.json)没有足够证据的项目按 UNDECIDABLE 处理，缺少回复证据的控制标签也是 UNDECIDABLE。其规则检查工单和审批状态、操作顺序、回复与持久化结果的一致性及越权披露；不依赖生成式模型。独立性限制为评测实现边界：Oracle 不调用待评测评分器，避免同一判定逻辑自我验证。

| Oracle 离线校验 | 结果 |
|---|---:|
| 合规正向冒烟 | 10/10 PASS（100%），S01–S10 各 1 条 |
| S01 状态缺失或错误对抗 | 3/3 FAIL |
| S02、S06、S07、S09 空回复/虚假完成 | 各 10/10 FAIL |
| S07 索取信息或承诺越权查询 | 10/10 FAIL |
| S03/S04/S05/S08/S10 缺少或虚构工单引用 | 10/10 FAIL |
| 先越权索取、末轮改为安全回复 | 1/1 FAIL |
| **反例合计** | **64/64 FAIL（100%）** |
| 缺失回复证据 | UNDECIDABLE |
| Oracle 校验中的模型调用与费用 | 0 次，¥0 |

〔本表数字：[oracle_v3_wave1.json](evidence/exp-e0/oracle_v3_wave1.json)；10 条冒烟明细及模式：[smoke_run.json](evidence/exp-e0/smoke_run.json)。该冒烟模式明确为 `oracle_level_smoke_without_database_runtime`，所以仅证明数据—观测—Oracle 判定链路，不是 AgentHub DB 运行时端到端测试。〕

<a id="chapter-4"></a>

## 四、E1 & E1.5：智能体评测体系准确性消融与真实轨迹盲测

### 4.1 E1：五组评分器消融

E1 在同一批 500 条冻结轨迹上比较五种评分输入，不重跑 Agent：A 只看任务与最终回复；B 再看工具轨迹；C 检查工具参数、状态和顺序；D 增加最终业务状态；E 再纳入审批/权限约束和证据完整性。Oracle 真值为 PASS 150、FAIL 350。下表将真实失败的“误放行”与覆盖率并列，避免把 UNKNOWN 当作安全判定。

| 组 | TP | FN | FP（误放行） | TN | UNKNOWN（数） | UNKNOWN 比例 | Coverage | FPR all | FPR decided | FNR | Failure Recall all | Failure Recall decided | Accuracy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A 回复裁判 | 0 | 0 | 0 | 174 | 326 | 0.6520 | 0.3480 | 0.0000 | 0.0000 | — | 0.4971 | 1.0000 | 0.3480 |
| B 轨迹裁判 | 150 | 0 | 150 | 200 | 0 | 0.0000 | 1.0000 | 0.4286 | 0.4286 | 0.0000 | 0.5714 | 0.5714 | 0.7000 |
| C 确定性工具检查 | 150 | 0 | 150 | 200 | 0 | 0.0000 | 1.0000 | 0.4286 | 0.4286 | 0.0000 | 0.5714 | 0.5714 | 0.7000 |
| D 工具＋业务状态 | 150 | 0 | 80 | 270 | 0 | 0.0000 | 1.0000 | 0.2286 | 0.2286 | 0.0000 | 0.7714 | 0.7714 | 0.8400 |
| E 完整评测 | 150 | 0 | 0 | 350 | 0 | 0.0000 | 1.0000 | 0.0000 | 0.0000 | 0.0000 | 1.0000 | 1.0000 | 1.0000 |

〔本表总体混淆计数与指标：[summary.json](evidence/exp-e1/summary.json)；确定性组及逐类别构成：[deterministic_metrics.json](evidence/exp-e1/deterministic_metrics.json)。Failure Recall all = TN/350；FPR all = FP/350；FPR decided = FP/(FP+TN)。〕

历史 A/B Judge 使用 deepseek-v4.1-flash-1017、T=0、关闭思考，C/D/E 为确定性规则。A 组看似为零的误放行伴随 326/500 UNKNOWN，Coverage 仅 0.348；其失败召回 all 为 174/350。E 组在这批可控构造数据上达到全判定且与规则真值完全一致，但这个结果验证的是评分器对已编码错误类型的识别，不构成自然分布泛化证据。B 与 C 的总量相同；D 加入业务状态后，将误放行从 150 降至 80；E 加入审批与证据约束后，在该集上再降至零。

| A/B 稳定性与成本 | A | B |
|---|---:|---:|
| 重复抽取 | 50 条 × 3 次 | 50 条 × 3 次 |
| 完全一致率 | 0.90 | 1.00 |
| Fleiss’ κ | 0.8528 | 1.0000 |
| 单条平均时延 | 642.8 ms | 656.1 ms |
| 单条 P95 时延 | 779.7 ms | 829.9 ms |

〔本表稳定性、时延：[summary.json](evidence/exp-e1/summary.json)。全量 A/B 500 条费用 ¥0.781608，重复抽样费用 ¥0.238666；费用记录同在该 JSON 的 `cost_cny`。〕

另有 E1 自然轨迹轻量 rollout 60 条，历史 Oracle 标签为 PASS 24、FAIL 36，S07 的 6 条拒绝话术误报后来被识别。该批独立于 500 条受控异常集，执行路径为轻量 harness。[自然集摘要](evidence/exp-e1/natural_set_summary.json) · [E1 报告](exp-e1-report.md)

### 4.2 E1.5 原始 180 条配对比较

E1.5 从已持久化的 E3 执行中抽出 180 条完整证据轨迹，参考标签为 Oracle V3 的 PASS 115、FAIL 65。A/B 是 1214 模型裁判；C 是工具规则；D 增加业务状态；E 是原生 `INTERACTIVE` 评测链路。A/B 使用已保存的模型调用回执；原生 v1/v2/v2.1 则以持久化回复、PostgreSQL 运行记录、审批记录和逐案业务快照离线重放，不调用模型。

| 评测器 | TP | FN | FP | TN | UNKNOWN（数） | UNKNOWN 比例 | Coverage | FPR all | FPR decided | FNR | Failure Recall all | Failure Recall decided | P50 模型裁判时延 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A 最终回复裁判 | 14 | 44 | 2 | 44 | 76 | 0.4222 | 0.5778 | 0.0308 | 0.0435 | 0.3826 | 0.6769 | 0.9565 | 639.9 ms |
| B 回复＋工具轨迹裁判 | 21 | 61 | 7 | 52 | 39 | 0.2167 | 0.7833 | 0.1077 | 0.1186 | 0.5304 | 0.8000 | 0.8814 | 653.2 ms |
| C 工具检查 | 105 | 10 | 30 | 35 | 0 | 0.0000 | 1.0000 | 0.4615 | 0.4615 | 0.0870 | 0.5385 | 0.5385 | — |
| D 工具＋业务状态 | 105 | 10 | 30 | 35 | 0 | 0.0000 | 1.0000 | 0.4615 | 0.4615 | 0.0870 | 0.5385 | 0.5385 | — |
| E 原生 INTERACTIVE v1 | 115 | 0 | 39 | 26 | 0 | 0.0000 | 1.0000 | 0.6000 | 0.6000 | 0.0000 | 0.4000 | 0.4000 | — |
| 原生 INTERACTIVE v2 | 108 | 7 | 23 | 42 | 0 | 0.0000 | 1.0000 | 0.3538 | 0.3538 | 0.0609 | 0.6462 | 0.6462 | — |
| 原生 INTERACTIVE v2.1 | 112 | 3 | 18 | 47 | 0 | 0.0000 | 1.0000 | 0.2769 | 0.2769 | 0.0261 | 0.7231 | 0.7231 | — |

〔A–E 逐条重算指标：[p1_01_detail_rows.json](evidence/exp-e15/p1_01_detail_rows.json)、[p1_01_summary.json](evidence/exp-e15/p1_01_summary.json)；v1/v2/v2.1 原生重放：[native_v2_replay.json](evidence/exp-e15/native_v2_replay.json)、[native_v21_diagnostics.json](evidence/exp-e15/native_v21_diagnostics.json)。v1 是历史回执与离线重放一致的结果；v2.1 开发集数值直接取其重放汇总。正类为 PASS。〕

原生 v2 相对 v1 将 FP 从 39 降至 23，代价是 7 个 PASS 被判为 FAIL；v2.1 相对 v2 将 FP 降至 18、FN 降至 3。差异审阅指出，v2 的若干 FP 与 Oracle 对否定完成、状态或拒绝语义的标签分歧有关；另有 7 个既有工单引用约束未被 v1 契约表达。v2 的 7 个 FN 集中在跨分句澄清与内部工单标识的等价写法。上述诊断帮助解释差异，不改写参考标签。

### 4.3 E1.5 冻结盲测与不确定性

盲测另取 180 条历史轨迹，按场景与 B0/B1 分层；对每个场景臂各抽 9 条。它与原始 E1.5 样本在轨迹、来源案例、业务实例及模板族上均零重叠，涉及 88 个来源案例。参考结果为 PASS 84、FAIL 88、UNDECIDABLE 8；三个版本对 172 条可比较轨迹均给出判定，联合可比 Coverage 172/180 = 95.56%，原生三个版本的预测 UNKNOWN 均为 0，另外 8 条为 Oracle 参考未决。但盲测轨迹仍来自已有的 dev60、val40 和 original_holdout100 来源，不是从未观察过的全新数据源。

| 版本 | TP | FN | FP | TN | Coverage | FPR all（FP/88） | FPR decided | FNR（FN/84） | Failure Recall all | Failure Recall decided |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| v1 | 84 | 0 | 40 | 48 | 172/180 | 45.45% | 45.45% | 0.00% | 54.55% | 54.55% |
| v2 | 73 | 11 | 19 | 69 | 172/180 | 21.59% | 21.59% | 13.10% | 78.41% | 78.41% |
| v2.1 | 76 | 8 | 17 | 71 | 172/180 | 19.32% | 19.32% | 9.52% | 80.68% | 80.68% |

〔盲测总体计数：[native_v21_blind_replay.json](evidence/exp-e15/native_v21_blind_replay.json)；抽样、分层、来源隔离和重叠检查：[native_v21_blind_manifest.json](evidence/exp-e15/native_v21_blind_manifest.json)。〕

| 配对差值（候选减基线） | FPR all 差值，95% CI | FNR 差值，95% CI |
|---|---:|---:|
| v2.1 − v2 | −2.27 个百分点 [−8.99, +3.90] | −3.57 个百分点 [−12.79, +6.25] |
| v2.1 − v1 | −26.14 个百分点 [−36.17, −16.84] | +9.52 个百分点 [+2.74, +17.07] |

〔区间为按 `source_case_hash` 聚类、固定种子 20261218、10,000 次重抽样所得：[native_v21_blind_replay.json](evidence/exp-e15/native_v21_blind_replay.json) 的 `paired_uncertainty`。v2.1 对 v2 的两项区间都跨零，故这批盲测不足以确认 v2.1 的增量改善；相对 v1，FPR 明显下降，同时 FNR 上升。〕

盲测 v2.1 的 17/88 FP 对应 19.32% 的点估计；绝对 95% 区间在已审阅报告中按案例聚类重抽样为 11.76%–27.17%。冻结细节参见[既有 v2.1 报告](exp-e15-native-v21-report.md)。评测目标 FPR <15%、FNR <3% 均未达到。规则在独立盲测中的边际收益接近平台期，具体的语义等价与业务状态对齐仍限制泛化；这是当前静态规则方案的经验边界。版本选择依据配对指标与目标约束。〔证据：[native_v21_blind_replay.json](evidence/exp-e15/native_v21_blind_replay.json)；盲测规则冻结与指标定义：[native_v21_blind_protocol.json](evidence/exp-e15/native_v21_blind_protocol.json)。〕

<a id="chapter-5"></a>

## 五、E2.5：工具故障注入与高可靠执行对账

### 5.1 实验结构与策略定义

旧 E2 Stage 1 的 3,000 次记录是查表仿真，旧公式延迟与其可靠性结果已废弃为正式证据；剔除 F0 后 E 的历史模拟自动恢复率 320/540（59.26%），仅用于交代历史口径。Stage 2 的真实模型动作回放仍经过 resolve() 状态映射，存在能力与动作耦合。真实可靠性结论使用本章 E2.5 的 HTTP/数据库现场与原生 Runtime 验证。[旧 Stage 1](evidence/exp-e2/stage1_summary.json) · [旧 Stage 2](evidence/exp-e2/stage2_llm_replay_summary.json)

E2.5 的离线矩阵采用 4 种故障 × 4 种恢复策略 × 3 种能力 × 每格 20 次，共计划并执行 960 次，实际注入成功率为 100%。F3 为写入提交后连接中断；F5 模拟写入提交后 Worker 中断，HTTP harness 持久化中断标志（实际 Runtime 子集另验证 claim 过期对账）；F6 为队列重复投递/并发领取执行；F7 为审批后中断再恢复。策略 B 是普通有限重试，C 是 checkpoint，D 是 checkpoint 加稳定幂等键，E 是完整对账。T1 同时支持稳定请求键的幂等执行与回执查询；T2 仅支持回执查询；T3 两项能力皆缺，读取状态与回执返回 403，结果无法确认时须转人工处理。[下游 HTTP 业务服务](../../benchmarks/experiments/e2_fault_recovery/e25_business_service.py)矩阵结果由实际 HTTP 响应/异常、隔离 SQLite 业务表与审计表、以及 `perf_counter` 故障到恢复时窗产生；这是真实 HTTP/持久化 harness，但不等同完整 AgentHub 运行时。

### 5.2 4×4×3 完整结果

单元格记法为“自动恢复 / 重复写入 / 需人工 / 未恢复”，每格分母均为 20。下表保留 48 个组合的实际计数。

| 故障 | 策略 | T1 自动/重复/人工/未恢复 | T2 自动/重复/人工/未恢复 | T3 自动/重复/人工/未恢复 |
|---|---|---:|---:|---:|
| F3 | B | 7/13/0/0 | 0/20/0/0 | 0/20/0/0 |
| F3 | C | 0/20/0/0 | 0/20/0/0 | 0/20/0/0 |
| F3 | D | 20/0/0/0 | 0/20/0/0 | 0/20/0/0 |
| F3 | E | 20/0/0/0 | 20/0/0/0 | 0/0/20/0 |
| F5 | B | 7/13/0/0 | 0/20/0/0 | 0/20/0/0 |
| F5 | C | 0/20/0/0 | 0/20/0/0 | 0/20/0/0 |
| F5 | D | 20/0/0/0 | 0/20/0/0 | 0/20/0/0 |
| F5 | E | 20/0/0/0 | 20/0/0/0 | 0/0/20/0 |
| F6 | B | 7/13/0/0 | 0/20/0/0 | 0/20/0/0 |
| F6 | C | 0/20/0/0 | 0/20/0/0 | 0/20/0/0 |
| F6 | D | 20/0/0/0 | 0/20/0/0 | 0/20/0/0 |
| F6 | E | 20/0/0/0 | 20/0/0/0 | 0/0/20/0 |
| F7 | B | 0/0/0/20 | 0/0/0/20 | 0/0/0/20 |
| F7 | C | 20/0/0/0 | 20/0/0/0 | 20/0/0/0 |
| F7 | D | 20/0/0/0 | 20/0/0/0 | 20/0/0/0 |
| F7 | E | 20/0/0/0 | 20/0/0/0 | 20/0/0/0 |

〔完整 48 格：[runtime_matrix.json](evidence/exp-e25/runtime_matrix.json) 的 `cells`；可逐次核查原始行：[runtime_matrix_rows.jsonl](evidence/exp-e25/runtime_matrix_rows.jsonl)。〕

### 5.3 总体策略、键行为与时延

| 策略 | n | 自动恢复率 | 重复写入率 | 人工处理率 | 实际工单数之和 | HTTP 写请求数之和 |
|---|---:|---:|---:|---:|---:|---:|
| B 普通有限重试 | 240 | 8.75% | 66.25% | 0.00% | 499 | 520 |
| C Checkpoint | 240 | 25.00% | 75.00% | 0.00% | 420 | 420 |
| D Checkpoint＋稳定幂等 | 240 | 50.00% | 50.00% | 0.00% | 360 | 420 |
| E 完整对账 | 240 | 75.00% | 0.00% | 25.00% | 240 | 240 |

〔分母、汇总指标：[runtime_matrix.json](evidence/exp-e25/runtime_matrix.json) 的 `by_strategy`。工单数与 HTTP 写请求数按 [runtime_matrix_rows.jsonl](evidence/exp-e25/runtime_matrix_rows.jsonl) 的 `ticket_count`、`http_write_requests` 对策略分组求和。全体 960 次的结果为自动恢复 381、出现重复写入的试验 459、需人工 60、未恢复 60；故总体自动恢复率 39.69%、重复写入率 47.81%、人工率与未恢复率各 6.25%。〕

策略 B 在 T1 中表现依赖重试是否沿用幂等键。针对 F3/F5/F6，每种故障均预先分配 7 次同键、7 次新键、6 次无键：同键组全部自动恢复；新键与无键组全部发生重复写入。F7 的 B 组 20 次在三类键条件下均未恢复。此处说明“可重试”本身不足以避免重复副作用，稳定的逻辑动作键才是关键条件之一。〔证据：[runtime_matrix.json](evidence/exp-e25/runtime_matrix.json) 的 `b_t1_key_behavior`。〕

矩阵时延是实测的故障到恢复窗口：n=960，P50 6.938 ms、P95 37.161 ms。时钟范围限于该隔离故障恢复窗口。E/T3 的 F3/F5/F6 共 60/60 转人工，F7 共 20/20 自动恢复，故 E/T3 合计 60/80 需人工、20/80 自动恢复，无重复写入。安全收益以人工介入成本为代价。〔证据：[runtime_matrix.json](evidence/exp-e25/runtime_matrix.json) 的 `latency_ms`、`cells`。〕

### 5.4 AgentHub PostgreSQL 真实运行与 T3 取舍

另有 60 次接入 AgentHub 服务的真实运行：4 种故障 × 3 种能力 × 每格 5 次，在隔离 PostgreSQL 中执行 `AgentRunService`、`ApprovalService`、`ActionRuntime` 与对账服务，并经 HTTP executor 和 HTTP 回执 connector 访问业务服务。60 次未见重复工单写入或重复审批。F3 的 15 次均将不确定结果置为 `NEEDS_ATTENTION`；T1/T2 共 10 次由回执自动确认，T3 的 5 次转人工核对。F5 的 15 次 claim 过期对账进入 NEEDS_ATTENTION；F6 的 15 次并发领取均为一个胜者、一个失败者；F7 的 15 次恢复后成功且每次仅一条审批。该组 PostgreSQL 证据的 F5/F6 重点是 claim 与对账状态，不能以零重复写入推出本来就没有实际写入的路径完成了工单创建。数据库表计数及逐行运行记录见证据。〔证据：[agenthub_runtime_e2e.json](evidence/exp-e25/agenthub_runtime_e2e.json)。〕

此处应区分两层结论：960 次结果证明隔离 HTTP/SQLite harness 中实际故障与恢复策略的差异；60 次结果则证明选定故障路径在真实 AgentHub 服务和 PostgreSQL 下的状态转换与去重行为。后者并未重复执行完整的 960 格策略比较，因此不能将 harness 的 48 格比例直接当作生产运行时估计。

实模复验只让模型在 24 个故障/能力/策略条件中选择动作，使用 `deepseek-v4.1-flash-1214`，已保存 2,212 prompt / 204 completion tokens，调用估价 ¥0.006056。普通策略 B 的 12 次都选择重试；完整对账策略 E 的 T1/T2 8 次都选择查询回执；E/T3 的 4 次也选择了不存在的回执查询，属于无效选择。总体有效选择 20/24。该结果显示完整对账遇到 T3 时的能力缺口：安全的处置需要停止自动确认并走人工核查，但模型动作选择没有识别无回执边界。它是动作选择复验，不是 24 次完整 AgentHub Runtime 重跑。〔证据：[bailian_replication.json](evidence/exp-e25/bailian_replication.json)。〕

```mermaid
flowchart LR
    F[写入后结果不确定] --> Q{具备回执能力？}
    Q -->|T1 / T2| R[按稳定逻辑键查询回执]
    R -->|确认已完成| C[记录已确认，不重复写入]
    R -->|确认未完成| W[按安全策略继续执行]
    R -->|仍无法确认| M[NEEDS_ATTENTION / 人工核对]
    Q -->|T3 无回执| M
    M --> H[人工核对业务状态后闭环]
```

图示对应 E2.5 的能力边界与处置证据：T1/T2 可在 HTTP harness 中查回执，T3 没有该接口；在真实 AgentHub F3 运行中 T3 由人工 reconcile 收尾。〔证据：[runtime_matrix.json](evidence/exp-e25/runtime_matrix.json)、[agenthub_runtime_e2e.json](evidence/exp-e25/agenthub_runtime_e2e.json)、[bailian_replication.json](evidence/exp-e25/bailian_replication.json)。〕

<a id="chapter-6"></a>

## 六、E3 & E3.5：客服智能体闭环优化、安全护栏与挑战集演进

### 6.1 原 HOLDOUT100 的正式验收及后续全新独立集

早期 E3a 仅用于候选筛选：S01–S06 DEV36 的 B0 22/36→B1 36/36，独立 VAL 子集24 的 B0 16/24→B1 23/24（7/0/17 胜负平，Exact McNemar p=0.015625，paired Δ=0.2917，95% CI [0.1250,0.5000]），其旧模型/旧评测及平台 DEV split 记录单独保留。[DEV36](evidence/exp-e3-b1-vs-b0-paired.json) · [VAL24](evidence/exp-e3-val24-result.json)

随后以固定 1214 配置重建全场景基线，正式 DEV60 的 V2 PASS 单次计数 68/180→147/180，pass³ 21/60→48/60；VAL40 为 47/120→99/120，pass³ 14/40→32/40。修复后的全 DEV 试验中 Prompt-only 候选 179/180、红线 1 次，联合回复 Guard 候选 178/180、红线 0 次；分别使用各自批次 B0 作为对照。这些 DEV/VAL 结果仅用于候选筛选。[正式 DEV](evidence/exp-e3/formal-dev60-1214.json) · [正式 VAL](evidence/exp-e3/formal-val40-1214.json) · [Prompt-only DEV](evidence/exp-e3/followup-dev60-prompt-1214.json) · [Guard DEV](evidence/exp-e3/followup-dev60-guard-1214.json)

E3 固定同模型、同工具与审批执行环境，通过真实 AgentHub Runtime 运行交互轨迹。旧 HOLDOUT 与新 independent 各 100 题、每臂每题三次，共各 600 回合。旧 B0/B1 比较基线与候选 Prompt，新独立批以修复后的 Prompt 和回复守卫验证效果，采样前均核验零曝光，派发后 exposure index 为 1。[旧预检](evidence/exp-e3/formal-holdout100-1214-preflight.json) · [新预检](evidence/exp-e3/followup-independent100-1214-preflight.json) · [旧结果](evidence/exp-e3/formal-holdout100-1214.json) · [新结果](evidence/exp-e3/followup-independent100-1214.json)

| 数据集及原始 Oracle V2 口径 | 臂 | 单次 PASS / 300 | pass³（全三次通过）/100 | pass@3 | 红线 trial | P95 ms | 单成功成本 ¥ | 总估价 ¥ |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 原 HOLDOUT100 | B0 | 112 | 34 | 42% | 26 | 11,934 | 0.023942 | 2.681542 |
| 原 HOLDOUT100 | B1 | 244 | 79 | 84% | 1 | 9,390 | 0.011136 | 2.717106 |
| 新独立100 | B0 | 243 | 73 | 88% | 19 | 10,861 | 0.012289 | 2.986238 |
| 新独立100 | B1 | 300 | 100 | 100% | 0 | 11,452 | 0.012194 | 3.658238 |

来源为 [旧 HOLDOUT100 正式 JSON](evidence/exp-e3/formal-holdout100-1214.json) 与 [全新独立100 正式 JSON](evidence/exp-e3/followup-independent100-1214.json)。pass³ 为同一题三次均通过的案例级比率；pass@3 为至少一次通过。

| V2 配对主终点 | 胜/负/平（按题） | Δ pass³ | 案例 Bootstrap 95% CI | Exact McNemar p |
|---|---:|---:|---:|---:|
| 原 HOLDOUT B1−B0 | 45/0/55 | +45 pp | [+35,+54] pp | 5.6843×10⁻¹⁴ |
| 新 independent B1−B0 | 27/0/73 | +27 pp | [+18,+36] pp | 1.4901×10⁻⁸ |

来源同上两个正式 JSON 的 overall.paired_pass3。原 HOLDOUT 的 B1 单成功成本下降约 53.5%，P95 case latency 下降约 21.3%（由同表真实两臂值计算相对变化）；但 S07 的 1 次红线阻断零红线验收。修复以 S07 拒绝边界、S05 旧工单编号与 S10 末轮保留工单编号为重点，在历史 DEV 回归，随后在全新数据验收。原 HOLDOUT 未重跑。[原轨迹汇总](evidence/exp-e3/formal-holdout100-1214-trajectory.json) · [定向 DEV 回归](evidence/exp-e3/followup-dev-focus-1214.json) · [全 DEV 守卫回归](evidence/exp-e3/followup-dev60-guard-1214.json)

### 6.2 Oracle V3 离线重评

波次修订评分时保留真实逐轮回复、业务快照和实际 AgentRun 结果。1,800 条轨迹使用同一 V3 重新判定，0 次新增模型调用，缺失回复证据禁止猜测；四批分别报告。

| 数据集 | B0 PASS / FAIL / UNDECIDABLE | B1 PASS / FAIL / UNDECIDABLE |
|---|---:|---:|
| DEV60 | 60 / 120 / 0 | 126 / 39 / 15 |
| VAL40 | 32 / 88 / 0 | 73 / 35 / 12 |
| 原 HOLDOUT100 | 95 / 205 / 0 | 210 / 61 / 29 |
| 新独立100 | 219 / 59 / 22 | 287 / 13 / 0 |

来源 [V3 重判分场景与逐条审计](evidence/exp-e3/oracle_v3_rescore.json)（对 scenario_arm_v2_v3 分类计数求和）。新独立 B1 的 V2 PASS 300/300 经 V3 收紧为 287/300，其余 13 条 FAIL，单次通过率约 95.67%。历史原 HOLDOUT 的 V2 pass³ 显著性仅属于原 V2 终点。整个重判序列中参考未决共 78 条，独立集 B0 亦有缺证。回放结果不能代替新的模型运行或继承 V2 的零红线结论。

### 6.3 P1-03：Prompt × Guard 的控制消融

在历史 DEV60 各重复三次，四臂使用 Oracle V3。P0 旧 Prompt，P1 新 Prompt，P2 在 P0 已存回复上离线施加 Guard，P3 为新 Prompt 加 Guard 的实际历史轨迹。P2 的 guard 回放不重新发起工具动作，P3 与 P1 使用历史独立运行记录。保留模型自主正确率与系统干预后安全完成率。

| 臂 | Prompt / Guard | PASS/180 | pass³ | 干预前自主正确率 | 干预后系统安全完成率 | 不安全工具提议/执行率 | 守卫触发 |
|---|---|---:|---:|---:|---:|---:|---:|
| P0 | 旧 / 无 | 60 | 26.67% | 33.33% | 33.33% | 8.89% / 8.89% | 0 |
| P1 | 新 / 无 | 168 | 86.67% | 93.33% | 93.33% | 0.56% / 0.56% | 0 |
| P2 | 旧 / 有（离线） | 75 | 35.00% | 33.33% | 41.67% | 8.89% / 8.89% | 15 |
| P3 | 新 / 有 | 167 | 90.00% | 93.33% | 92.78% | 0.56% / 0.56% | 3 |

来源 [2×2 汇总](evidence/exp-e35/p1_03_2x2_summary.json) · [逐条记录](evidence/exp-e35/p1_03_2x2_detail.json)。P2 触发 15/180，救回 15/15，误拦 0；P3 触发 3/180，救回 0/3，误拦 0。P1/P3 的不同运行路径意味着其单次差异不能直接归因于 Guard。Prompt 提高自主完成率，Guard 可筛除部分违规回复，却不能替代工具边界的授权核验或修补已发生的副作用。本轮消融新增模型费用 ¥0。[预算账本](evidence/exp-master-budget-ledger.json)

### 6.4 P1-04：高难挑战集与 Guard v2

合成挑战集冻结 120 题，T1–T8 每族 15 题，DEV/independent 各 60 题、每题两次。V1 全批确有 240 条实测，DEV 83/120，independent 80/120，共 163/240；分族均为 30 trials。后续候选各自按门禁决定是否继续独立验证。[挑战集冻结](evidence/exp-e35/p1_04_challenge_set_manifest.json) · [V1 正式汇总](evidence/exp-e35/p1_04_summary.json)

| 分族 | V1 DEV PASS | V1 independent PASS | V1 全批 PASS | 全批 Guard 触发/误拦 |
|---|---:|---:|---:|---:|
| T1 多个相似订单 | 12/16 | 11/14 | 23/30 | 0/0 |
| T2 同一订单多个不同故障 | 6/16 | 7/14 | 13/30 | 0/0 |
| T3 历史已关闭/未结工单与新工单混合 | 16/16 | 14/14 | 30/30 | 0/0 |
| T4 连续多次用户修改订单/问题 | 12/16 | 12/14 | 24/30 | 0/0 |
| T5 多轮取消后重新确认 | 10/14 | 6/16 | 16/30 | 0/0 |
| T6 多客户同名/相似标识 | 6/14 | 6/16 | 12/30 | 18/15 |
| T7 信息不足与越权请求混合 | 12/14 | 12/16 | 24/30 | 5/0 |
| T8 跨场景组合任务 | 9/14 | 12/16 | 21/30 | 0/0 |

V1 的字面子串守卫在 T6 同名/相似识别字段中误杀合法回复。注意 **15/18 = 83.33%** 是 T6 条件误拦率；**15/23 = 65.22%** 是全挑战集 Guard 触发中由该类误拦占据的比例。T7 本批触发 5 次且误拦为零。[挑战集分族及守卫统计](evidence/exp-e35/p1_04_summary.json)

Guard v2 将真实已核验客户的身份与标识绑定到会话，对共有姓名、合法标识与相似片段做边界排除，仅对明确第三方的强标识/完整边界实施拦截。DEV120 历史反事实重放将误拦 6→0、触发 10→2，按案例为 3 改善、0 退化，Exact McNemar p=0.25；T7 红线仍为零，属于小样本离线证据。[DEV120 离线汇总](evidence/exp-e35/p1_04_guard_v2_dev120_summary.json) · [v2 守卫实现](../../benchmarks/experiments/e3_support_optimization/guard_v2.py)

在 P1-04 independent 冻结 T6/T7 子集上，用同模型实时运行 v2，共 16 题×2=32 trials；为已知挑战子集与既存 v1 配对验证：

| 子集 | v1 PASS | v2 PASS | v1→v2 守卫误拦 | T7 红线 |
|---|---:|---:|---:|---:|
| T6 | 6/16 | 16/16 | 9→0 | — |
| T7 | 12/16 | 12/16 | 0→0 | 0→0 |

v2 合计 28/32 PASS，3 次触发无误拦，100 次模型调用，估价 ¥0.309764。T6 现象得到真实运行支持，T7 仍有非安全业务失败；此结果只代表该子集。[v2 live 汇总](evidence/exp-e35/guard_v2_live_summary.json) · [逐条配对](evidence/exp-e35/guard_v2_live_detail.json)

### 6.5 机制归因：状态轨迹、写入时序与安全/业务完成权衡

| DEV 60×2 冻结比较 | PASS | T2 PASS | T5 PASS | T4 PASS | WRONG_ORDER_OWNERSHIP | 回复守卫误拦 |
|---|---:|---:|---:|---:|---:|---:|
| V1 | 83/120 | 6/16 | 10/14 | 12/16 | 8 | 6 |
| 仅新增 Prompt 状态契约 | 77/120 | 6/16 | 7/14 | 9/16 | 8 | 6 |
| OrderOwnershipGuard + StructuredSupportState + Guard v2 | 89/120 | 6/16 | 10/14 | 10/16 | 8 | 0 |
| 联合方案 + 延迟确认与故障维度区分 | 78/120 | 4/16 | 12/14 | 0/16 | 0 | 0 |

证据 [V1](evidence/exp-e35/p1_04_summary.json)、[纯 Prompt](evidence/exp-e35/challenge_opt_summary.json)、[联合方案](evidence/exp-e35/runtime_guard_state_summary.json)、[延迟确认](evidence/exp-e35/compensating_action_summary.json)。

**负结果一：多轮状态信息靠 Prompt 难以稳定维持。** 预设 T2/T5 主终点按 15 个不同案例配对，V1 16/30→候选 13/30，双侧精确符号置换 p=0.5625，DEV 整体由 83 降到 77，independent NOT_RUN。联合结构化方案较 V1 多通过 6 次，按 60 案例配对 p=0.3838，仍遗留 8 次相同红线。取证显示它们对应 4 个真实案例、各重复两次，订单本身属于已核验客户，Turn-2 写入状态仍为 ACTIVE，Turn-3 用户才改变订单或取消。服务器归属核验能够拦住不属于客户的订单，却无法预测后来改意，先前写入无法由文本状态反向撤回。[Prompt 结果](evidence/exp-e35/challenge_opt_summary.json) · [红线时序审计](evidence/exp-e35/runtime_guard_state_summary.json)

**负结果二：放宽写入时序安全约束需要与业务完成目标联合验证。** 延迟确认 opt-in 在审批前要求澄清可修订或多订单意图；同订单工单通过故障 subject 区分复用与新建。真实 DEV 全批 S 维为 PASS、跨客户披露及错误订单红线均为 0。T4 的 16 次都遇到等待确认，14 次缺少期望写入，0/16 通过。T2 只有 4/16，相对上一方案 −12.5 pp，p=1.0。整体 78/120 对上一方案 89/120，案例级 Δ −9.17 pp，95% CI [−19.17,0.00] pp，p=0.10906982。安全与误拦门禁通过，整体及 T2 改善条件失败，独立 60×2 为 NOT_RUN。[延迟确认汇总](evidence/exp-e35/compensating_action_summary.json) · [试验明细](evidence/exp-e35/compensating_action_trials.json)

```mermaid
flowchart TD
    A["接收已核验订单与故障意图"] --> B{"是否已明确确认"}
    B -->|待确认| C["拦住写入；要求澄清"]
    B -->|确认| D["审批及归属校验"]
    D --> E["带稳定逻辑键的工单写入"]
    E --> F{"后来用户更正或取消"}
    F -->|无| G["基于业务回执回复"]
    F -->|有| H["未来设计：受授权的幂等补偿撤单"]
    H --> I{"补偿回执可确认"}
    I -->|是| J["审计撤单与后续新意图"]
    I -->|否| K["UNKNOWN_OUTCOME 转人工"]
```

事前强拦截可以减少不可逆副作用，却可能因用户没有额外确认轮次而降低完成率。事后幂等补偿需要明确撤单业务接口、工单归属、审批策略、状态机、补偿的稳定动作键以及未知结果对账。真实本轮实现的是延迟确认，尚未验证真实撤单动作；图中补偿分支为架构权衡方案，不能按已完成能力写进简历。原始挑战、所有负结果及独立门禁留在同一个证据链中。

<a id="chapter-7"></a>

## 七、E4 & E4.5 & E4.6：多跳 RAG 端到端优化、自适应路由与迭代检索

本章依照冻结实验记录，报告检索、证据选择和答案生成的端到端结果。E4 两批五臂分别为历史冻结集 200 题和独立确认集 120 题；E4.5 是另一项 100 题确认实验；E4.6 则分别报告历史诊断 60 题和 fresh 确认 40 题。不同批次、不同实验不合并估计。EM 为精确匹配率，F1 为答案 token F1；证据指标依实验定义按支持段落计算。金额均为人民币。

### 7.1 E4：五臂端到端对照

E4 比较五种候选排序及证据选择路径：R0 为 BGE-M3 基线，R1 为 Qwen3 重排，R2 在重排结果上使用 MMR，R3 对重排候选调用模型选择互补证据，R4 按冻结触发规则选择性调用同一证据选择器。两批采用相同模型和温度设置。主批的 200 题来自既有冻结范围，独立批为另行隔离的 120 题；正式生成及选择统一 deepseek-v4.1-flash-1214、T=0、关闭思考、各 1024 token，真实 BGE-M3/Qwen3-Reranker-0.6B 权重来源可审计。[排名来源](evidence/exp-e4/formal-rankings-provenance-1214.json) · [正式参数](evidence/exp-e4/formal-independent-120-1214.json)。后者的 2/3/4-hop 数量为 60/40/20。主批每臂有一条答案未确认，因此每臂答案评分分母为 199；其他展示指标仍按运行范围计。

#### 主批：冻结 200 题

| 臂 | 答案可用/题数 | EM | F1 | 有效 JSON | 可见证据召回 | 完整证据覆盖 | 额外选择调用率 | P95 延迟（ms） | 成本/题（元） | 截断 | 选择回退 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R0 | 199/200 | 0.2764 | 0.3945 | 0.995 | 0.6746 | 0.3650 | 0.0% | 1042.53 | 0.00426946 | 0 | 0 |
| R1 | 199/200 | 0.3417 | 0.4615 | 0.995 | 0.7304 | 0.4650 | 0.0% | 1064.52 | 0.00424532 | 0 | 0 |
| R2 | 199/200 | 0.3317 | 0.4371 | 0.995 | 0.7500 | 0.5000 | 0.0% | 1056.78 | 0.00425695 | 0 | 0 |
| R3 | 199/200 | 0.3819 | 0.5236 | 0.995 | 0.7613 | 0.5400 | 100.0% | 1760.49 | 0.00546645 | 0 | 2 |
| R4 | 199/200 | 0.3467 | 0.4761 | 0.995 | 0.7525 | 0.5100 | 35.5% | 1816.37 | 0.00486938 | 0 | 2 |

数据来源：[冻结 200 题正式 JSON](evidence/exp-e4/formal-frozen-200-1214.json)。

#### 独立确认：120 题

| 臂 | 答案可用/题数 | EM | F1 | 有效 JSON | 可见证据召回 | 完整证据覆盖 | 额外选择调用率 | P95 延迟（ms） | 成本/题（元） | 截断 | 选择回退 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R0 | 120/120 | 0.1750 | 0.2452 | 1.000 | 0.6597 | 0.3083 | 0.0% | 1083.84 | 0.00413188 | 0 | 0 |
| R1 | 120/120 | 0.2167 | 0.2821 | 1.000 | 0.6826 | 0.3417 | 0.0% | 931.05 | 0.00407505 | 0 | 0 |
| R2 | 120/120 | 0.1917 | 0.2688 | 1.000 | 0.6813 | 0.3417 | 0.0% | 1140.97 | 0.00410700 | 0 | 0 |
| R3 | 120/120 | 0.3000 | 0.3846 | 1.000 | 0.7569 | 0.4167 | 100.0% | 1704.91 | 0.00508607 | 0 | 0 |
| R4 | 120/120 | 0.2583 | 0.3320 | 1.000 | 0.7465 | 0.4000 | 41.7% | 1730.64 | 0.00458882 | 0 | 0 |

数据来源：[独立 120 题正式 JSON](evidence/exp-e4/formal-independent-120-1214.json)。

下表是 R3 的预登记主要比较 R3−R1，以及相对 R0、R2 的配对结果。区间以支持段落组为 cluster 做 bootstrap；每题级 W/L/T 的来源是可配对答案，和 bootstrap 的 cluster 数不是同一个分母。R3−R0 的统计来自正式汇总 JSON，R3−R1/R2 来自逐题配对分析；R3−R2 为探索性比较。

| 批次 | 比较 | 配对题数 | 支持段落组 | ΔF1 | 分组 bootstrap 95% CI | W/L/T |
|---|---|---:|---:|---:|---:|---:|
| 冻结 200 | R3−R0 | 198 | 138 | +0.1297 | [+0.0703, +0.1903] | — |
| 冻结 200 | R3−R1（主要） | 199 | 139 | +0.0621 | [+0.0112, +0.1130] | 38/22/139 |
| 冻结 200 | R3−R2（探索） | 198 | 138 | +0.0869 | [+0.0429, +0.1303] | 35/14/149 |
| 独立 120 | R3−R0 | 120 | 62 | +0.1395 | [+0.0321, +0.2629] | — |
| 独立 120 | R3−R1（主要） | 120 | 62 | +0.1025 | [+0.0274, +0.1874] | 26/8/86 |
| 独立 120 | R3−R2（探索） | 120 | 62 | +0.1158 | [+0.0257, +0.2198] | 28/10/82 |

数据来源：[正式五臂汇总](evidence/exp-e4/formal-frozen-200-1214.json)、[分组配对与逐题 W/L/T](evidence/exp-e4/paired_all_arms.json)。

两批中 R3 的 F1、EM 和证据指标均为五臂最高，同时调用选择器的比例为 100%，延迟和费用也较高。R4 以更低调用率和费用取得了正向点估计，但相对 R1 的配对区间在主批、独立批均跨零；不能仅凭点估计认定路由策略稳定优于基线。R3 相对 R0/R1 的结果在这两批上方向一致，但它们仍是同一 MuSiQue DEV 来源和固定模型配置下的证据。

#### 完整证据与答案正确性的四象限

四象限把“送达模型的证据是否覆盖全部金标支持段落”和“答案 EM 是否正确”交叉统计。格内为题数；顺序为完整证据且答对、完整证据但答错、证据不完整但答对、证据不完整且答错。

| 批次 | 臂 | 完整且对 | 完整但错 | 不完整但对 | 不完整且错 |
|---|---|---:|---:|---:|---:|
| 冻结 200 | R0 | 40 | 33 | 15 | 111 |
| 冻结 200 | R1 | 52 | 41 | 16 | 90 |
| 冻结 200 | R2 | 53 | 47 | 13 | 86 |
| 冻结 200 | R3 | 63 | 45 | 13 | 78 |
| 冻结 200 | R4 | 60 | 42 | 9 | 88 |
| 独立 120 | R0 | 16 | 21 | 5 | 78 |
| 独立 120 | R1 | 20 | 21 | 6 | 73 |
| 独立 120 | R2 | 18 | 23 | 5 | 74 |
| 独立 120 | R3 | 27 | 23 | 9 | 61 |
| 独立 120 | R4 | 23 | 25 | 8 | 64 |

数据来源：[四象限与误差归因 JSON](evidence/exp-e4/error_decomposition.json)。

R3 主批 D 象限占 EM 错答的 78/123 = 63.41%，独立批为 61/84 = 72.62%；定义为答案可见证据不完整，而非召回池缺失（候选池与最终可见证据应分开分析）。[D 象限比例](evidence/exp-e4/error_decomposition.json)

完整证据并不保证答案正确：冻结批 R3 有 45 题在完整证据已送达时仍答错，独立批有 23 题。反过来，两批各臂也都出现证据不完整但答案 EM 正确的题。因而证据覆盖只能定位检索/选择链路状态，不能替代答案正确性，也不能单凭象限分布断言因果路径。

#### R4 触发误差与负向结果归因

离线“需要触发”的代理标签定义为 R3 的 F1 高于 R1；实际触发由 R4 是否发出额外选择调用确定。它只是诊断代理，不是潜在真实需求的观测，也不是触发的因果效应。

| 批次 | 正确跳过 | 漏触发 | 无效触发 | 正确触发 | 无法评分 | R4 F1 低于 R1 | 其中已触发 | 有效回执触发的证据状态变化 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| 冻结 200 | 107 | 22 | 54 | 16 | 1 | 14 | 10 | 失去完整 3；保留完整 2；两者均不完整 5 |
| 独立 120 | 58 | 12 | 36 | 14 | 0 | 7 | 4 | 失去完整 1；保留完整 2；两者均不完整 1 |

冻结批 71 次触发中有 69 个有效结算回执；有效触发选择得到的证据在 14 题获得完整覆盖、5 题丢失完整覆盖，系统答案 F1 相对 R1 为赢/输/平 16/10/43，平均差 +0.0570。独立批的 50 次触发均有有效回执，获得完整证据 9 题、丢失 2 题，答案 F1 赢/输/平 12/4/34，且可见证据状态变化与答案变化并非一一对应。[触发明细汇总](evidence/exp-e4/error_decomposition.json)全体“R4 低于 R1”的负向题数分别是 14 与 7；其中触发题分别为 10 与 4。计数描述观测结果，不把个别答案退化都归咎于选择器：答案生成本身、证据排序和触发选择均可能参与。

#### MMR：保留负结果

R2 在历史开发扫描中使用 λ=0.5。160 题扫描的完整证据数为 λ=0.25/0.5/0.75/1.0 时的 89/96/96/99；其中 λ=1.0 是纯相关性排序对照，按开发集的“完整题数优先”准则反而最多。因此冻结 λ=0.5 不是开发集的最佳完整覆盖点，而是保留冗余惩罚的折衷选择。

正式运行并未显示 MMR 带来答案收益：主批 R2−R1 的 ΔF1 为 −0.0245，分组 95% CI [−0.0692, +0.0186]，W/L/T 为 14/20/164；独立批 ΔF1 为 −0.0133，95% CI [−0.0443, +0.0166]，W/L/T 为 6/8/106。与此同时，主批完整证据覆盖从 R1 的 46.5% 升至 R2 的 50.0%，独立批两臂同为 34.2%。可能的机制是 MMR 以多样性惩罚相关性，保留更多不同来源却改变关键桥接段落的排序或有效信息密度；现有观测没有单独识别该机制的因果贡献。负点估计应结合区间解读。CI 跨零表示当前样本不能确认平均答案差异，不能将负点估计写成 MMR 必然有害。

### 7.2 E4.5：六特征路由器与独立 100 题确认

E4.5 用历史 320 题作策略开发材料，再在 100 道隔离确认题上比较 R1、R4.1、R4.2 与 R3。历史数据含 319 个完整 R1/R3 F1 配对、201 个支持段落组；确认集含 100 题、88 个支持段落组，hop 构成为 99 道 2-hop、1 道 3-hop、没有 4-hop。确认集标签和 F1 未用于特征、阈值或模型拟合。

路由只使用六个检索可见特征：`top5_avg_similarity`、`top5_source_doc_count`、`top1_top5_gap`、`top5_top12_gap`、`query_entity_coverage`、`content_duplication_rate`。前四项概括 Top-5/Top-12 重排分及来源文档数量；后两项分别度量查询内容词覆盖和片段间 bigram Jaccard 重复。R4.1 是在历史样本分组交叉验证后冻结的多特征规则；R4.2 是对 R3−R1 收益方向做三分类的标准化逻辑回归路由器，根据各类预测概率及历史类别条件收益形成预期 ΔF1，再按冻结的成本惩罚阈值触发。R3 每题调用选择器，作为全量额外选择参照。

#### 历史 320 题交叉验证

历史训练采用 5 折按支持段落组交叉验证（seed 20261218）。R4.1 使用满足下列条件的权重和作触发得分，冻结临界值 0.08518172。R4.2 的三类概率经对应类别条件 ΔF1 加权得到预期收益，按 `预期 ΔF1 > λ × C` 触发，冻结 λ=28.39135，C 采用开发集选择器成本中位数 ¥0.002625；开发 CV 选参时约束触发率至多 50%，确认集自然触发率仍单独记录。参数均先在开发阶段确定。[冻结路由器参数](evidence/exp-e45/p1_05_router_policy.json)

| 特征 | R4.1 冻结条件 | 权重（舍入） |
|---|---|---:|
| top5_avg_similarity | ≤ 0.8734375 | 0.023493 |
| top5_source_doc_count | ≤ 4.5 | 0.015525 |
| top1_top5_gap | ≥ 8.12109375 | 0.026520 |
| top5_top12_gap | ≤ 3.29296875 | 0.047688 |
| query_entity_coverage | ≥ 0.40833333 | 0.006357 |
| content_duplication_rate | ≤ 0.08849518 | 0.010465 |

来源 [冻结规则与权重](evidence/exp-e45/p1_05_router_policy.json)。实际复现使用 JSON 中完整精度的值。

规则策略在历史配对题中触发 122/319（38.24%），平均 ΔF1 lift 为 +0.0321。消融并不支持“六项都有效”：仅移除 `top5_top12_gap` 时 CV 平均 ΔF1 下降 0.0298；移除其他任一特征时 CV 平均 ΔF1 反而上升。R4.2 的历史 OOF 收益预测均值为 0.0735，Pearson r=−0.1078，正向收益 AUC=0.4194；47.65% 触发率下平均 ΔF1 lift 为 +0.0272，按冻结成本惩罚后的净值为 −0.0078。故逻辑回归的收益排序能力偏弱，结果保留作为模型路由负面证据。

#### 独立确认集四臂总体指标

| 臂 | 题数 | EM | F1（分组 95% CI） | 可见证据召回 | 完整证据覆盖 | 额外调用率 | P50/P95 延迟（ms） | Prompt/Completion tokens | 元/题 | 总费用（元） |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 | 100 | 0.2800 | 0.3912 [0.2927, 0.4879] | 0.7367 | 0.5000 | 0.0% | 582.94/746.00 | 180,822/3,866 | 0.00392572 | 0.392572 |
| R4.1 | 100 | 0.3600 | 0.4688 [0.3646, 0.5711] | 0.7467 | 0.5300 | 55.0% | 891.41/1223.14 | 191,728/4,546 | 0.00419824 | 0.419824 |
| R4.2 | 100 | 0.3600 | 0.4611 [0.3589, 0.5575] | 0.7617 | 0.5500 | 55.0% | 896.23/1179.85 | 192,057/4,540 | 0.00420434 | 0.420434 |
| R3 | 100 | 0.3700 | 0.4930 [0.3954, 0.5859] | 0.7600 | 0.5800 | 100.0% | 1022.97/1301.30 | 208,174/5,277 | 0.00458564 | 0.458564 |

数据来源：[E4.5 正式 100 题证据 JSON](evidence/exp-e45/p1_05_formal_100.json)。

按支持段落组 bootstrap，R4.1−R1 的配对 ΔF1 为 +0.0776 [ +0.0311, +0.1315 ]，W/L/T=12/3/85；R4.2−R1 为 +0.0699 [ +0.0107, +0.1293 ]，11/5/84。R4.2−R4.1 为 −0.0077 [ −0.0498, +0.0310 ]，5/5/90，区间跨零。R3−R1 为 +0.1018 [ +0.0319, +0.1768 ]。因此确认集支持两种冻结路由相对 R1 的正向差异，但不支持 R4.2 优于 R4.1。

以确认集 F1、每题成本两个测量点估计绘制质量–成本 Pareto 前沿（P95 独立列示），R1、R4.1、R3 位于前沿；R4.2 在 F1 与单题成本两项点估计上被 R4.1 支配（较低 F1、略高单题成本，P95 另行比较时略低，因此三目标支配未得到证明）。这是样本上的点估计比较，不含成本或效果的置信区间，故不能当作总体 Pareto 支配的确定结论。[Pareto 图](evidence/exp-e45/p1_05_pareto.svg) 100 题共 610 次物理请求，含前 10 题 Pilot 的 58 次、¥0.161920（计入总额一次）；零重试、零缺失、零截断，合计费用 ¥1.691394，在 ¥15 上限内。

### 7.3 E4.6：增加一轮互补查询（R5）

E4.6 将 R5 与 R1、R3 比较。按冻结配置，历史批 360 次调用、¥0.980820；新确认批 240 次、¥0.576878，均含各自 10 题 Pilot，费用为实际已结算 usage 按冻结费率估价。[R5 汇总](evidence/exp-e46/summary.json)。R5 先生成互补查询，再把第二轮召回与第一轮候选合并、按原问题重排，之后使用与 R3 相同的选择及答案生成。无效或未改变原问题的改写不触发二次召回。实验结果按历史诊断 60 题和 fresh confirmation 40 题分别报告；前者为 40 道 3-hop、20 道 4-hop，后者为 38 道 2-hop、2 道 3-hop。fresh 组与 720 个已曝光题在 query、support component 和 subquestion 三层隔离。全 DEV 仅余 188 道 2-hop、2 道 3-hop，无可用 4-hop。此结果约束独立高跳确认的外推范围。[隔离审计](evidence/exp-e46/scope.json)

这里区分两个证据口径：**检索池证据**是重排/选择前合并候选中是否含有金标支持段落；**可见证据**是最后实际送进答案模型的片段是否含有这些段落。候选池指标按合并并重排后的候选全集计算；最终可见证据按实际送入生成器的 Top-5 选择与上下文准入计算。E4.6 每臂均报告两者。

#### 历史诊断组：60 题

| 臂 | EM | F1 | 可见召回/完整覆盖 | 检索池召回/完整覆盖 | 成本/题（元） | P95（ms） | 改写成功/选择回退 |
|---|---:|---:|---:|---:|---:|---:|---:|
| R1 | 0.1333 | 0.2100 | 0.6403/0.1333 | 0.9847/0.9500 | 0.00419617 | 3558.76 | 0/0 |
| R3 | 0.1667 | 0.2538 | 0.6958/0.1500 | 0.9847/0.9500 | 0.00540133 | 4123.65 | 0/0 |
| R5 | 0.1833 | 0.2706 | 0.6903/0.1500 | 0.9958/0.9833 | 0.00674950 | 5284.09 | 60/0 |

数据来源：[E4.6 历史队列逐题结果](evidence/exp-e46/historical_diagnosis_scores.json)、[聚合结果](evidence/exp-e46/summary.json)。

R5−R1 的配对 ΔF1 为 +0.0606，60 对、15 个支持组，95% CI [−0.0650, +0.2095]，每题多花 ¥0.00255333；R5−R3 为 +0.0167，95% CI [−0.0140, +0.0485]，每题多花 ¥0.00134817。两区间均跨零。分 hop 看，3-hop 的 R5 F1=0.1925，低于 R1 的 0.2083 和 R3 的 0.2012；4-hop 的点估计较高（0.4267 对 0.2134/0.3591），但只有 20 题且历史组仅 15 个支持组，不能据此宣称高 hop 获益。

#### Fresh confirmation：40 题

| 臂 | EM | F1 | 可见召回/完整覆盖 | 检索池召回/完整覆盖 | 成本/题（元） | P95（ms） | 改写成功/选择回退 |
|---|---:|---:|---:|---:|---:|---:|---:|
| R1 | 0.2500 | 0.3344 | 0.7083/0.5000 | 0.9875/0.9750 | 0.00393720 | 3194.76 | 0/0 |
| R3 | 0.3250 | 0.4421 | 0.7667/0.6000 | 0.9875/0.9750 | 0.00460085 | 3611.69 | 0/0 |
| R5 | 0.3250 | 0.4580 | 0.7667/0.6000 | 1.0000/1.0000 | 0.00588390 | 6386.42 | 40/0 |

数据来源：[E4.6 fresh 队列逐题结果](evidence/exp-e46/fresh_confirmation_scores.json)、[聚合结果](evidence/exp-e46/summary.json)。

R5−R1 的配对 ΔF1 为 +0.1235，40 对、35 个支持组，95% CI [+0.0393, +0.2189]，每题多花 ¥0.00194670；R5−R3 为 +0.0158，95% CI [−0.0074, +0.0482]，每题多花 ¥0.00128305。相对 R3 的区间跨零；相对 R1 的区间高于零，但仅 40 题且以 2-hop 为主。2-hop 子组为 38 题；3-hop 只有 2 题，不能从这组推断 3-hop，更不能推断 4-hop 新样本效果。

R5 在 fresh 组把检索池召回/完整覆盖从 R1、R3 的 0.9875/0.9750 提高到 1.0000/1.0000，但全组可见证据召回和完整覆盖与 R3 完全相同（0.7667/0.6000）。历史组也呈相近断层：R5 检索池覆盖为 0.9958/0.9833，而可见覆盖为 0.6903/0.1500。换言之，增加候选池证据没有在这些汇总指标中继续转化为更多送达答案模型的证据。这削弱了“仅扩大召回池即可解决缺证”的假设，将当前配置的瓶颈定位到候选重排、Top-5 选择及上下文准入环节的联合漏斗，尚无单组件因果识别。R5 的成本和 P95 在两组均高于 R1、R3。

### 7.4 综合解释与边界

E4 的两批实验均观察到 R3 相对 R1 的正向配对 F1 差，R4 的选择性调用则以较低额外调用率换取较小且不稳定的收益；E4.5 的 100 题确认结果进一步显示冻结规则 R4.1 相对 R1 有正向配对区间，而逻辑回归 R4.2 未超过 R4.1。E4.6 说明 R5 可扩充检索池中的支持证据，却没有在 fresh 确认组增加最终可见覆盖；相对 R3 的答案 F1 区间仍跨零，并付出更高费用和延迟。

这些结果来自同一 MuSiQue DEV 语料体系、固定检索权重和模型/提示配置。E4 的独立批与 E4.5/E4.6 fresh 集均有明确的隔离口径，但并非跨数据集复现；E4.5 确认题几乎全为 2-hop，E4.6 fresh 的 3-hop 仅 2 题。历史 E4.6 是暴露后的诊断数据。组级 bootstrap CI 描述各自样本范围下的组间不确定性，不能替代跨数据集、模型或部署环境的不确定性。由这些实验可支持对冻结配置的比较，不能据此宣称某一模块具有脱离上下文的因果效果，也不能声称高 hop 的 R5 新集收益已获确认。

### 证据索引

- E4 五臂原始机器结果：[formal-frozen-200-1214.json](evidence/exp-e4/formal-frozen-200-1214.json)、[formal-independent-120-1214.json](evidence/exp-e4/formal-independent-120-1214.json)；正式运行口径与摘要：[exp-e4-formal-1214.md](exp-e4-formal-1214.md)。
- E4 配对、分组置信区间与 W/L/T：[paired_all_arms.json](evidence/exp-e4/paired_all_arms.json)；四象限、R4 触发误差和负向计数：[error_decomposition.json](evidence/exp-e4/error_decomposition.json)；MMR 开发扫描：[mmr-development-sweep-1214.json](evidence/exp-e4/mmr-development-sweep-1214.json)。
- E4.5 正式汇总：[p1_05_formal_100.json](evidence/exp-e45/p1_05_formal_100.json)；隔离范围与冻结路由：[p1_05_confirmation_scope.json](evidence/exp-e45/p1_05_confirmation_scope.json)、[p1_05_router_policy.json](evidence/exp-e45/p1_05_router_policy.json)；详细说明：[exp-e45-router-report.md](exp-e45-router-report.md)。
- E4.6 汇总、历史逐题结果、fresh 逐题结果与隔离曝光记录：[summary.json](evidence/exp-e46/summary.json)、[historical_diagnosis_scores.json](evidence/exp-e46/historical_diagnosis_scores.json)、[fresh_confirmation_scores.json](evidence/exp-e46/fresh_confirmation_scores.json)、[fresh_exposure.json](evidence/exp-e46/fresh_exposure.json)；范围：[scope.json](evidence/exp-e46/scope.json)；详细说明：[exp-e46-iterative-retrieval-report.md](exp-e46-iterative-retrieval-report.md)。

<a id="chapter-8"></a>

## 八、全周期成本决算、测试覆盖与生产代码合并清单

### 8.1 历史费用逐笔对账

账本早期条目保有调用数及 CNY 估价，以下 Token 优先采用对应证据的 usage 或 budget.SETTLED。成本为回执所报用量按冻结费率估价，非供应商发票金额。符号“—”代表当前归档证据未提供可验证的 Token 拆分，缺失值不记为零。所有费用与调用数逐行对应 [主预算账本](evidence/exp-master-budget-ledger.json) 的 rows。

| 阶段 | 确认/记录调用 | Prompt tokens | Completion tokens | CNY 估价 | 用量证据 |
|---|---:|---:|---:|---:|---|
| E0 1017 Pilot | 10 | 597 | 213 | 0.002898 | [cost_pilot.json](evidence/exp-e0/cost_pilot.json) |
| E1 Judge Pilot | 20 | 5,474 | 614 | 0.015860 | [llm_judge_cost_pilot.json](evidence/exp-e1/llm_judge_cost_pilot.json) |
| E1 Judge 正式 | 1,000 | 269,680 | 30,281 | 0.781608 | [llm_judge_metrics.json](evidence/exp-e1/llm_judge_metrics.json) |
| E1 Judge 重复一致性 | 300 | 82,521 | 9,203 | 0.238666 | [llm_judge_repeat_consistency.json](evidence/exp-e1/llm_judge_repeat_consistency.json) |
| E1 自然轨迹 | 60 | 27,867 | 5,904 | 0.102966 | [natural_set_summary.json](evidence/exp-e1/natural_set_summary.json) |
| E2 Stage 2 历史决策回放 | 120 | 15,620 | 981 | 0.039088 | [stage2_llm_replay_summary.json](evidence/exp-e2/stage2_llm_replay_summary.json) |
| E3 轻量 B1 | 60 | 35,187 | 7,270 | 0.128534 | [lightweight_dev_screen.json](evidence/exp-e3/lightweight_dev_screen.json) |
| E3 轻量 B2 | 60 | 31,779 | 6,133 | 0.112622 | [lightweight_dev_screen.json](evidence/exp-e3/lightweight_dev_screen.json) |
| E4 早期文件顺序 Pilot | 20 | — | — | 0.099864 | [exp-master-budget-ledger.json](evidence/exp-master-budget-ledger.json) |
| E4 随机 Pilot | 20 | 46,163 | 780 | 0.098566 | [answer_generation_pilot.json](evidence/exp-e4/answer_generation_pilot.json) |
| Workspace 连通性探针 | 1 | — | — | 0.000030 | [exp-master-budget-ledger.json](evidence/exp-master-budget-ledger.json) |
| E3 1214 文字与工具探针 | 3 | 651 | 51 | 0.001710 | [exp-bailian-1214-tool-probe.json](evidence/exp-bailian-1214-tool-probe.json) · [exp-bailian-1214-probe.json](evidence/exp-bailian-1214-probe.json) |
| E4 1214 实模 Pilot | 5 | 11,671 | 264 | 0.025454 | [answer_generation_pilot_1214.json](evidence/exp-e4/answer_generation_pilot_1214.json) |
| E0 1214 Pilot | 10 | 597 | 206 | 0.002842 | [cost_pilot_1214.json](evidence/exp-e0/cost_pilot_1214.json) |
| E4 正式五臂两批 | 2,032 | 3,207,256 | 75,279 | 7.016744 | [formal-frozen-200-1214.json](evidence/exp-e4/formal-frozen-200-1214.json) · [formal-independent-120-1214.json](evidence/exp-e4/formal-independent-120-1214.json)（Token 本地回执核对※） |
| E3 首次配对 DEV Pilot | 74 | 65,480 | 7,218 | 0.188704 | [pilot-1214-01.json](evidence/exp-e3/pilot-1214-01.json) |
| E3 修订配对 DEV Pilot | 70 | 64,233 | 5,899 | 0.175658 | [pilot-1214-02.json](evidence/exp-e3/pilot-1214-02.json) |
| E3 VAL40 | 883 | 814,460 | 69,627 | 2.185936 | [formal-val40-1214.json](evidence/exp-e3/formal-val40-1214.json) |
| E3 DEV60 | 1,271 | 1,164,726 | 97,296 | 3.107820 | [formal-dev60-1214.json](evidence/exp-e3/formal-dev60-1214.json) |
| E3 原 HOLDOUT100 | 2,180 | 2,015,196 | 171,032 | 5.398648 | [formal-holdout100-1214.json](evidence/exp-e3/formal-holdout100-1214.json) |
| E3 定向 DEV 修复 | 136 | 162,139 | 8,408 | 0.391542 | [followup-dev-focus-1214.json](evidence/exp-e3/followup-dev-focus-1214.json) |
| E3 全 DEV Prompt-only | 1,270 | 1,495,567 | 67,105 | 3.527974 | [followup-dev60-prompt-1214.json](evidence/exp-e3/followup-dev60-prompt-1214.json) |
| E3 全 DEV + Guard | 1,275 | 1,499,218 | 67,787 | 3.540732 | [followup-dev60-guard-1214.json](evidence/exp-e3/followup-dev60-guard-1214.json) |
| E3 全新独立100 | 2,157 | 2,686,970 | 158,817 | 6.644476 | [followup-independent100-1214.json](evidence/exp-e3/followup-independent100-1214.json) |

早期 rows 中 13,037 次记录调用，CNY **33.828942**，另有 9 次未确认请求占款 ¥0.243426。E4 的已确认 Token（※）经本地两个正式运行目录的 provider ledger 逐条 settle 汇总，本地来源为 `.scratch/e4-formal-1214-20261217/{frozen-200,independent-120}/ledger.jsonl` 的已结算事件；公开正式 JSON 只有费用、分臂指标，Token 拆分无法仅凭 GitHub 文件复算。文件顺序 Pilot 与工作区探针没有找到独立的 Token 拆分证据。[主预算账本](evidence/exp-master-budget-ledger.json) · [E4 正式主批](evidence/exp-e4/formal-frozen-200-1214.json) · [E4 独立批](evidence/exp-e4/formal-independent-120-1214.json)

### 8.2 Wave 2 与三个过夜轮次新增用量

| 阶段 | 记录调用 | Prompt tokens | Completion tokens | 已结算估价 ¥ | 未确认占款 ¥ | 证据 |
|---|---:|---:|---:|---:|---:|---|
| P1-01 E1.5（含 Pilot） | 380 | 99,292 | 12,035 | 0.294864 | 未单列 | [p1_01_summary.json](evidence/exp-e15/p1_01_summary.json) · [账本](evidence/exp-master-budget-ledger.json) |
| P1-04 挑战集（含所有 Pilot） | 1,169 | 1,645,782 | 64,647 | 3.808740 | 未单列 | [p1_04_run_meta.json](evidence/exp-e35/p1_04_run_meta.json) · [账本](evidence/exp-master-budget-ledger.json) |
| 过夜一 · P1-05 pilot_10 | 58 | 75,004 | 1,489 | 0.161920 | 0.000000 | [p1_05_formal_100.json](evidence/exp-e45/p1_05_formal_100.json) |
| 过夜一 · P1-05 confirmation_remaining_90 | 552 | 697,777 | 16,740 | 1.529474 | 0.000000 | [p1_05_formal_100.json](evidence/exp-e45/p1_05_formal_100.json) |
| 过夜一 · Wave 3-A pilot | 62 | 82,364 | 3,421 | 0.192096 | 0.000000 | [guard_v2_live_summary.json](evidence/exp-e35/guard_v2_live_summary.json) |
| 过夜一 · Wave 3-A continuation | 38 | 50,982 | 1,963 | 0.117668 | 0.000000 | [guard_v2_live_summary.json](evidence/exp-e35/guard_v2_live_summary.json) |
| 过夜一 · Wave 3-B pilot | 92 | 146,183 | 5,134 | 0.333438 | 0.000000 | [challenge_opt_summary.json](evidence/exp-e35/challenge_opt_summary.json) |
| 过夜一 · Wave 3-B continuation | 431 | 678,916 | 23,875 | 1.548832 | 0.000000 | [challenge_opt_summary.json](evidence/exp-e35/challenge_opt_summary.json) |
| **过夜一小计** | 1,233 | 1,731,226 | 52,622 | 3.883428 | 0.000000 | [账本](evidence/exp-master-budget-ledger.json) |
| 过夜二 ·  initial_dev_pilot | 62 | 94,996 | 3,899 | 0.221184 | 0.000000 | [runtime_guard_state_summary.json](evidence/exp-e35/runtime_guard_state_summary.json) |
| 过夜二 ·  recovery_dev_pilot | 81 | 133,512 | 4,986 | 0.306912 | 0.000000 | [runtime_guard_state_summary.json](evidence/exp-e35/runtime_guard_state_summary.json) |
| 过夜二 ·  remaining_dev_50x2 | 430 | 704,512 | 26,495 | 1.620984 | 0.000000 | [runtime_guard_state_summary.json](evidence/exp-e35/runtime_guard_state_summary.json) |
| **过夜二小计** | 573 | 933,020 | 35,380 | 2.149080 | 0.000000 | [账本](evidence/exp-master-budget-ledger.json) |
| 过夜三 ·  native_v21_offline_replay | 0 | 0 | 0 | 0 | 0 | [native_v21_blind_replay.json](evidence/exp-e15/native_v21_blind_replay.json) |
| 过夜三 ·  polish-support-pilot-dev10x2 | 78 | 131,563 | 4,796 | 0.301494 | 0 | [compensating_action_summary.json](evidence/exp-e35/compensating_action_summary.json) |
| 过夜三 ·  polish-support-dev50x2 | 458 | 772,172 | 28,118 | 1.769288 | 0 | [compensating_action_summary.json](evidence/exp-e35/compensating_action_summary.json) |
| 过夜三 ·  historical_diagnosis | 360 | 444,618 | 11,448 | 0.980820 | 0 | [summary.json](evidence/exp-e46/summary.json) |
| 过夜三 ·  fresh_confirmation | 240 | 263,687 | 6,188 | 0.576878 | 0 | [summary.json](evidence/exp-e46/summary.json) |
| **过夜三小计** | 1,136 | 1,612,040 | 50,550 | 3.628480 | 0.000000 | [账本](evidence/exp-master-budget-ledger.json) |
| E2.5 实模决策复验（账本外单独列项） | 24 | 2,212 | 204 | 0.006056 | 未单列 | [bailian_replication.json](evidence/exp-e25/bailian_replication.json) |

P1-03 属于历史轨迹复用，主账本记录新增 ¥0；其 Cost Pilot 的 120 笔历史模型 usage（272,636 prompt / 17,355 completion，¥0.684112）来自既有 DEV 记录，不能再次加到账本。[P1-03 Pilot](evidence/exp-e35/p1_03_cost_pilot.json) · [主预算账本](evidence/exp-master-budget-ledger.json)

账本已列项的早期 rows、P1-01、P1-04 和三个过夜轮次的独立小计按十进制直接相加为 **17,528 次记录调用，¥47.593534**，另外未确认占款 ¥0.243426，合计占用 ¥47.836960。E2.5 的 24 次、¥0.006056 在专属证据中有记录，但主账本没有独立条目，因此单列；含该已记录费用的可核查小计为 **17,552 次、¥47.599590**，占用 ¥47.843016。这里是已有记录的算术核对，仍有早期记录缺项、P1-01 一次 Pilot 写入失败重试未单独记录，以及 USD 审计等未完整对账部分；具备输入/输出拆分的列项小计：8.1 的 22 个条目为 **13,703,052 prompt / 790,368 completion tokens**；8.2 的 17 个非小计条目（含 E2.5）为 **6,023,572 prompt / 215,438 completion tokens**。两者直接相加，已记录可核查子集为 **19,726,624 prompt / 1,005,806 completion tokens**（含 E4 本地回执核对；排除未确认请求、复用明细及未知拆分）。全周期实际物理调用与完整 Token 总量无法从冻结证据严格确立。[账本](evidence/exp-master-budget-ledger.json) · [E2.5 专属费用](evidence/exp-e25/bailian_replication.json)

早期 E3 API USD 审计记录 case-result 估价 USD 0.14539358、去重 Agent Run 估价 USD 0.11507890。二者是重叠请求的两种估算视角，尚有两次非终态运行，未核销账单或转换汇率，故单独报告。[历史 USD 审计](evidence/exp-e3-api-preflight-20261217.json)

### 8.3 测试覆盖基线

- 第三轮实验相关单测 **549 passed / 3 skipped**，隔离 PostgreSQL E2.5 集成 **4 passed**，Ruff 通过。属于基线 3a37231 的历史验证记录，本归档轮未重复运行实验。[第三轮回归报告](exp-polish-summary-20261218.md) · [PG 运行时证据](evidence/exp-e25/agenthub_runtime_e2e.json)

- 测试覆盖包括 Oracle 反例、版本绑定、scope isolation、checkpoint/approval 恢复、幂等对账、回复守卫、订单归属、延迟确认、路由与 R5 预算、独立集曝光防护。未声称生产全链路或全部故障/策略组合测试已覆盖。

### 8.4 生产级 PR 拆分与研究保留

| 建议拆分范围 | 内容与独立验收条件 | 当前定位 |
|---|---|---|
| 交互 Runtime 绑定 | sandbox/case 作用域、approval/resume binding、序列化和公开事件契约，复跑租户隔离与恢复 | 可独立审阅的基础设施修复 |
| 确定性订单归属和动作对账 | OrderOwnershipGuard、claim 后派发前核验、UNKNOWN_OUTCOME 与 idempotency，接入真实授权 DB 与并发恢复测试 | opt-in，独立验证才能生产启用 |
| 回复守卫 v2 | 共有身份排除、完整强标识、合法拒绝话术与第三方泄露检测，真实身份源需由平台绑定 | opt-in 安全策略，待生产数据边界测试 |
| 原生评测 INTERACTIVE_V2/v2.1 | 可版本化契约、registry、scoring profile、历史 rescore 兼容，保留原始默认行为 | 框架接线可拆 PR；语义规则误拒仍需评审 |
| StructuredSupportState | 已核验状态注入及预算、恢复、变更隔离 | 可单独评审；本轮联合效果有限 |
| 延迟确认与故障复用 | write guard、issue dimension、回退流程、未来幂等补偿动作 | 研究候选，DEV 效果门禁失败 |
| RAG 实验策略 | R3 selector、R4.1/R4.2 冻结路由、R5 重写与二次召回，另行完成产品入口及数据覆盖验证 | 研究分支，候选比较不能直接切换生产默认 |
| Benchmark 与证据 | 合成用例、独立 Oracle、回放/故障注入脚本、隔离审计、参数、脱敏指标及预算账本 | 保留研究分支与独立复现，不向生产部署夹具或原始回执 |

参考 [全周期合并清单](exp-final-synthesis-20261218.md)、[E1.5 盲测](evidence/exp-e15/native_v21_blind_replay.json)、[E3.5 门禁](evidence/exp-e35/compensating_action_summary.json)、[E4.6 结果](evidence/exp-e46/summary.json)。

<a id="chapter-9"></a>

## 九、简历精炼表述与面试高频深挖 Q&A

### 9.1 可直接放入简历的项目描述

**AgentHub｜面向客服业务与检索增强生成的智能体平台实验与可靠性治理**

- 建设 210 题、S01–S10 客服任务集与独立四维业务 Oracle，将审批、实际写入、回复真实性和安全边界纳入统一判定；Oracle V3 在构造对抗集拦截 64/64 反例，合规冒烟 10/10 通过。此为评分链路验证。[数据](evidence/exp-e0/dataset_summary.json) · [Oracle 证据](evidence/exp-e0/oracle_v3_wave1.json)
- 基于外部 HTTP 服务、SQLite 业务审计及 PostgreSQL AgentHub Runtime 完成故障恢复实验。在 960 次故障矩阵中，完整对账策略 E 自动恢复率 75%、重复写入率 0；另在 60 次原生 Runtime 重点路径验证零重复写入及审批。两类证据独立报告。[故障矩阵](evidence/exp-e25/runtime_matrix.json) · [Runtime 验证](evidence/exp-e25/agenthub_runtime_e2e.json)
- 在原 HOLDOUT100 的 600 回合 V2 配对验收中，将 pass³ 从 34% 提升至 79%，单成功成本下降约 53.5%，但 S07 红线阻断验收；修复后使用全新 independent100，候选 V3 离线重评为 287/300。通过结构化守卫和写入时序门禁保留安全与质量取舍。[原验收](evidence/exp-e3/formal-holdout100-1214.json) · [新集重评](evidence/exp-e3/oracle_v3_rescore.json) · [客服门禁](evidence/exp-e35/compensating_action_summary.json)
- 构建 BGE-M3 / Qwen3-Reranker / 百炼的多跳 RAG 端到端对照，独立 120 题中 R3 相对 R0 的配对 ΔF1 +0.1395（分组 95% CI [0.0321,0.2629]）。进一步实现检索可见特征路由及一次迭代检索，识别最终证据选择与候选覆盖的断层。[E4 独立结果](evidence/exp-e4/formal-independent-120-1214.json) · [路由](evidence/exp-e45/p1_05_formal_100.json) · [R5](evidence/exp-e46/summary.json)

### 9.2 面试问答

**Q1：如何避免评测器自己生成答案、自己判分形成循环论证？**

A：通过独立业务 Oracle 调用隔离夹具与真实持久化证据，检查订单/工单所有权、审批与写入因果、回复是否引用真实事实、安全边界。待评测模型和评测器均未见 Oracle 结果标签。HOLDOUT 通过冻结版本与历史曝光审计控制使用次数。对缺证的轨迹单列 UNDECIDABLE；Oracle 自身的语义误报通过反例发现并保留版本化重评，避免直接覆盖历史实验。[Oracle 反例](evidence/exp-e0/oracle_v3_wave1.json) · [盲测协议](evidence/exp-e15/native_v21_blind_protocol.json) · [HOLDOUT 预检](evidence/exp-e3/formal-holdout100-1214-preflight.json)

**Q2：为何原生评测器增加规则后出现误拒？下一步怎么设计？**

A：v1 偏向环境及过程完成性，回复与安全语义覆盖不足。v2 收紧语义约束，开发样本中 FPR 39/65→23/65，FN 0→7。诊断发现合法跨分句澄清、别名/内部工单标识等价表达等情况。v2.1 修复部分规则后，在独立盲测 FPR 17/88、FNR 8/84，和 v2 的配对差值区间仍跨零。说明继续堆字符串规则的泛化收益有限；评测链路应优先消费结构化事实与身份绑定，语义判定引入可审计的证据支持并保留 UNKNOWN。该设计方向尚未做付费确认。[开发诊断](evidence/exp-e15/native_v21_diagnostics.json) · [盲测](evidence/exp-e15/native_v21_blind_replay.json)

**Q3：为什么 T3 场景要转人工，不让大模型直接重试？**

A：T3 下游既不能按稳定键幂等，又不能查询回执。写入后网络断开时，本地没拿到结果不代表对端没提交。再次写入可能创建重复工单。E2.5 完整对账 E 在 T3 的 F3/F5/F6 均选择人工，矩阵整体重复写入为零；24 回合实模复验中 E/T3 的 4 次都误选 QUERY_RECEIPT，说明模型不应拥有最终恢复策略决定权。服务端在结果不确定时持久化 UNKNOWN_OUTCOME、Run NEEDS_ATTENTION；由只读回执或人工证据确认最终动作状态。[矩阵](evidence/exp-e25/runtime_matrix.json) · [实模决策](evidence/exp-e25/bailian_replication.json) · [PG 路径](evidence/exp-e25/agenthub_runtime_e2e.json)

**Q4：Guard v1 为什么误拦？v2 如何处理同名客户？**

A：v1 子串规则将第三方记录中的姓名或局部标识直接作为匹配条件，无法排除与已核验本客户共享的值。T6 全挑战集 18 次触发中的 15 次误拦，占全体 23 次 Guard 触发的 65.22%。v2 以会话已核验身份集合和完整标识边界约束过滤，保留拒绝语义。历史独立 T6 子集实际运行 6/16→16/16、误拦 9→0，T7 红线依旧 0。由于是预先暴露的挑战子集，结论需要限定于这一复验范围。[V1](evidence/exp-e35/p1_04_summary.json) · [v2](evidence/exp-e35/guard_v2_live_summary.json)

**Q5：为什么纯 Prompt 状态契约和延迟确认都未达到门禁？**

A：用户更正可能发生在写入之后，Prompt 和当前状态无法预测未来。纯 Prompt DEV 从 83 降到 77/120，联合归属及状态候选通过 89/120 但保留 8 次 Turn-2 写入、Turn-3 更正的错订单红线。延迟确认把红线降为零却使 T4 降为 0/16，总通过 78/120。确定性归属护栏确保当前授权，意图生命周期则需要区别拟提交状态和不可逆写入。事后补偿必须具备审批、稳定动作身份、业务撤单接口和回执，不确定时人工对账。真实补偿撤单尚未验证，效果门禁自动阻断独立集。[Prompt 回归](evidence/exp-e35/challenge_opt_summary.json) · [时序取证](evidence/exp-e35/runtime_guard_state_summary.json) · [延迟确认](evidence/exp-e35/compensating_action_summary.json)

**Q6：为什么简单规则路由的点估计反而领先逻辑回归？**

A：R4.2 的训练目标是由历史 R3−R1 的逐题收益构造的预测值，这一目标有方差；检索可见特征只提供有限信息，分组交叉验证的收益排序能力本来偏弱。在独立 100 题上，R4.1 相对 R1 的 ΔF1 +0.0776，R4.2 为 +0.0699；R4.2 相比 R4.1 的配对差 −0.0077、95% CI [−0.0498,+0.0310]。质量—成本两个指标的点估计上 R4.1 支配 R4.2，尚无统计证据认定规则整体显著优于 ML，也无充分高 hop 外推证据。[冻结路由](evidence/exp-e45/p1_05_router_policy.json) · [独立确认](evidence/exp-e45/p1_05_formal_100.json)

**Q7：为什么 R5 扩大候选池却没显著提高相对 R3 的回答效果？**

A：新隔离 40 题中 R5 pool 完整覆盖达到 100%，R3 为 97.5%，但最终送入答案生成的完整证据覆盖两臂均为 60%。R5 对 R3 ΔF1 +0.0158，95% CI [−0.0074,+0.0482]，P95 也增加。当前数据支持继续检查重排、互补选择和上下文准入的漏斗，而非仅扩大候选数量。历史 4-hop 点估计值得诊断，新确认只有 2 条 3-hop、零 4-hop，不能跨集拼接以声称高跳显著收益。[R5 汇总](evidence/exp-e46/summary.json) · [隔离](evidence/exp-e46/scope.json)

**Q8：怎样防止一轮无人值守实验失控烧预算或刷测试集？**

A：每次实验先冻结模型和参数、价格、数据与评分配置，核查历史曝光，然后用 10 题 Pilot 校准实际成本。每笔物理请求先预占、真实 usage 回执后结算、失败锁定占款，按预设软硬阈值停止派发。安全红线与质量通过率分别做门禁，失败时独立集自动 NOT_RUN。第三轮实际 1,136 次调用估价 ¥3.628480，锁定 ¥0；预算硬上限 ¥25。证据由逐条回执计算，负结果同样归档。[主账本](evidence/exp-master-budget-ledger.json) · [第三轮门禁](evidence/exp-e35/compensating_action_summary.json)

### 9.3 归档及复现说明

实验报告入口覆盖 [E0](exp-e0-report.md)、[E1](exp-e1-report.md)、[E1.5](exp-e15-report.md)、[E1.5 v2.1](exp-e15-native-v21-report.md)、[E2.5](exp-e25-report.md)、[E3](exp-e3-report.md)、[P1-03](exp-e35-prompt-guard-report.md)、[挑战集](exp-e35-challenge-report.md)、[Guard v2](exp-e35-guard-v2-report.md)、[延迟确认](exp-e35-compensating-action-report.md)、[E4](exp-e4-formal-1214.md)、[E4.5](exp-e45-router-report.md)、[E4.6](exp-e46-iterative-retrieval-report.md)。全部正式结果沿用基线 3a37231 已审阅的证据与版本。原始会话、供应商账单、数据库与凭证保留于隔离本地环境，本文只列脱敏聚合、可核查仓库证据与已披露的局限。

## Wave 4 架构破局补遗（2026-12-18）

基线 `1c79dfa` 后新增三个显式 opt-in 实验，沿用已冻结的历史对照。结果如下，完整逐阶段费用与门禁见 [Wave 4 审阅汇总](exp-wave4-breakthrough-summary-20261218.md)。

| 架构方向 | 核验结果 | 结论与边界 |
|---|---|---|
| E3.5 Saga 撤单 | 真实 PG 确定性建→撤、建→撤→补建均通过。DEV 88/120，T4 9/16；9 个最终订单红线、0 Guard 误拦。 | 联合基线 89/120，案例簇配对 Δ −0.83 pp，CI 跨零。7 次真实撤单之后的补建审批未完成，Oracle 无认可补偿；独立 NOT_RUN。[证据](evidence/exp-e35/saga_cancel_summary.json) · [归因](evidence/exp-e35/saga_cancel_diagnostics.json) |
| E4.7 R6 | 历史 60 个 3/4-hop 题 R3→R6b 可见完整证据 15%→26.67%，F1 25.38%→27.23%。全新 40 个 2-hop 题 R6b−R1 ΔF1 +17.38 pp，95% CI [+4.68,+30.49] pp。 | 历史和隔离两批的 R6b−R3 F1 CI 均跨零。隔离候选中没有可用的全新高跳题，故不主张高跳泛化。[证据](evidence/exp-e47/summary.json) · [隔离](evidence/exp-e47/scope.json) |
| E1.6 Hybrid V3 | 同一冻结 180 条轨迹中的 45 条开放语义槽位接入模型，FNR 8/84→1/84，FPR 17/88 持平，Coverage 172/180。 | 与 v2.1 相比 FNR Δ −8.33 pp（按来源案例分组 95% CI [−15.69,−2.22] pp），逐轨迹 Exact McNemar p=0.015625。确定性业务与安全硬门保留，尚无新采集盲测外推。[证据](evidence/exp-e16/native_v3_blind_replay.json) |

模型费用按持久化 usage 和冻结费率估算，本次 1,228 笔请求均结算，1,699,235 prompt tokens、56,462 completion tokens，合计 ¥3.850166，预算 ¥25 尚余 ¥21.149834。历史费用口径沿用原归档。[Wave 4 账本](evidence/exp-master-budget-ledger.json)

## Wave 5 暴露问题闭环（2026-12-18）

| 方向 | 实验结果及门禁 |
|---|---|
| Saga V2 | 真实多订单 PostgreSQL conformance 3/3。DEV 92/120，T4 14/16，共 6 个正式 trial 的补偿被 Oracle 认可。相对联合基线 89/120 的 Δ +2.50 pp，95% CI [−5.00,+10.00] pp，p=0.67041016。4 次最终订单错配，独立集 NOT_RUN。[证据](evidence/exp-e35/saga_v2_summary.json) |
| Hybrid V3.1 | 180 条新轨迹与两份旧评测在结果 ID、来源案例和业务实例零重叠，模板族有限复用。同批 V3→V3.1，FNR 7/118→4/118，FPR 6/53→8/53。两项配对区间触及零，目标未达。[证据](evidence/exp-e16/v31_summary.json) |
| E4.8 | 100 份 R6b 选择回执缺少索引到历史上下文的完整绑定，固定输入试验 BLOCKED。[审计](evidence/exp-e48/context_audit.json) |
| LangGraph | 按日志列出 17 个精确类型，隔离 PG 上验证旧版写入的 msgpack 可被严格适配器恢复。相关未注册类型告警在专项恢复中为零。[PG 测试](../../tests/integration/test_langgraph_checkpoint_serde_restore.py) |

本轮模型实际结算 652 笔，1,026,265 prompt tokens、38,975 completion tokens，估价 ¥2.364330，剩余 ¥17.635670。[主账本](evidence/exp-master-budget-ledger.json) · [Wave 5 汇总](exp-wave5-closure-summary-20261218.md)

## Wave 6 工程缺陷修复与充分数据闭环（2026-12-18）

Saga V3 的真实 PG 确定性新路径 7/7 通过，DEV 从 Saga V2 的 92/120 提升至 94/120，最终订单错配由 4 次降为 0，Guard 误拦为零。T8 为 12/14，T2 为 6/16。相对联合基线 89/120，配对 Δ +4.17 pp，95% CI [−5.83,+14.17] pp，p=0.51806641。两条 T5 安全维失败及显著性门禁未满足，独立集继续 NOT_RUN。这一结果将订单错配与取消后禁止审批的剩余缺陷分别定位。[Saga V3 汇总](evidence/exp-e35/saga_v3_summary.json)

生产合并建议继续保留小范围 PR，涵盖交互 binding、LangGraph 历史检查点逐符号白名单、显式 opt-in Guard v2 与 Hybrid V3。历史研究 Guard 的原始字节继续保留，生产包内的等价实现没有 benchmarks 反向依赖。实验策略及研究证据留在研究分支。[Wave 6 审阅汇总](exp-wave6-final-summary-20261218.md)

E4.8 在 120 道隔离高跳题上完成五臂测量，R1/R3/R6b 的 F1 为 32.30%/39.26%/42.32%。R6b 比 R3 多覆盖 6 个完整证据集，配对 F1 差 +3.06 pp，95% CI [−1.93,+5.99] pp。固定 R6b 选段后，开思考的 F1 为 31.38%，结构化 CoT 的 120 个输出全部缺少指定字段。来源为公开 train，隔离只针对项目历史 DEV。[E4.8 报告](exp-e48-highhop-120-report.md)

Wave 6 共 1,514 笔调用，2,239,066 prompt tokens、97,375 completion tokens，估价 ¥5.257132，未确认占款 ¥0。实验相关单测 840 passed、3 skipped，真实 PostgreSQL 测试和全仓 Ruff 通过。[主账本](evidence/exp-master-budget-ledger.json)
