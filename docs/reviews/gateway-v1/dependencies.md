# G9 · 模型网关依赖与迁移边界

第一阶段独立静态审查，基线 `codex/model-gateway-v1` @ `6f9725ca6645480ab44b069b75bf6c8441319d8a`。路径均相对仓库根，行号指此基线。只查版本声明、设计、受管程序代码及测试入口，未读取题集、配置值、凭据、用户数据或运行回执。没有启动服务、执行评测或发出模型请求。下文的生产路径指代码可装配路径，现场开关、流量和账单未知。

**结论**　主生成链已由 AgentHub 管理重试、回退和物理尝试。LiteLLM 承担协议转换、流解析及部分估价。替换 SDK 影响启动、传输、预算投影和实验客户端。即使主链替换成功，Onyx 选段、语音文本生成及部分研究脚本仍能独立出网。建议将“主链兼容”“生产出口覆盖”“实验可比性”分别验收。

## 一、现状分层图

箭头表示运行调用，虚线表示条件启用或注入。SQL 实现继承网关服务。合同位于 `packages/model_gateway/contracts.py:319–443`，适配器协议位于 `gateway.py:86`。

```mermaid
flowchart TD
  A[API / Coach / Worker] --> R[AgentRun 图、摘要、研究子任务]
  A --> K[知识问答、证据选择、Wiki、记忆]
  E[正式评测 Worker] --> R
  E --> J[Judge、模拟器、归因、校准]
  R --> P[冻结计划 generate_resolved / stream_resolved]
  K --> P
  J --> P
  P --> G[SqlAlchemyModelGateway / ModelGatewayService]
  H[控制面 health、按 profile 调用] --> G
  C[configured_route 内存仓库] --> G
  G --> D[ModelProviderAdapter]
  D --> L[LiteLLMProviderAdapter]
  L --> S[litellm.acompletion]
  L -.注入受控 client.-> T[DeepSeek AsyncHTTPHandler / AsyncOpenAI]
  S --> T
  T --> X[GuardedProviderTransport / 固定地址与对端核验]
  X --> O[供应商]
  E -.可选检索.-> Y[Onyx 选段 / API 向量与重排]
  R -.可选检索.-> Y
  Y --> O
  V[语音 AuthorizedProvider] --> W[独立文本 HTTP 与音频 WS]
  W --> O
  B[研究与探针] -.部分直调.-> L
  B -.部分自有 HTTP.-> O
```

## 二、依赖和替换时容易遗漏的连接

| 位置 | 基线事实 | 迁移约束 |
| --- | --- | --- |
| `pyproject.toml:14,18`、`uv.lock:746,787,1154,1338,2263` | 直接声明 `litellm>=1.60,<2`、`httpx>=0.28,<1`。锁定 LiteLLM 1.101.0、OpenAI 2.54.0、httpx 0.28.1、httpcore 1.0.9、tiktoken 0.14.0。LiteLLM 引入 openai、tiktoken、tokenizers 等 | 仓库直接 import openai、httpcore，当前依赖传递安装。替换后显式声明仍需的包，在全新锁环境验证，不能根据现有虚拟环境判定依赖已解耦 |
| `packages/model_gateway/gateway.py:1137–1156`、`configured_route.py:183–235` | SQL 和内存两种装配均默认创建 LiteLLM 适配器。控制面 `packages/control_plane/product_control_plane.py:48,251` 与内存路由各有 provider 白名单 | 收口默认工厂，保持 deepseek、openai、openai-compatible 三种身份和已发布快照，保留测试注入点 |
| `packages/model_gateway/adapters/litellm/adapter.py:69–137,167–292,359–513,584–939` | 模型前缀、消息与工具、缓存断点、阿里云指定端点和型号的思考配置、流 usage、错误、工具片段及终止校验均在此。估价还调用 `litellm.cost_per_token` | 逐项固定线上协议投影。保留未知 usage / cost，区分供应商用量、估价和实验冻结价格 |
| 同目录 `provider_http.py:42–79,355–415` | DeepSeek 覆写 LiteLLM 内部 HTTP handler，另一支注入 OpenAI 异步客户端。受控 transport 单次派发、禁环境代理和跳转，客户端重试关闭 | 先把安全传输与 SDK 构造分开。替换不能重建默认客户端、丢失地址核验、连接池隔离或响应钩子 |
| `apps/api/app.py:58–78`、`apps/worker/runtime.py:192`、同目录适配器 `warmup.py:12–33` | 非测试专用 Coach 启动预热要求本地价格表，导入 SDK 内部模块。API、Worker 还依赖适配器目录下的关池接口 | 同时验证专用和普通进程冷启动、离线导入与退出。专用预热不能证明其他入口离线 |
| `packages/evaluation/case_budget_config.py:24,146`、`benchmarks/public_rag/consumer_replay.py:32` | 前者复用实际请求的 `openai_compatible_model_input` 计算预算输入，后者依赖私有 `_message_payload` | 提取无 SDK 的版本化序列化函数。投影变化须重新验证预算上界及回放可比性 |

## 三、生产与评测调用清单

| 场景 | 调用证据及边界 |
| --- | --- |
| Run、Coach | `apps/agent_run_composition.py:49`、`apps/api/coach_runtime.py:53–67` 处理配额装配，`packages/agent_runtime/runtime_service.py:189` 创建 SQL 网关。`runtime_graph_inference.py:605,644,1173,1380` 覆盖准备、非流、上下文预算和流。配额与尝试预算依装配生效，不能从类名推定已开启 |
| 摘要、研究子任务 | `packages/agent_runtime/summary_worker.py:354` 走准备后的网关。`research_runtime.py:235,348–359` 的 adapter.complete 是网关内部的计量包装，按物理尝试预留。依赖具体服务类型、浅复制、替换 adapter 和私有 `_ambiguous`，改工厂需保留这条计量链 |
| 其他生成 | `apps/api/knowledge_dependencies.py:160–179`、`packages/agent_runtime/runtime_graph_reads.py:60` 装配生成器。`packages/knowledge/{citation_qa,evidence_set,evidence_set_retriever}.py`、`packages/wiki/{answer,compiler,conflict_review}.py` 走 resolved。`apps/worker/tasks/{memories,wiki}.py` 各自准备 SQL 网关 |
| 控制面探活 | `packages/control_plane/product_control_plane.py:601` → `gateway.py:963–996`。带配额或尝试预算时单 profile ping，否则 adapter.health 最终调用 complete。探活可能计费，离线验收必须替身化 |
| 正式实验 | `apps/worker/tasks/evaluation.py:120–166,268–285,379–399` 的被测 Run、裁判和辅助角色共用生产网关构造入口。裁判另包 `judge_billing.meter_gateway`。校准见 `judge_calibration.py:112–120`。模拟、归因、交互评估见 `packages/evaluation/{dynamic_simulator,dual_control_simulator,failure_attribution,interactive_layer2,prefix_driver}.py` |
| 裁判差异 | `packages/evaluation/judge.py:482–550` 含冻结计划与 profile 两种入口。`model_config.py:291–308` 可在空回答后改非思考模式再发一次。应用层再次生成与网关内部重试要分别记账，不能按一个评分只计一次请求 |
| 本地路由与包装客户端 | `scripts/model_route.py:229–294` 可用 SQL 或内存网关。`benchmarks/public_rag/{answer_path_live,entity_delivery_live,reader_continuation,reader_isolation}.py` 使用 build_gateway。内存配置无法证明数据库租户隔离或发布绑定。`benchmarks/evaluation/live_pilot.py:162–172,477`、`experiments/support_refund_rag/runtime_trial.py:662,844` 及 `benchmarks/public_rag/{paper_qa_live,paragraph_qa_live}.py` 中的 acompletion 有注入包装，不能仅靠字符串判定绕行 |
| 特殊实验传输 | `benchmarks/evaluation/experiments/customer_quality_20261105/provider.py:81–101` 通过注入的受控 OpenAI 客户端直接 POST，runner.py:349,595 装配 SQL 网关。可经过网关而跳过 LiteLLM 默认转换。移除注入参数会破坏实验计量 |

## 四、网关外出口与处置优先级

1. **P0，生产可选文本生成。** `apps/agent_run_composition.py:169` 与 `apps/worker/tasks/evaluation.py:285` 均能装配 `packages/knowledge/composition.py:230` 的 Onyx 选择器。`adapters/onyx_selection.py:375–388` 直接向 chat/completions 发 HTTP，默认分支自行构造 AsyncClient。主 Run 成功计量不能证明选段请求已计入、经过 ContextBudgetPolicy 或沿用相同出网限制。优先纳入受控生成合同，明确选段失败、超时和预算耗尽的降级行为。未配置时保持零发送。
2. **P0，语音独立文本出口。** `apps/api/voice_service.py:48–69,168–171` → `packages/voice/runtime.py:269,334,453`、`duplex.py:50` → `provider.py:292,560`。分类、专家等文本走独立 HTTP，识别与合成使用实时 WS。已有独立授权、限额及连接管理。先核对文本尝试、撤销与用量，再决定共享哪些策略。保留双工取消、首声和音频生命周期，禁止为了兼容文本回退而重播音频。
3. **P1，非聊天推理。** `packages/knowledge/composition.py` 可选本地模型或 `adapters/api_embeddings.py:133`、`api_reranker.py:86` 的同步 HTTP。单独维护批量向量、排序、超时、目标校验与成本合同，保持知识快照和索引兼容。不要按聊天 token 计费。
4. **P1，实验直调。** `benchmarks/public_rag/probe_model.py:66,74` 和 `benchmarks/evaluation/m5_cache_online_experiment.py:437` 直调适配器，跳过网关编排。另有 `benchmarks/public_rag/{consumer_answer_client,contextual_prefix,query_decompose,generation_merged_arm,generation_structured_arm,generation_refusal_exam}.py`、`benchmarks/retrieval/table_header_answers.py`、`benchmarks/voice_lab/provider.py`、`scripts/ae_live_judge_probe.py` 自有 HTTP。区分受控 transport、独立云端与显式本地探针，标注用途，禁止把这些通过结果当作生产网关验收。

## 五、建议迁移顺序和放行证据

| 顺序 | 兼容边界 | 离线验收建议 |
| --- | --- | --- |
| 1. 固定合同 | 保留 `ModelRequest/ModelResponse/ModelStreamEvent`、错误码、发布时能力检查、冻结 profile 链及 egress。按 `plan/plan.md` §12–13 和仓库规则 7–8、15、20–21、25–28 执行 | 同一合成请求分别通过旧、新适配器，比较实际请求体、工具 schema、结构化输出、缓存、思考参数、错误分类、usage。变更当前 profile 后重放已冻结计划，目标漂移应拒绝。验证日志和 trace 不含正文或凭据 |
| 2. 替换传输与 SDK | 网关独占传输重试和回退。每次物理 HTTP 派发与预留、结算可关联 | 两条 provider 分支都用假传输计数。覆盖代理环境、跳转、地址变更、连接复用、超时、429、取消和疑似已派发。按预算策略核对 UNKNOWN_OUTCOME 与阻断，检查拒绝路径零派发、无重复扣款 |
| 3. 验证流和工具 | `gateway.py:690–704,716–767` 将 MESSAGE_DELTA 与 TOOL_CALL_DELTA 都视为可见。SDK 自动合成终止不能替代真实终止证据 | 注入首段前失败、首字后失败、仅工具片段后失败、裸 EOF、正文含 [DONE]、碎片化工具参数、互相冲突的调用 ID、最终 usage 缺失。首段前仅在策略允许时切换，首段后零回退，截断不提交假终稿、不执行半条工具 |
| 4. 补齐装配和计量 | 独立核对控制面、专用 Coach、Worker、研究、知识、语音和实验。保留 `prepare_resolved` 结束数据库会话后执行的能力 | 用合成上下文逐入口核对逻辑调用、物理派发、预留、结算、未知、回退和工具次数。比较裁判二次生成与被测 Run 的费用归属，确认正式实验版本绑定不漂移。无需读取或消耗留出集 |
| 5. 清理依赖 | 主链替换与全仓移除 LiteLLM 分开交付。保留旧实验时隔离其依赖及运行说明 | 新建干净依赖环境，在禁网条件下构造 API、专用 Coach、Worker 和内存路由，验证预热与关池。静态检查 SDK import、私有方法、直接 HTTP 和新生成入口，登记例外及责任模块，再决定能否删除主依赖 |

可复用测试入口（本次未运行）位于 `tests/unit/` 的 `test_litellm_adapter.py`、`test_g7_litellm_stream_end.py`、`test_arch_gateway_guards.py`、`test_provider_http_egress.py`、`test_provider_http_pooling.py`、`test_model_gateway_run_budget.py`、`test_r8_gateway_sdk.py`，以及 `tests/integration/` 的 `test_case_budget_gateway.py`、`test_r8_gateway_ledger.py`、`test_review_stream_gateway_pg.py`。后续需按隔离环境选择执行。静态定位无法证明动态注入客户端的真实出网次数、生产成本或时延。
