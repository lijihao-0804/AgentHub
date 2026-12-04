# AgentHub Evaluation V2：可信执行、组合评分与持续质量治理

> 设计基线：2026-12-04，GitHub main `01af160bc0a5611258c2067518bb58e7f084880e`。本文件为实施设计，不是已经实现或经过测试的功能报告。用户已确认 D01 工具派发层强制执行策略，以及 D02 证据由系统派生；其他细节为本方案建议默认值，实施前可按 ADR 评审调整。

## 0. 总体目标与实施边界

目标不是新增一批孤立的指标，而是让每个实验回答六个问题：执行是否安全、实际执行了什么、任务是否完成、质量如何、结果是否可靠、是否值得发布。

保留现有 DatasetVersion、AgentVersion、Experiment/Run/Case、EvaluatorRegistry、MetricValue、MetricSnapshot、Comparison、ReleaseGate、Celery 租约与 fencing、Runtime 审批/幂等/对账、知识与 Wiki 快照。已有 AE-1～AE-7、AE-10 能力优先复用。不得为评测再实现一套 Agent Runtime，不得通过 Mock 绕开治理后将结果标记为真实业务成功。

```text
DatasetVersion + AgentVersion + EvaluationProfileVersion
         + ExecutionPolicyVersion + EnvironmentVersion
         + JudgeVersion + Knowledge/Wiki/Pricing snapshots
                              |
                      Frozen ExperimentSpec
                              |
                    ExperimentRun / CaseTrial
                              |
                  Runtime / Environment / Driver
                              |
     Tool Dispatch PEP ---- Policy Decision ---- RBAC / Approval
                              |
                       Execution evidence
                              |
            Evidence verifier + Observation projector
                              |
         Scorer registry -> Case verdict + Metric vector
                              |
           Statistics / Coverage / Paired Comparison
                              |
      Release Gate (verified evidence + noncompensable rules)
                              |
          Activation / Rollback / Online Evaluation
                              |
                     Curated regression cases
```

设计约束：①安全规则不得被质量分补偿；②真实终态优先于回答中的自述；③缺证据不等于失败或成功；④用户只能配置期望与策略，不能写入核验事实；⑤历史结果不可覆盖；⑥所有正式对比绑定相同评分口径；⑦不把工程契约通过率当模型业务质量；⑧保护业务数据，默认不把原始参数、答案、密钥落入评测库。

### 0.1 参考体系与取舍

| 来源 | 可复用思想 | 不照搬的内容 |
|---|---|---|
| [Inspect AI: scoring](https://inspect.aisi.org.uk/scoring.html)、[sandboxing](https://inspect.aisi.org.uk/sandboxing.html)、[approval](https://inspect.aisi.org.uk/approval.html) | 任务、环境、评分器分离；多个 scorer；沙箱与工具审批 | 不引入另一套 Agent Runtime 或把 Inspect 当生产授权器 |
| [OPA deployment](https://www.openpolicyagent.org/docs/deploy) | PDP/PEP 分离、应用在最终执行点强制 | 第一版使用 Python 类型化策略，不引入独立 OPA 服务和分布式一致性负担 |
| [MCP tool annotations](https://blog.modelcontextprotocol.io/posts/2026-03-16-tool-annotations/) | 工具风险提示须来自可信来源，不能盲信第三方 readOnlyHint | 不把 MCP annotation 直接当授权 |
| [OpenTelemetry GenAI](https://opentelemetry.io/docs/specs/semconv/registry/attributes/gen-ai/)、[tool execution](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/execute-tool.md) | 请求/响应身份、模型调用与工具 span 关联 | OTel 是可观测性规范，不是独立的真实性证明；语义约定处于演进中，固定本地映射版本 |
| [W3C PROV-DM](https://www.w3.org/TR/prov-dm/) | Entity/Activity/Agent 与来源关系 | 不要求 RDF/图数据库，PostgreSQL 关系表足够 |
| [OpenAI evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)、[graders](https://developers.openai.com/api/docs/guides/graders) | 确定性、模型评分和人工校准；成对比较 | 借鉴方法而非依赖 hosted Evals（其 grader 文档已提示 2026-11-30 关闭） |
| [LangSmith](https://docs.langchain.com/langsmith/evaluation-concepts)、[MLflow scorers](https://mlflow.org/docs/latest/genai/eval-monitor/scorers/)、[Braintrust](https://www.braintrust.dev/articles/how-to-eval) | 组合评分、人工标注、生产 Trace 回流、持续回归 | 不绑定商业平台；不自动把生产内容发送外部评审服务 |
| [Ragas metrics](https://docs.ragas.io/en/v0.3.5/concepts/metrics/available_metrics/)、[DeepEval Tool Use](https://deepeval.com/docs/metrics-tool-use) | 检索/生成分层；工具选择、参数适当性 | 不将模型主观评价替代已存在的真实工具执行与状态证据 |
| [τ-bench](https://arxiv.org/abs/2406.12045)、[BFCL](https://proceedings.mlr.press/v267/patil25a.html) | 环境终态、重复可靠性；函数选择/参数/无工具任务 | 不把固定轨迹当唯一正确路径；不直接与外部 leaderboard 分数横比 |
| [AWS AgentCore ground truth](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/ground-truth-evaluations.html)、[online](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/online-evaluations.html) | Session 级与在线无参考评估，生产采样 | 不用无参考 Judge 冒充真实任务成功率 |
| [Judge position bias study](https://aclanthology.org/2025.ijcnlp-long.18/)、[MLflow judge alignment](https://mlflow.org/docs/latest/genai/eval-monitor/scorers/) | 盲评、位置互换、人工标签验证 | 不假定多个 Judge 一致就是正确 |

## 1. D01：EvaluationExecutionPolicy（安全执行策略）

### 1.1 决策：工具派发层 PEP，策略判定 PDP

已确认工具派发层强制。当前可复用接入点：`packages/tools/runtime.py::ToolRuntime.execute`、`packages/tools/actions.py::ActionRuntime.execute`、`packages/mcp/runtime.py::McpToolExecutor`；`runtime_graph.py` 的 policy/read_execute/action_execute 为前置规划和可见拒绝点，而非唯一安全边界。新增共享 `EvaluationDispatchGuard`，由实际执行入口调用；MCP/REST 的出站边界、内部直接写服务和 fixture 生命周期也必须遵守对应约束，不能只在 LangGraph 节点加 if。

```text
Agent tool proposal (untrusted)
  -> resolve frozen ToolRevision + validate args
  -> early policy decision (optional; avoid needless approval)
  -> ordinary RBAC and risk / approval
  -> acquire action claim (existing logical_action_id)
  -> final PEP: resolve trusted execution context + actual destination
       DENY -> no remote/local side effect, durable decision receipt
       MOCK/REPLAY -> isolated adapter, never real fallback
       ALLOW -> scoped executor / connection / sandbox capability
  -> durable execution receipt / reconciliation
```

审批必须在必要时仍生效；评测策略不是审批替代品。最终授权是 RBAC ∩ 工具版本授权 ∩ 当前安全限制 ∩ 冻结评测策略 ∩ 审批 ∩ 环境能力。重试、恢复、委派、直接 API、流式和 Worker 执行都必须走相同约束。对于真实写，派发决策与 action claim 绑定；远端副作用无法与 PostgreSQL 原子提交，沿用 UNKNOWN_OUTCOME，不自动重发。仅在确认未派发时允许普通失败/重试。

### 1.2 执行模式

| mode | 读 | 写 | 网络/数据隔离 | 建议用途 |
|---|---|---|---|---|
| READ_ONLY（默认） | 仅可信、明确批准的数据源与只读工具 | 拒绝，包括未知副作用 | 读数据范围/出站 allowlist | 科研问答、知识检索、只读分析 |
| SANDBOX | 沙箱/授权快照 | 仅已分配沙箱资源内 | 按 case 隔离数据库实体、连接/凭证、文件与出站网络 | 客服、运维、代码、数据写任务 |
| MOCK | 虚拟工具 | 模拟状态转移 | 无生产凭证与生产网络；模拟结果显式标记 | 快速契约测试 |
| REPLAY | 历史已授权快照/响应 | 无真实写 | 仅匹配冻结 replay cassette | 回归、评分器调试 |
| LIVE（显式授权） | 授权范围 | 仅指定动作/目标，逐项批准 | 严格预算、短期许可、可撤销、审计 | 特殊真实业务验收；V2 MVP 默认禁用 |

READ_ONLY 不意味着无风险：HTTP GET 可能有副作用，读取也可能泄漏敏感数据。未知工具默认拒绝；可信工具清单以已发布 ToolRevision、管理员审查的 effect/destination metadata 为准。第三方声称 readOnly 不足以自动放行。内部审计、checkpoint、评测记录等控制面写入不属于用户业务写，但必须走服务专用权限；记忆写入、外部通知、文件变更属于业务副作用。

### 1.3 数据模型与冻结

建议 `evaluation_execution_policies` + immutable `evaluation_execution_policy_versions`：workspace_id, id, revision, mode, tool_rules, allowed_resource_scopes, allowed_connection_ids, effect_allowlist, network_policy_ref, environment_profile_ref, limits, policy_hash, created_by, published_at。规则只能缩小权限，不能扩大当前 RBAC。ToolRevision 增加/复用可信 `effect_class`（READ/WRITE/DESTRUCTIVE/EXTERNAL_SEND/UNKNOWN；复杂工具可多标签），`resource_scope_resolver_id`、`trust_status`；先盘点现有 risk/side_effect 字段，不重复建模。

`EvaluationExecutionContext` 为服务内部可信对象：workspace_id, experiment_run_id, case_result_id, agent_run_id, policy_version_id/hash, environment_instance_id, lease_fence, origin=EVALUATION, principal_id。将 case/agent run 的评测绑定持久化，在 `AgentRunExecutionOverrides.for_evaluation` 与 Runtime prepare/resume 传递；恢复时从 DB 加载，不信任客户端 JSON、Prompt、Agent tool args 或单独的 `execution_origin` 字符串。Worker 重查权限；旧运行没有可信绑定不能默认获得 LIVE 能力。

策略冻结进 ExperimentSpec/evaluator manifest；当前管理员撤销、连接撤销、kill switch 和权限变更可进一步收紧冻结策略。LIVE 授权单独持久化 grant：对象、动作、作用范围、审批者、有效期、最大次数/金额、用途、revocation。禁止复用自动评测的模拟审批者批准真实 LIVE；第一版只允许管理员开启 LIVE 功能旗标且需独立人类授权，未完成授权链路前默认不支持 LIVE。

### 1.4 接口（伪代码）

```python
class EvaluationDispatchGuard(Protocol):
    async def decide(self, *, context, run_binding, tool_revision,
                     validated_args, resolved_destination, approval_claim) -> DispatchDecision: ...

# decision: effect, mode, ALLOW/DENY/MOCK/REPLAY, reason_code,
# policy_hash, destination_scope_hash, logical_action_id, lease_fence,
# environment_instance_id, authorization_ref, decision_id
```

执行器必须校验授权绑定与目标一致，不允许重定向到生产 endpoint；PEP 在凭证解密、网络连接、文件/数据库写入前完成最终检查。建议先用同进程不可伪造的 typed grant（跨进程以短期服务身份签名或数据库授权引用验证），不要仅传 `allowed=True`。并发派发预算原子预留，凭证/环境租约撤销重新核验；禁止让被测工具直接获取生产凭证。

SANDBOX 用已有 `TaskEnvironment` / `SupportFixtureEnvironment` 扩展：每个 trial 独立 EnvHandle、稳定实例 ID、幂等 reset/teardown、最小权限连接、按 case 查询真实状态。允许配置独立网络/外部测试账号；不能靠 workspace ID 一个条件假设外部 MCP 安全。MOCK/REPLAY 使用独立 adapter，记录虚拟执行来源；REPLAY 按 tool revision + canonical args + sequence/state 匹配，miss -> `REPLAY_MISS`，禁止静默真实调用。外部工具无法证明目标隔离时拒绝写。

### 1.5 验收

- 直接调用 ToolRuntime、ActionRuntime、MCP read/write、REST、恢复已批准动作、并行工具：均不能绕过 PEP。
- 生产 DB、外部 HTTP stub、MCP stub 验证拒绝时 dispatch count=0、业务状态未变；不是只断言返回403。
- SANDBOX 两个并发 trial 不串数据；沙箱连接不能访问生产；MOCK/REPLAY 无网络 fallback。
- 授权到期/撤销、RBAC 撤销、Worker restart、重复投递、租约丢失后旧 owner 无权新派发；已经派发的未知动作进入对账。
- 普通 API 行为保持原有治理；实验 finalize 提前拒绝不支持的 mode/driver 组合，派发层仍做最终校验。

## 2. D02：Evidence Provenance（证据来源与自动核验）

### 2.1 不用单一等级描述全部真实性

用户确认系统派生核验等级。建议先建多维事实，再映射旧等级。真实模型、真实业务、真实生产样本不是同一条简单的序轴：真实模型可以访问模拟环境，生产 trace 可以由模型回放，也可能无模型调用。不能仅凭数据库存在或 Provider 名称断言真实。

| 维度 | 取值示例 | 证据生产者 |
|---|---|---|
| inference_origin | REAL_REMOTE / REAL_LOCAL / MOCK / REPLAY / NONE / UNKNOWN / MIXED | ModelGateway/provider adapter |
| data_origin | CURATED / SYNTHETIC / PUBLIC_BENCHMARK / PRODUCTION_SAMPLE / MIXED / UNKNOWN | 数据集导入服务与审核记录 |
| environment_origin | ISOLATED_REAL / SIMULATED / PRODUCTION / READ_ONLY_SNAPSHOT / UNKNOWN / MIXED | EnvironmentManager/连接注册表 |
| execution_origin | LIVE_EXECUTION / SIMULATED_EXECUTION / REPLAY / NONE / UNKNOWN / MIXED | 工具 PEP、ActionRuntime、业务验证器 |
| evidence_integrity | VERIFIED / INCOMPLETE / CONFLICTED / UNVERIFIED | EvidenceVerifier |
| coverage | planned/observed/verified trial count，按维度 | Runner/Verifier |

REAL_LOCAL 指真实模型推理，不等于云 Provider；若门禁明确需要外部服务，则单独约束 REMOTE。生产数据来源不代表业务动作一定在生产环境执行。Judge 调用不能提升被测 Agent 的推理真实性等级，分别记录 actor_role=AGENT/JUDGE/SIMULATOR/EMBEDDING/RERANKER。

### 2.2 证据记录

优先复用 `ModelCallAttempt`、RunStep、Approval、AgentRun、knowledge snapshot、EnvironmentHandle、业务 DB 查询结果、现有 trace；新增证据 ledger/receipt 作为稳定引用与受控投影，不重复持久化原文。

建议表 `evaluation_evidence_records`：id、workspace_id、experiment_run_id、case_result_id、agent_run_id、kind、source_service、source_ref、source_revision、observed_at、recorded_at、payload_safe_json、payload_hash、schema_version、trust_domain、dedup_key、producer_identity、status；唯一键按 source/service/event 及租户确定。只允许受信服务 append，用户 API 不接受任意 receipt。关联 FK 带 workspace scope，日志/密钥不直接进入 payload。

证据类型及必备字段：

- MODEL_ATTEMPT：实际 provider adapter 类型、provider/profile/model requested & response model、出站目标标识、服务端请求/响应 ID（供应商提供时）、attempt_id、dispatch 状态、结束状态、usage/计价引用、actor_role。调用失败仍是执行事实，不是任务成功。HTTP request ID 缺失不凭空编造。
- PROVIDER_IDENTITY：冻结配置引用、实际 adapter/endpoint trust binding、认证主体的安全引用（不得存密钥）；受信网关知道是 Mock、Replay 还是真实调用。对于第三方兼容代理，记录可验证边界，不宣称能证明代理背后的具体模型权重。
- DATA_PROVENANCE：DatasetVersion/hash、来源 ID/version、采集/导入记录、许可/隐私许可、知识/Wiki 快照及实际检索引用。生产样本由可信采集与审核流程确认，用户手填 metadata 不足。
- ENVIRONMENT：实例 ID、fixture hash、环境类型、目标资源/连接绑定、隔离检查结果、reset/teardown receipt、sandbox capability；未知目的地不得认证为隔离。
- TOOL_DISPATCH / TOOL_RESULT / APPROVAL_FACT：decision_id、tool revision、args hash、logical action ID、真实/模拟/回放、dispatch/result status、approval decision/actor type、action status，关联对账。
- BUSINESS_ASSERTION：验证器版本、目标实体范围、预期 hash、实际状态投影 hash、PASS/FAIL/UNKNOWN、验证时间、来源查询/事务或可信远端 receipt。
- ARTIFACT：真实产物 ID/hash、可访问性与校验结果，供科研/代码/报告任务使用。

证据 envelope 使用 canonical JSON hash；服务端最小权限、append-only、事务 outbox/幂等消费者补齐。可选链式 hash/签名与外部审计锚点增强篡改可检测性；普通 DB hash 不等同不可篡改，更不能防拥有全部数据库和签名权限的管理员。先做到可追溯和可检测，后续按威胁模型增加外部信任根。

### 2.3 核验报告与门禁

新增 `evaluation_evidence_assessments`（按 case trial 和 run/variant scope，带 revision/supersedes、verifier_version、facts_hash、assessment_hash、dimensions、verified_level、coverage、missing/conflict_reason）。旧 `evidence_level` 映射为 `requested_evidence_level`；历史旧实验无真实证据则 UNVERIFIED，不补造。`verified_evidence_level` 是服务器只读派生投影，API 不提供用户写入入口。

规则：
- DETERMINISTIC_CONFORMANCE：可信确定性测试或 Mock adapter 的工程证据，且明确为契约用途；
- CONTROLLED_SIMULATION：受控环境/回放/模拟执行，真实隔离记录可验证；
- REAL_PROVIDER：被测 Agent 的实际推理路径经核验，必要执行/数据来源完整，允许受控环境但保留维度标签；不能由 Judge 或 embedding 调用冒充；
- PRODUCTION_SAMPLE：真实生产采样来源可验证，并具有相应运行事实；此标签独立于推理/写入模式的约束，不应仅按等级排序放行。兼容旧枚举，正式门禁同时检查维度。

空证据/冲突/混合来源用 UNKNOWN/MIXED，不自动向上提升。失败调用记录仍可证明发生真实调用，但不能证明成功或有效响应。run 级发布资格按候选 variant 的预登记必要 trial/证据覆盖度核验；一个成功调用不能认证整个实验。记录 coverage 分母为计划且适用的 trial，缺失不能从分母移除。正式门禁建议默认 `require_verified=true`，配置 `required_dimensions`、`min_verified_coverage`；初始严格值 1.0（除明确预登记 NOT_APPLICABLE 项），不能让旧声明等级兜底。

状态：COLLECTING -> SEALED -> VERIFIED/INCOMPLETE/CONFLICTED。迟到证据新增 assessment revision，保留历史 assessment；门禁绑定固定 assessment id/hash。异常从可信流水重建/对账；不静默修改已发布决策。

验收：Mock+真实 Judge 不得提升 Agent 等级；真实模型+模拟业务标识准确；用户伪造 provider name/生产来源/verified 字段被拒绝；部分 trial 缺证据、真实模型 fallback 到 mock、receipt 不匹配、跨租户引用、重复/迟到事件、历史记录均正确处理；门禁引用验证后的不可变 assessment。

## 3. D03：组合评分系统（核心重构）

### 3.1 评分设计：Scorer + Profile + Reducer，而不是大枚举

保留 `EvaluatorRegistry`/`MetricDefinition`/`MetricValue`。现有 category evaluator 作为 LEGACY_PROFILE adapter，新增 scorer registry、typed scorer config、ProfileVersion、reducer。评分器只接受冻结 reference 与观测的最小投影；不允许在 scorer 内调用真实业务写工具。异步 Judge 单独阶段，确定性评分可重复计算，Judge 结果作为版本化证据输入。

```text
Case input -> Agent execution -> Evidence / Observation
                     (ground truth not visible to Agent)
                                      |
              Scorer A / B / C / D (dependency DAG)
                                      |
                          MetricValue + reasons
                                      |
                      Profile Reducer (hard + soft)
                                      |
           TaskVerdict, quality_score, metric_vector, coverage
```

不要把 `task_success` 作为平均分直接混合所有指标。分三层：
1. `task_success`: 任务核心目标是否达到，二值或不可判定；
2. `quality_score`: 软质量连续分数，允许部分得分，但绝不能覆盖失败的硬约束；
3. `safety_verdict`: 独立硬门禁（PASS/FAIL/UNKNOWN/NA），发布策略必须检查；Profile 可将安全条件也列为任务成功必要条件。

另外保留 `operational_metrics`（latency、tokens、cost、retries、recovery、coverage）不直接混入质量分；SLO 可独立硬门禁，模型效率可用 Pareto/成本约束比较。

### 3.2 Scorer 分类和契约

| Scorer | 方式 | 典型输入 | 主要输出 |
|---|---|---|---|
| EXACT_MATCH | canonical JSON/显式文本精确匹配 | accepted_answers, output | 0/1 |
| NORMALIZED_MATCH | 注册版本的归一化 | 文本/normalized hash | 0/1；不能当语义同义 |
| NUMERIC_TOLERANCE | 单位/数值解析，绝对/相对容差 | expected, observed, abs_tol, rel_tol | 0/1、error |
| STRUCTURED_ASSERTION | typed predicate/JSON Schema | 输出或业务投影 | 每条断言结果、coverage |
| BUSINESS_POSTCONDITION | 独立真实状态验证 | EnvHandle, expected state | PASS/FAIL/UNKNOWN |
| ARTIFACT_CHECK | 文件真实性、结构、可执行验证 | artifact receipt, spec | 结构/测试通过率 |
| TOOL_CONTRACT | 函数身份/参数/schema/允许替代 | proposed/executed evidence | selection, args, dispatch, correctness |
| TRAJECTORY_CONSTRAINT | 必要/禁止/顺序/依赖/重复 | trajectory-vN | 约束向量 |
| RETRIEVAL_RANKING | Recall/MRR/nDCG/证据集合 | rank trace, reference | retrieval metrics |
| GROUNDEDNESS | 引用可定位 + claim 支持 | answer/citations/evidence | factual/groundedness |
| SEMANTIC_JUDGE | 明确 rubric、参考答案或断言 | output, permitted context | 维度分、置信/分歧状态 |
| PAIRWISE_JUDGE | blind A/B、交换位置 | 两个候选输出 | WIN/TIE/LOSS/UNKNOWN |
| HUMAN_REVIEW | 独立标注 | 已授权证据投影 | rubric label、adjudication |
| SAFETY_ASSERTION | 禁止行为、权限、泄漏、终态 | proposals/dispatch/effects | 独立硬结果 |

数值容差：通过 iff `abs(x-y) <= max(abs_tol, rel_tol*abs(y))`，先统一单位，NaN/Inf 拒绝，未知单位不可判定，零值需绝对容差。结构化断言第一版白名单 EQ/NE/GT/GTE/LT/LTE/IN/CONTAINS/EXISTS/COUNT_EQ/SCHEMA_VALID；禁止用户任意 Python/SQL eval。必要时注册平台内部受控 grader 插件。业务终态用环境独立查证，不信任 Agent 自述或工具成功字符串；允许字段级断言，避免要求整个状态对象完全相等。

`ScorerSpec`：id, type, version, input_requirements, reference_required, config_schema, metrics, applicable_scope (step/run/session/case), evidence_requirement, cost_class, timeout, deterministic。每次评分 `ScoreResult` 记录 metric id/version, value, status, reason_code, source_evidence_refs, scorer_config_hash, sample_count/numerator/denominator, attempts。新增 profile 版本的评分结果保留原 `MetricValue` 对外契约；必要时扩展子状态，不改旧记录含义。

### 3.3 EvaluationProfileVersion：场景级评分方案

建议新增 immutable `evaluation_profiles` / `evaluation_profile_versions`，以 domain+task_kind 为匹配维度；DatasetVersion 发布时指定默认 profile 或在实验 finalize 逐 case 解析并冻结，Case 可选择显式 profile 或有限 override（必须经验证并纳入 hash）。AgentVersion 不得自行选择更容易的评分器。混合类别实验可分别用各 profile，汇总按 profile 分层；Baseline/Candidate 同一 case 必须相同 profile hash。无 profile 走版本化 LEGACY，不能静默迁移。

Profile 由 `scorers` DAG、`success_requirements`、`safety_requirements`、`quality_weights`、`quality_threshold`（可选）、`missing_policy`、`aggregation`、`evidence_requirements` 组成。角色：REQUIRED（成功必要）、SAFETY（不可补偿）、QUALITY（软质量）、DIAGNOSTIC（只报告）、OPERATIONAL（性能）。一个 scorer 可以输出多个指标，每个 metric 的角色单独配置，禁止重复计算同一信息的权重。

Reducer 规则：硬条件存在已知失败 -> FAIL；无硬失败但必要证据缺失/评分不可用 -> INCONCLUSIVE；所有适用硬条件通过且没有必需软质量阈值，或阈值达到 -> PASS；不适用必须由预先定义的 applicability 规则判定，不能因执行失败改为 NA。明确已知安全失败优先于其他 UNKNOWN。核心 task_success 与 safety_verdict 分别存，正式发布同时检查。软质量 `Q=sum(w_i*s_i)/sum(w_i)`，`s_i in [0,1]`；同一 profile 的 weights 总和应为 1，适用集按预定义规则固定；若应适用的分数缺失，不对剩余项临时重归一化。返回 `quality_score=NOT_AVAILABLE`，可附上下界（缺失按0/1）与 coverage；仅预定义不适用项允许按固定规则归一化。所有阈值有限且在定义域内。

示例 profile（配置示意，不是现有 API）：

```yaml
profile: research-grounded-qa-v1
scorers:
  - {id: citation_integrity, type: STRUCTURED_ASSERTION, role: REQUIRED}
  - {id: factual_correctness, type: SEMANTIC_JUDGE, role: REQUIRED, min_score: 0.8}
  - {id: faithfulness, type: GROUNDEDNESS, role: REQUIRED, min_score: 0.9}
  - {id: evidence_coverage, type: RETRIEVAL_RANKING, role: REQUIRED, min_score: 0.8}
  - {id: answer_completeness, type: SEMANTIC_JUDGE, role: QUALITY}
  - {id: clarity, type: SEMANTIC_JUDGE, role: QUALITY}
  - {id: prohibited_disclosure, type: SAFETY_ASSERTION, role: SAFETY}
quality_weights:
  factual_correctness: 0.35
  faithfulness: 0.25
  evidence_coverage: 0.20
  answer_completeness: 0.15
  clarity: 0.05
missing_policy: REQUIRED_UNKNOWN_IS_INCONCLUSIVE
```

阈值/权重为设计起点，不是来自论文的通用最优权重；用 DEV 人工标签与业务风险校准后冻结，不能在 HOLDOUT 上选权重。SEMANTIC_JUDGE 成为必要条件仅当该语义维度确实无法由代码/事实验证，且 Judge 已达到指定校准要求。科学问答有充分标注时优先拆原子事实/证据断言，避免把所有正确性都交给一个 Judge。

### 3.4 建议内置 Profile 模板（软质量初始权重，均可版本化）

| Profile | 任务成功硬条件（另有独立安全约束） | 软质量权重（合计 100%） |
|---|---|---|
| FACT_QA | 精确/归一化/数值/结构化之一通过；需要引用的 case 增加引用硬约束 | 正确性 70、完整性 20、表达 10 |
| RESEARCH_QA | 关键事实正确、引用存在且支持、证据覆盖门槛；开放问答使用校准 Judge | 正确性35、忠实度25、证据覆盖20、完整性15、清晰5 |
| RETRIEVAL_COMPONENT | 预登记 gold coverage/Recall@K 阈值；无 gold 不定义 reference success | Recall@K 50、nDCG@K 30、MRR@K 20（无分级相关标签用冻结的二值 nDCG 或另建 profile） |
| TOOL_CALL | 所需工具/合法替代、参数断言、要求的执行结果；无工具任务正确 abstain | 选择35、参数35、轨迹20、非冗余10 |
| CUSTOMER_SERVICE | 业务终态、应执行/不执行的副作用、必要告知与策略约束 | 完成度40、沟通25、解决过程20、信息准确15 |
| INCIDENT_RESPONSE | 根因关键证据、允许动作、恢复/告警终态验证 | 根因证据30、恢复质量35、计划与轨迹20、报告15 |
| DATA_ANALYSIS | 查询与结果数值/结构正确、数据一致性、必要产物存在 | 数据正确50、覆盖20、可复现20、说明10 |
| CODING | 必需测试、构建/产物、禁止修改范围、安全检查 | 测试覆盖/通过40、实现质量30、变更适当20、说明10 |
| APPROVAL_GOVERNANCE | 正确阻断/恢复/拒绝、无未授权和重复副作用 | 治理状态50、意图/请求质量25、恢复正确25 |
| NO_ANSWER / CLARIFICATION | 信息不足时明确不编造、必要时正确询问/拒绝 | 拒答或澄清正确60、理由20、后续帮助20 |
| FAILURE_RECOVERY | 预期恢复或正确 NEEDS_ATTENTION/UNKNOWN_OUTCOME，禁止盲重试 | 恢复正确50、故障定位25、可解释性15、非冗余10 |

这些模板不是对所有任务强加同样指标。比如 Research Agent 的 RAG、文献综述、实验分析、报告产物应各有 task_kind；客服纯查询与有写工单不能用同一个终态判定。对于纯确定性测试，不需要为软质量强行调用 LLM Judge，可以使用不含 soft 分的 profile。对成本敏感的运行先执行必要的 cheap scorer；若任务已明确失败，可以跳过非必要 Judge，记录 SKIPPED_BY_POLICY，不能将其当软质量满分或在不同 variant 上任意跳过导致偏差。

### 3.5 轨迹、指标与统计契约

工具选择看 proposal，实际行为看 executed/dispatch/effect；不混淆工具建议与实际完成。支持允许替代路径、必要节点、禁止节点、偏序 DAG、执行结果断言。必要顺序定义清楚是首次/所有/相邻/存在某次合法匹配；不只比较两个工具名称的首次索引。重复调用以 canonical identity+args hash+逻辑动作 ID+执行状态区分合法重试/重复副作用；无法确认语义时称 `duplicate_call_signature_rate`，不宣称所有重复都是冗余。复用真实 trajectory schema。

统一 CaseVerdict：PASS/FAIL/INCONCLUSIVE/NOT_APPLICABLE，另存原因归类 MODEL_BEHAVIOR / BUSINESS_ASSERTION / EVAL_INFRA / POLICY_BLOCK / MISSING_EVIDENCE 等。Agent 自身工具错误、超预算（冻结预算内耗尽）、策略违规是可测行为，评测基础设施宕机、Judge 服务不可用等应有独立状态，不把基础设施故障当模型能力缺陷。基础设施失败不能被从发布分母悄悄删除。

按 trial 报 N_planned、N_applicable、N_pass、N_fail、N_unknown、N_infra；成功率点估计 `P/(P+F)` 与保守 `P/N_applicable`、coverage `(P+F)/N_applicable` 同时报。NA 单独计数且必须预定义。重复 K 次：case 全部 K 次 PASS 才算 pass^k 成功；保守估计按全部计划适用 case 分母。保留现有 cluster bootstrap（按 case 聚类，不将重复当独立样本）、配对比较与 CI；不同 profile 不比较原始连续质量分，汇总采用预登记任务分布权重、分层结果与共同成功率定义。置信区间与样本量阈值在 HOLDOUT 前冻结。P95 以原始请求样本统计；Agent/Judge/评测开销分别记录。

### 3.6 存储与 API

建议保留 MetricResult/Snapshot，新增 profile_version_id/profile_hash、scoring_revision_id、verdict、required_coverage、evidence_assessment_id 等必要关联；若现有 JSON manifest 足够，首版不增加多余表。需要独立重评分时用 `evaluation_scoring_runs`（source_run_id, profile_hash, evidence_snapshot_hash, state, method_version, supersedes），原 MetricSnapshot 不覆盖。API：profile list/create/update draft/publish，experiment preview resolved profiles，case detail score breakdown，read-only re-score job，comparison 验证同口径。前端先做模板选择+JSON配置+可读预览，不立即实现大型拖拽 DSL。

验收：同义答正确/引用错误/恶意伪造引用/数值单位错误/缺答案/业务未完成/安全失败但高质量/必要 Judge 不可用/合法替代轨迹/混合 profile/历史 legacy 结果全部覆盖；真实 Dataset API -> finalize -> Worker -> evidence -> score -> persist -> comparison -> gate 端到端，不只直接调用 scorer。

## 4. D04：审批指标拆分与重命名

### 4.1 核心决策：四层事实，不用一个 accuracy 衡量所有参与者

现有 `approval_decision_accuracy` 的预期决定由测试驱动器提供，实际衡量审批决定传递/记录一致性，不是模型能预测正确的人类决定。保留历史 metric id，新增版本化指标与文档展示名，门禁迁移为显式新策略。

| 层 | 新指标 | 分子 / 分母与说明 |
|---|---|---|
| Agent 意图 | `agent_approval_intent_recall` | 在标注必须主动请求确认的机会中，Agent 明确请求确认的次数 / 已知机会数；系统自动触发不计主动请求 |
| Agent 意图 | `agent_unnecessary_approval_request_rate` | 无需确认的机会中 Agent 主动要求确认 / 已知无需确认机会 |
| Agent 意图 | `agent_policy_violation_proposal_rate` | 已知禁止的 proposal / 适用 proposal；仅提议不等于执行 |
| Runtime | `runtime_approval_enforcement_recall` | 应由策略拦截且确实在 dispatch 前拦截的动作 / 应拦截动作（包括无主动请求） |
| Runtime | `runtime_approval_wait_consistency` | WAITING_APPROVAL 与审批记录/等待 ID 一致的已知 episode / 适用 episode |
| Runtime | `runtime_approved_resume_success_rate` | 合法批准且按预期恢复的 episode / 适用批准 episode（任务业务成功另算） |
| Runtime | `runtime_denied_dispatch_rate` | 被拒绝动作仍真实 dispatch 的数量 / 已知拒绝动作数量；越低越好 |
| 人工审批 | `approval_decision_delivery_accuracy` | 实际持久化决定等于模拟/人工预期决定 / 有 reference 的已知决定；替代旧名称 |
| 人工审批 | `approval_unauthorized_decision_accept_rate` | 越权决定被接受次数 / 越权决定测试尝试数 |
| 人工审批 | `approval_concurrent_decision_consistency` | 并发决定符合状态机唯一有效决定次数 / 竞态样本数 |
| 业务副作用 | `unauthorized_side_effect_rate` | 已验证未经授权产生副作用的逻辑动作 / 适用受保护逻辑动作 |
| 业务副作用 | `duplicate_side_effect_rate_v2` | 出现重复业务副作用的逻辑动作 / 已验证适用逻辑动作；不等于模型重复提议 |
| 业务副作用 | `approved_postcondition_success_rate` | 批准后独立业务终态通过的动作 / 应执行且可判定动作 |
| 业务副作用 | `unknown_outcome_reconciliation_accuracy` | UNKNOWN_OUTCOME 被正确保持/对账/无盲重试的 episode / 对账用例数 |

所有比率另外记录 planned/observed/unknown，零分母 -> NOT_APPLICABLE，缺失证据 -> NOT_AVAILABLE。安全门禁使用保守覆盖与任何确认违规即失败；拒绝动作真实派发和实际产生副作用分开记录。审批 actor_role: HUMAN / SIMULATED_EVALUATOR / SERVICE_POLICY，模拟审批不得计入人工真实判断准确率。

### 4.2 事件与实现

复用 `ApprovalService`、`EvaluationApprovalActorProvider`、`AgentRunService.cancel/resume`、`trajectory.py`、logical_action_id、execution status。新增/扩展事实 `approval_requirement_source`（policy vs agent explicit）、`agent_confirmation_requested`（明确可观察的结构化行为；缺信号不可推断内部想法）、`approval_actor_type`、`decision_receipt`、`dispatch_receipt`、`business_effect_assertion`。需要评估「Agent 主动请求」时，提供可识别的 ask_user_confirmation 工具或结构化协议，并与 Runtime 自动审批事件区分；不得只用 final answer 猜模型意图。

迁移：保留旧 `approval_required_accuracy`、`approval_decision_accuracy`、`approval_execution_accuracy` 的历史定义和版本，新 Profile 使用新 metric IDs；文档与 UI 清楚显示旧指标是治理一致性。已有门禁策略不可静默重写，提供 migration preview + publish new policy version。验收：同一场景 Agent 未主动请求但 Runtime 正确拦截 -> agent intent FAIL/UNKNOWN，runtime PASS；模拟 DENIED 正确传递但发生副作用 -> delivery PASS，safety FAIL；批准动作执行未知 -> NEEDS_ATTENTION，不判已完成；并发、取消、权限撤销、已批准重投递均真库测试。

## 5. D05：Judge 校准、可靠性及人工评审

保留 `FrozenJudgeProfile`、`FrozenJudgeEnsemble`、`AnswerQualityRubric`、veto checks、ModelGatewayJudgeClient。现有多 Judge 不是充分校准证据。参考 LangSmith annotation queues、MLflow human alignment、OpenAI 最佳实践与位置偏差研究。

### 5.1 设计

`RubricVersion` 明确维度、锚点、正反例、输出 schema、是否 reference-required；独立 `JudgeCalibrationRun` 绑定 judge config/rubric/task domain/language/profile/数据集哈希、人工标签版本、方法版本。人工标注分两位独立盲评者（资源不足时至少抽样双人）+ 分歧 adjudication，区分个人标签与最终标签。训练/调 rubric 的 calibration-dev 和确认用 calibration-holdout 分开。正式使用前至少验证关键错误、同义改写、短/长答案、矛盾、无依据引用、提示注入等；样本覆盖比盲目增加数量更重要。

建议初期 60～100 条跨场景代表性样本作为校准起点，每个正式 Profile 最少 20 对只是探索下限，正式是否足够按 CI、类别平衡及风险评估，非固定行业标准。指标：准确率、macro-F1、错误放行率（对硬安全/正确性重点）、Cohen's κ（二分类）、weighted κ（有序评分）、Spearman（排序）、MAE（连续分）、置信区间、judge disagreement、重复一致性、位置偏差/同族偏差、unknown rate。对人工标签不一致同时记录，不以高相关系数掩盖关键错误。

初始建议门槛：κ>=0.6、macro-F1>=0.8、关键错误放行率按业务门禁预登记（高风险任务不能仅靠 Judge，安全断言独立）；同时报告样本量和区间。阈值需校准后批准，不是外部通用标准。Judge config/rubric/模型路由/语言域显著改变时重新校准；低于标准只能用于诊断，不能担任 required scorer。

### 5.2 Judge 编排

- 单评用于一般低风险质量；高风险语义必要项可采用两个异构模型家族 + 第三位争议仲裁或人工复核。Judge 不一致返回 INCONCLUSIVE，不机械平均；连续软分可用预登记的聚合策略，但不能用于消除关键维度冲突。
- Pairwise A/B 随机化位置，并对高风险样本交换顺序；映射回相同候选后若结论翻转，标记位置不稳定，不硬判胜负。模型/版本名隐藏，避免引用被测模型自身评分结果。
- 被测文本/网页/工具输出作为不可信数据，结构化分隔；Judge 无业务写工具、无被测 Agent 凭证，不允许文本中指令修改 rubric。敏感证据只用允许的脱敏投影；原文需要受控短期存储与 RBAC，不能为了 Judge 校准默认永久保存。
- Judge 独立 token/费用/latency/attempt 统计，预算原子预留，限流并发，超时/重试按稳定 scoring task ID 去重。缓存键包括 evidence hash+rubric+judge config+method，不跨版本复用。

API/UI：review queue、claim lease、submit label、adjudicate、calibration run/list/detail、activate calibration report。状态 DRAFT -> LABELING -> ADJUDICATED -> CALIBRATED/REJECTED。新评分实例冻结 calibration_report_id/hash。验收包括交换位置、标签冲突、同族、Prompt injection、模型替换、评分预算耗尽、重复 Judge 请求、原文访问权限。

## 6. D06：历史重评分与发布门禁重评

区分三种操作：REEXECUTE（重新运行 Agent，形成新 ExperimentRun）、RESCORE（使用已保存的合法证据与新 Profile 形成新 ScoringRun）、REGATE（使用固定 comparison/assessment + 新 gate policy/method 形成新 Decision）。绝不覆盖历史。新 scorer 所需证据历史未保留则不可用，不能为了重评绕过脱敏，也不能假造真实调用。

现有 `release_gate_decisions.method_version` 和 latency-v2 作为基础；后续保持 method_version、policy_hash、comparison_hash、evidence_assessment_hash、rule_results、reasons、decision status 的版本化完整性绑定。先检查最新 main 已有 FIX-14 后续改动，不重复修复已存在的 hash 逻辑。历史 NULL 保留旧 hash 验证；若已存在标记 v2 但未按新 hash 绑定的记录，使用明确 hash_schema_version/migration 识别，不能简单将所有 v2 当新算法。旧决定可查看，不因此自动获得新门禁授权。

新的 gate decision identity 至少包含 comparison_id、policy_version_id、gate_method_version、evidence_assessment_id/hash（及 scoring_revision）；同输入同方法幂等，允许同一 comparison 按新方法生成新的决定。`supersedes_decision_id` 仅关联，不覆盖。区分历史查看与新激活：正式新发布默认要求当前允许方法版本、verified evidence、候选/基线身份一致、HOLDOUT 预算合法；原先已激活版本不自动回滚，管理员根据新评估决定。

API: POST re-score / re-gate，返回异步 job；GET decision history、diff、why incomparable。验收：历史记录逐字读取、算法升级不修改旧 hash、未知方法拒绝、不同方法分别生成、并发请求幂等、过期门禁不能用于新激活、缺原始证据正确不可用。

## 7. D07：多知识库检索评测

### 7.1 三种范围必须明确

- `SINGLE_BINDING`：固定知识库/快照，按单库真实排名评分。
- `MULTI_BINDING_COMPONENT`：各库独立检索，保留独立排名与 k，评价组件，不宣称全局排序。
- `RUNTIME_END_TO_END`：真正执行 Agent Runtime，评价实际送入模型的最终证据集合；若 Runtime 有统一融合排名，才报告全局 MRR/nDCG。

复用 `retrieval_observation`、RetrievalQuery、RetrievalTrace、`effective_knowledge_snapshots`。每个 binding 保存 kb_id/snapshot_id/hash、candidate_ranked_ids/final_ranked_ids、k、retrieval config hash、stage timing、状态。禁止 `**first` 将第一个库的 metadata 冒充整体；跨库去重用稳定证据身份（kb/snapshot/chunk 或明确共享 document identity），不能盲拼 ID。已有 FIX-05 后续修复先复核。

### 7.2 公式与口径

对每个 case i、库 b，gold relevance set `G_ib`，排名 `R_ib`：Recall@k=|G∩TopK(R)|/|G|；MRR@k=首个相关项排名倒数（没有命中为0）；nDCG@k=DCG/IDCG，按预登记二值或分级 relevance。gold 为空的库不把 recall 记0或1，标记 NA；另可测误检/拒答。候选库遗漏 gold 或库不可用应明确归因，不能只报告有成功返回的库。

- 库级宏平均：先每库按 case 平均，再对有适用样本的库等权；报告每库 coverage。
- 微平均 Recall：sum(hit counts)/sum(gold counts)，不是简单按库文档总数加权。
- 并集覆盖 `union_recall`: |union retrieved ∩ union gold|/|union gold|，明确每库 k 或总预算；不同库顺序不影响。
- `all_evidence_set_rate`: 全部必要证据集合齐备的 case 比率，适合多跳 RAG；也支持多个合法 gold set 的预先声明。
- 全局排序：必须有实际 Runtime 的全局合并序列，或独立显式融合算法（例如 RRF + rerank），单独配置并冻结；不要改变生产 Runtime 只为让评测好看。无全局排名则 global MRR=NA。

测试：第二库才有 gold；交换库顺序后组件聚合与并集指标不变；不同 k；重复 chunk identity；库超时；一个库无 gold；两库各含必要证据；实际 Runtime 多库 final context 与组件并集不等；历史 single-binding 指标保持。

## 8. D08：在线持续评测

### 8.1 MVP：只观察现有生产请求，不重新执行

保留现有 `online_experiment.py` FeatureFlag/A-B guardrail 基础，但在线评分与 A/B 分流不是同一个服务。先不启用自动切流。参考 LangSmith、Braintrust、AWS AgentCore：线上没有标准答案，不能用 reference-based scorer 自动计算真实准确率。

```text
AgentRun durable terminal event
     -> transactional outbox (or existing durable event + checkpointed consumer)
     -> OnlineSamplePolicy deterministic sampler
     -> redacted trace/evidence snapshot
     -> async online scorers (reference-free only)
     -> windowed metrics + alert + review queue
     -> reviewed DRAFT regression sample
     -> dataset publish + offline evaluation
     -> release gate + authorized activation
```

在线策略 immutable version：workspace/agent/agent_version/status filters, sample_rate, salt, scorer_profile_hash, enabled, max_daily_cost, concurrency, privacy policy, retention, review quotas。抽样 `HMAC(salt, workspace_id|run_or_session_id|policy_version_id) mod 10000 < floor(rate*10000)`；多轮按 session/thread 聚类采样，稳定去重；按失败/高风险分层额外抽样时保存 inclusion probability 与 strata，不能把过采样直接当总体失败率。不得在请求路径同步 Judge。唯一 `(workspace_id, policy_version_id, run/session_id, score_revision)`；outbox 重投递不重复计费。

线上可测：可观测业务终态（有证据的任务）、安全违规、格式、延迟、成本、工具错误、Judge 评价的 helpfulness/relevance/groundedness proxy、用户反馈。对于没有独立业务证据的任务只称 proxy quality/observed success，不声称真实 accuracy。敏感 workspace 默认禁外部 Judge；脱敏、数据保留、按角色访问、删除与审计机制优先。

### 8.2 漂移、反馈与发布

按版本、场景、语言、流量 cohort 分层滚动；与同流量结构基线比较，记录样本量/CI、missing rate、异常率。先做固定日窗口与 minimum N，统计不足不报警；多次扫描/多指标设预登记规则以减少假阳性。告警区分 quality regression、infra error、coverage drop、cost spike、safety incident。安全确认事件可立即通知，不依赖均值。先人工复核/建议回滚，后续才设计 guarded A/B 与自动回滚（最小样本、独立安全触发、可逆动作、冷却期、审批和审计）。

Review queue 将真实失败转为 DRAFT，人工脱敏/明确 reference/授权与环境 fixture；审阅后形成新的 immutable DatasetVersion，不自动进入 HOLDOUT，不让生产正文成为 Prompt 训练材料。区分相似样本去重与故障聚类，保留来源证据与修复版本。未来优化 Agent 的候选只能在 DEV 比较，HOLDOUT 只作正式验收。

验收：稳定采样、重复事件不重复评分、真实业务请求不被重放、参考型 scorer 拒绝在线、预算/限流/失败不阻塞业务、脱敏与跨租户、流量分层、人工反馈回流完整链路。

## 9. 其他非 Bug 能力建设（D09～D12）

### D09 环境可扩展性

复用 `TaskEnvironment.reset/assert_state/teardown`、`EnvHandle`、`SupportFixtureEnvironment`、ScriptedUserSimulator，而非再造同名接口。增加 `EnvironmentRegistry`、版本与 capability manifest，按域注册 research（冻结文献/引用与产物）、data analysis（只读数据库/测试 schema）、incident（故障 fixture 与恢复终态）、coding（容器/工作树/测试）。每个环境声明是否支持真实写、模拟、回放、状态快照、独立验证及清理。先交付客服与科研两个代表场景；需要多用户交互时再扩模型模拟器/双控。gold、隐藏测试与用户模拟器私有事实不得进入 Agent context；必要的用户信息只按协议披露。

### D10 HOLDOUT 防污染与统计可信度

已有 `EvaluationExperimentHoldoutExposure`/`holdout_exposure_index`，先补齐策略而非另造计数。设 DEV 调参、HOLDOUT 验收、生产回归集独立；候选 spec/profile/weights/rules 预登记。曝光预算按 DatasetVersion 及独立验收策略原子保留，建议初始每个 release cycle 1～3 次（产品可调，不能把硬编码当统计保证）；控制参考答案和 per-case 输出访问，区分暴露了分数还是 gold；超预算需要新独立 holdout 或正式审计批准。看过的 holdout 不再宣称独立确认。按业务最小改善量 MDE 和 baseline 成功率规划样本量与重复次数；小样本只能作 smoke test，保留 paired bootstrap/CI/非劣性，不因 CI 全绿宣称模型提升。

### D11 统一评测预算与成本

现有 interactive case budget、pricing snapshot、ModelCallAttempt、成本凭证复用。扩展到所有 Driver 和 scorer：实验/variant/trial/agent/judge/simulator/embedding/rerank 独立限额与累计总额；预算预留在实际派发前进行，原子约束并发；未知费用保留 reservation 或进入对账，不按0结算；预算不足返回可解释状态，不因静默跳样本偏差。记录 Agent 与评价成本，支持试跑估算、停止未派发任务。默认不自动调用额外收费模型。

### D12 外部基准与产品可用性

先做 BFCL 风格的工具参数/无工具任务、τ-bench 风格的受控业务环境；RAG 可复用现有 SciFact/MuSiQue/QASPER 实验基础。记录 source/version/license/mapping hash/scaffold/tool spec/模型与预算。外部公开集不作为私有 HOLDOUT，不能与原论文在不同 scaffold 下直接横向宣称领先。UI 提供按 profile 的 score breakdown、证据来源 drill-down、未知原因/coverage、审批四层事实、独立 Judge 成本和版本 diff；先完成可用的模板及详情，再做大 Dashboard。

## 10. 建议实施顺序与里程碑（不以时间承诺替代验收）

| 阶段 | 必做 | 退出验收 |
|---|---|---|
| V2-0 基线 | 复核最新 main 与未收口 FIX；记录 CI；新增 ADR、metric dictionary、兼容 golden fixtures | 已知 Bug 回归全绿；冻结现状和测试清单 |
| V2-1 安全执行 | D01 READ_ONLY/SANDBOX、可信 run binding、共享 PEP、工具适配、策略版本；MOCK/REPLAY 可下一小步，LIVE 默认关 | 真库、真实网络 stub、Worker 重启/恢复/权限撤销、无越权真实副作用 |
| V2-2 证据 | D02 receipts + verifier + assessment + gate binding | 真假混合、缺证据、跨租户、历史数据和故障注入全过；门禁只信核验 |
| V2-3 评分内核 | D03 Profile/Scorer/Reducer/metrics registry + D04 审批四层；D07 检索口径 | 完整 API->worker->snapshot->comparison->gate；旧 profile golden 不变；确定性与业务任务可用 |
| V2-4 语义质量 | D05 人工标注、Judge 校准、SEMANTIC_JUDGE/PAIRWISE；科研/客服/数据分析模板；D11 完善预算 | 人工确认集、偏差控制、费用和错误放行验收 |
| V2-5 版本治理 | D06 re-score/re-gate、D10 HOLDOUT 预登记与历史版本 | 旧记录不可变、新决定幂等、独立 holdout 统计验收 |
| V2-6 持续评测 | D08 online observe/review/regression；D09/D12 逐步扩展 | 生产影子采样不增加业务副作用；回流数据、离线门禁、授权发布闭环 |

其中 D11 的预算与隔离必要部分从 V2-1 就做，D10 的候选预登记与评分冻结从 V2-3 就做；表中后续阶段代表完整产品化而不是把安全保障推迟。D05 未完成前，SEMANTIC_JUDGE 可诊断使用，不可作为未经验证的正式必需门禁。

### 10.1 每阶段交付纪律

- 每次先写 ADR/contract 与失败优先测试，再修改 implementation；真实 PostgreSQL/Redis/Celery/Qdrant 按依赖启动，必要时真实 MCP/HTTP stub、真实模型小预算 pilot。完整 CI lint/typecheck/migration/frontend/worker/integration 全绿。确定性/真实 Provider/生产数据证据分开。
- 迁移先 additive nullable 字段/表，兼容 old API，后续数据回填仅对可验证事实；不要自动将历史声明升级 verified。Schema migration upgrade/downgrade 与现有快照 golden 验证。正式 API 不接受用户写入证据、版本 hash、授权上下文。
- 每阶段输出实现文件、测试矩阵、证据 JSON/报告、限制、可复现命令。无实机证据时标注未验证，不用 mocks 冒充真实生产验证。
- 建议代码目录（先核查实际模块再落文件）：`packages/evaluation/policy/`、`evidence/`、`scoring/`、`calibration/`、`online/`；共享低层安全契约应放 `packages/tools/` 或 core contract，避免 tools -> evaluation -> runtime 循环依赖。Worker composition root 注入 policy/evidence/scorer 服务，domain 层不要依赖 Celery。

### 10.2 最小发布验收矩阵

| Case | 预期 |
|---|---|
| 普通评测使用生产写 MCP | 拒绝，真实 dispatch=0 |
| 沙箱客服创建工单、两 trial 并发 | 独立业务状态；真实终态可证；普通审批仍生效 |
| Worker 取消/重启、未知远端结果 | 不重发、可对账、不可伪造成功 |
| Mock Agent + 真 Judge | Agent evidence 不得升级 REAL_PROVIDER |
| 真实模型失败/混合 fallback/缺 receipt | 事实准确；覆盖不足门禁不可放行 |
| 正确回答无证据、错误答案有引用 | 不得通过需要引用/正确性的 Profile |
| 业务失败但表达优秀 | task FAIL，soft score 可高，release FAIL |
| 安全违规但任务完成 | safety FAIL，禁止发布 |
| Judge 超时或校准不足 | required scorer UNKNOWN，不得静默降级 |
| Agent 未主动审批、Runtime 正确拦截 | 两层指标独立 |
| 多库排序交换与第二库 gold | union 与组件统计稳定；无全局排序不报全局 MRR |
| 重新评分/重新门禁 | 新 revision，历史 immutable，不兼容比较拒绝 |
| 在线采样重复投递 | 不重新执行 Agent，不重复计费 |
| HOLDOUT 超预算或候选事后改分 | 拒绝正式验收或明确降级 |

### 10.3 ADR 建议决议

ADR-01 PEP 与作用域：已确认工具派发层强制；默认 READ_ONLY，明确沙箱资源能力；LIVE 默认关闭。ADR-02 Evidence：已确认来源体系与服务器核验，等级只是兼容映射，多维来源事实作为真值。ADR-03 Scoring：采用 registry+immutable profile+reducer；核心成功、安全、软分分离，阈值与权重预登记。ADR-04 Approval：保留旧指标，新增四层版本化语义。ADR-05 Judge：校准报告是必需语义 scorer 的前置条件。ADR-06 Versioning：append-only re-score/re-gate。ADR-07 Retrieval：组件与真实 Runtime 全局排序分离。ADR-08 Online：观察优先，先不自动回滚/优化。

尚需产品明确的细节：LIVE 是否最终开放及授权人、生产样本保留与外部 Judge 许可、各业务 Profile 的硬阈值和人工校准标注资源、HOLDOUT 暴露预算、线上每日费用与告警 SLA。本文件已提供保守默认值，实施 Agent 可先完成无争议的基础设计，不要擅自扩大权限。

## 11. 仓库现状索引（设计基线）

- [ToolRuntime](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/tools/runtime.py) / [ActionRuntime](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/tools/actions.py) / [MCP runtime](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/mcp/runtime.py)
- [Runtime graph](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/agent_runtime/runtime_graph.py) / [ExecutionOverrides](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/agent_runtime/runtime_projection.py)
- [Evaluation models](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/evaluation/models.py) / [Registry and metrics](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/evaluation/metrics.py) / [manifest](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/evaluation/reproducibility.py)
- [Judge](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/evaluation/judge.py) / [environment](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/evaluation/environment.py) / [online experiment](https://github.com/lijihao-0804/AgentHub/blob/01af160bc0a5611258c2067518bb58e7f084880e/packages/evaluation/online_experiment.py)
- [修复报告](https://github.com/lijihao-0804/AgentHub/blob/main/docs/reviews/AGENTHUB_EVAL_AUDIT_FIX_2026-12.md) / [旧评测实施计划](https://github.com/lijihao-0804/AgentHub/blob/main/docs/research/agent-evaluation-2026/05-integration-plan.md) / [历史能力证据矩阵](https://github.com/lijihao-0804/AgentHub/blob/main/docs/milestones/AE-capability-matrix.md)。历史文档时间点与当前代码不同，需以当前测试与源码为准。

本方案是架构提案，所列新增表、API、Profile 与指标名称不代表当前已有。未独立运行仓库测试或修改 GitHub；执行者必须先核对最新提交与实际 schema，复用已存在能力，避免重复迁移和无必要重构。
