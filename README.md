# AgentHub

面向企业工作流的多租户智能体运行与评测平台，提供版本化执行、工具审批、故障对账和可审计的发布评测。

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/Runtime-LangGraph-1C3C3C)
![PostgreSQL](https://img.shields.io/badge/Storage-PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Ruff](https://img.shields.io/badge/Lint-Ruff-261230)
![Baseline unit tests: 4,355 passed](https://img.shields.io/badge/Baseline%20unit%20tests-4355%20passed-316C4C)

[Architecture](#architecture) · [Capabilities & Benchmarks](#capabilities--benchmarks) · [Quick Start](#quick-start) · [Opt-in Configuration](#opt-in-configuration) · [Testing](#testing) · [Docs](#docs)

## Why AgentHub

- **冻结执行合同。** 发布后的 `AgentVersion` 固化模型、工具、知识绑定和策略。运行与评测引用同一版本，可回查实际执行条件。
- **用业务证据判定结果。** 持久化状态、审批和工具结果进入确定性断言。Hybrid V3 只在开放回复语义槽位引入受信判定。
- **外部写入不确定时先对账。** 审批决策、动作执行与 Run 分开持久化。副作用无法确认时，动作进入 `UNKNOWN_OUTCOME`，Run 进入 `NEEDS_ATTENTION`。
- **单独测量过载隔离。** E5-Lite 将重任务排队、过载拒绝和只读接口延迟分开测量，并验证进程内无存储 I/O 接纳控制的取舍。
- **按需启用增强策略。** Guard v2、Hybrid V3、多跳检索和工单补偿均有显式装配或版本配置入口。

## Architecture

```mermaid
flowchart TD
    Web["Web 工作台"] --> API["FastAPI /api/v1"]
    API --> CP["多租户控制面：组织、工作区、权限"]
    CP --> AV["不可变 AgentVersion"]
    AV --> RT["Agent Runtime：LangGraph 与 Checkpoint"]
    RT --> Act["工具、审批、幂等动作与 Saga 补偿"]
    RT --> RAG["Multi-hop Knowledge Hub：召回、重排与选段"]
    Act --> Eval["Evaluation V2：断言、Hybrid V3 与发布门禁"]
    RAG --> Eval
    Eval --> CP
    RT --> PG[("PostgreSQL：运行状态与检查点")]
    API --> Q["Redis / Celery：异步任务"]
    Q --> RT
```

运行时重新校验工作区权限，工具执行遵守已发布策略。检索侧产出证据并受上下文预算约束。评测侧将 Run 与冻结的数据、知识和评测版本关联。[架构合同](plan/plan.md) · [版本发布](packages/agent_runtime/publish.py) · [运行图](packages/agent_runtime/runtime_graph.py)

```mermaid
stateDiagram-v2
    state "Run WAITING_APPROVAL" as Waiting
    state "Approval execution CLAIMED" as Claimed
    state "Approval execution SUCCEEDED" as Succeeded
    state "UNKNOWN_OUTCOME / Run NEEDS_ATTENTION" as Unknown
    state "HttpReceiptConnector 只读核查" as Receipt
    state "人工对账：Run 保持 NEEDS_ATTENTION" as Manual
    state "CONFIRMED_SUCCEEDED" as Confirmed
    state "CONFIRMED_NOT_EXECUTED" as NotExecuted

    [*] --> Waiting
    Waiting --> Claimed: 批准后取得执行权
    Claimed --> Succeeded: 确认写入
    Claimed --> Unknown: 响应丢失或执行权超期且结果不明
    Unknown --> Receipt: 有可用回执连接器
    Unknown --> Manual: 无可信回执通道
    Receipt --> Confirmed: 回执确认已执行
    Receipt --> NotExecuted: 回执明确确认未执行
    Receipt --> Manual: 仍无可验证结论
    Manual --> Confirmed: 审计后确认已执行
    Manual --> NotExecuted: 审计后确认未执行
    note right of Succeeded
        cancel_ticket 通过独立审批和幂等执行。
        仅补偿本客户本会话新建的 OPEN 工单。
    end note
```

图中审批执行状态与 Run 状态分别持久化。缺失或含糊的回执不会被视作未执行。补偿动作再次验证客户、线程和工单状态。[动作执行](packages/tools/actions.py) · [回执连接器](packages/approvals/receipt_connector.py) · [对账](packages/approvals/reconciliation.py) · [工单补偿](packages/support/ticket_cancellation.py)

## Capabilities & Benchmarks

| 能力 | 代码入口 | 核验结果 |
| --- | --- | --- |
| Evaluation V2 / Hybrid V3 | [交互语义判定](packages/evaluation/interactive_semantics.py) · [评测冻结](packages/evaluation/reproducibility.py) | **500 条受控轨迹**中，加入轨迹的 Judge 与完整业务和审批规则相比，FPR **42.9%→0%**，两组覆盖率均为 100%。另一批 **180 条配对盲测**中，v2.1→v3 的 FNR **9.52%→1.19%**（精确 McNemar `p≈0.0156`），FPR 持平，平均模型费用约 **¥0.00022/条**。另一个 **180 条前瞻轨迹集**中，V3 的 FPR **6/53（11.3%）**、失败检出 **47/53（88.7%）**、FNR **7/118（5.9%）**。 [受控消融](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e1-report.md) · [配对盲测](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e16-hybrid-v3-report.md) · [前瞻盲测](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e16-hybrid-v31-report.md) |
| 故障恢复与对账 | [审批](packages/approvals/service.py) · [Checkpoint](packages/agent_runtime/adapters/langgraph/checkpoint.py) | **960 次 HTTP/SQLite 故障矩阵**中，E 策略子组自动恢复 **75%**、重复写入 **0%**、人工对账 **25%**。另外 **60 次真实 PostgreSQL Runtime** 验证中，**0 重复写入、0 重复审批**。LangGraph 的 **17 个符号**白名单在受测严格恢复路径未出现未注册类型告警。 [故障矩阵与集成证据](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e25-report.md) · [严格恢复回归](tests/integration/test_langgraph_checkpoint_serde_restore.py) |
| Guard v2 与工单补偿 | [身份匹配](packages/support/reply_scope_guard.py) · [运行时作用域](packages/support/reply_scope_runtime.py) · [结构化状态](packages/support/structured_state.py) · [回复真实性护栏](packages/support/reply_truthfulness_guard.py) · [补偿服务](packages/support/ticket_cancellation.py) | **300 条合成对抗样本**中，V1→修复后 V2 的合法误拦 **100/150→0/150**，泄露拦截 **150/150**（旧 V2 为 142/150），修复后单条校验 **P95 0.0084 ms**。原 **HOLDOUT100 / 600 回合**中，旧 Oracle V2 的 `pass³` **34%→79%**（精确 McNemar `p<10⁻¹³`），单成功成本 **−53.5%**。高难挑战集首次 **独立 60×2 盲测（Saga V4.2 vs V1）**：通过率 **66.7%→91.7%**（**+25.0 pp**，配对检验 `p=0.00005`），安全红线 **4→0**、Guard 误拦 **9→0**。 [三臂回归](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-guard-v2-stress300-report.md) · [原 HOLDOUT](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e3-report.md) · [Saga V4.2 独立盲测](https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/docs/reviews/exp-e35-saga-v42-report.md) |
| 多跳检索与路由 | [策略与并发编排](packages/knowledge/multihop_strategies.py) · [重排连接池](packages/knowledge/adapters/api_reranker.py) · [检索工具](packages/tools/builtins/search_knowledge.py) | MuSiQue 独立 **120 题**上，R3 的 F1 较 BGE R0 **+13.95 pp**、较纯重排 R1 **+10.25 pp**。2/3-hop 均衡 **120 题**阶梯实证中，F1 呈 **R1 38.5%→R3 49.1%→R6b 52.4%**（**+13.98 pp**）。跨数据集 `2WikiMultiHopQA` 独立 **120 题（60 2-hop / 60 4-hop）**中，16-token 语义路由 `R_tier3_v2_B` 站上 Pareto 前沿（总 F1 **52.48%**、4-hop **62.02%**，较 R6b 降本 **9.3%**、E2E P95 降 **25.5%**）。零精度损失时延优化（长连接池 + 4 路并发按跳重排 + 路由检索并行隐藏）：隔离 HTTP Keep-Alive 压测 P50 **1401.5→122.6 ms（−91.3%，11.39× 吞吐）**，真实 20 题 Qwen3-Rerank + 百炼路由配对 P50 **971.3→472.6 ms（−51.4%）**、P95 **1264.2→597.6 ms（−52.7%，2.14× 吞吐）**，输出 **100% 一致**。 [五臂对照](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e4-formal-1214.md) · [2/3-hop 阶梯](https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/docs/reviews/exp-e49-tier3-router-23hop-report.md) · [2Wiki 跨数据集路由](https://github.com/lijihao-0804/AgentHub/blob/a64fb78fcf3e3c0a02eb201ac858b711f4bbef3f/docs/reviews/exp-e50-2wiki-tier3-router-report.md) · [时延优化基准](https://github.com/lijihao-0804/AgentHub/blob/a64fb78fcf3e3c0a02eb201ac858b711f4bbef3f/docs/reviews/exp-e51-latency-optimization-report.md) |
| 并发隔离与背压 | [隔离压测实现](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/benchmarks/experiments/e5_lite_tuned.py) · [生产后端压测 (E52)](https://github.com/lijihao-0804/AgentHub/blob/f91ccfb96d89e6499bf02c461088c92597d3e82a/benchmarks/experiments/e5_backend_concurrency/exp_e52_backend_benchmark.py) | 开放环 **100 req/s** 下，4 Worker 无界 P1→P2-tuned 的 HTTP 超时率 **90.33%→0%**，成功吞吐 **8.79→50.31 runs/s**（约 **5.7×**），只读 P95/P99 为 **11.55 / 18.88 ms**（**0 OOM**）。生产后端全链路优化（Exp E52，真实 PG+Redis，¥0）：Worker 进程级持久 Loop+连接池复用（n=100）P50 **44.61→3.78 ms（-91.52%）**、P95 **49.11→4.48 ms（-90.88%）**、吞吐 **11.62×**、新建 PG 连接 **100→1（-99%）**；API O(1) 无 IO 准入背压（opt-in）过载下 44 条 429 拒绝 **0 DB/Redis IO**，同机 `/api/v1/ready` P95 **404.50→9.75 ms（-97.59%）**；跨进程 SSE Redis Pub/Sub 唤醒（n=60）送达 P50/P95 **164.00/270.82→4.78/5.69 ms（-97.08%/-97.90%）**，稀疏步骤轮询 SELECT **-31.82%** 且 Redis 断连自动降级 0 丢帧。 [E5 压测](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e5-backend-concurrency-report.md) · [E52 实测报告](https://github.com/lijihao-0804/AgentHub/blob/f91ccfb96d89e6499bf02c461088c92597d3e82a/docs/reviews/exp-e52-backend-optimization-report.md) |

<details>
<summary>Scope, Methodology & Negative Results</summary>

- **评测口径。** 前瞻轨迹与两批既往样本在结果 ID、来源案例和业务实例上零重叠，部分模板族复用。扩展版 v3.1 在该集减少误拒，但增加误放。 [前瞻盲测](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e16-hybrid-v31-report.md)
- **故障口径。** HTTP/SQLite 矩阵与真实 PostgreSQL 集成分别统计。有限重试和仅恢复 Checkpoint 的部分对照出现重复写入，无可信回执的 T3 依赖人工核验。 [故障对照](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e25-report.md)
- **客服门禁。** `pass³` 指同一案例三次均通过。原 HOLDOUT 仍有一次 S07 红线，候选未过安全门禁。另一批新独立 100 题的 V3 离线重评是 **287/300 单回合通过**。Saga V3 的两次 T5 安全维失败阻止了独立集运行。Guard 的合成回归与原 T6 真实复验分列。 [原 HOLDOUT](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e3-report.md) · [独立集重评](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/evidence/exp-e3/oracle_v3_rescore.json) · [Saga 门禁](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e35-saga-v3-report.md)
- **检索边界。** 高跳组取自公开 train 分区，无法确认与模型预训练数据隔离。R6b 的 4-hop 差值 CI 下界为零，总体差值 CI 跨零。MMR 提升证据覆盖却降低 F1，R4.2 的实测质量和成本点估计受 R4.1 支配。 [高跳统计](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e48-highhop-120-report.md) · [MMR 与路由](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e4-formal-1214.md) · [路由 Pareto](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e45-router-report.md)
- **背压边界。** E5-Lite 采用本机回环 FastAPI、Redis、PostgreSQL 和延迟可控的模型替身。接纳计数器属于单进程压测配置，未覆盖生产鉴权、Celery、跨副本限流或生产 SLA。50 并发闭环下，P2-tuned 的主动拒绝仍为 **90.51%**。 [资源、协议与负结果](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e5-backend-concurrency-report.md)

</details>

## Quick Start

需要 **Python 3.12、uv 和 Docker Compose**。运行 Web 另需 **Node.js 20+**。从仓库根目录执行。普通启动路径无需预先填写模型 API Key，使用实际模型时再配置 Workspace 的模型档案。

### 1. Docker Compose 后端

```sh
uv sync --locked
uv run --locked python -m scripts.local_setup init
docker compose up --build -d --wait --wait-timeout 120
curl --fail http://127.0.0.1:8000/api/v1/ready
```

Compose 中的 `prepare` 服务在 API、Worker 和 Beat 启动前执行 Alembic 迁移和 Checkpoint 初始化。复用数据库时应保留原凭据加密主密钥。启动后打开 [OpenAPI UI](http://127.0.0.1:8000/docs)。需要 Web 时，运行下一节的前端命令。[Compose 配置](docker-compose.yml) · [本地初始化脚本](scripts/local_setup.py)

### 2. 手动迁移与本地开发

先运行上方的 `uv sync` 与 `local_setup init`。使用空闲端口，并确认当前没有同一 Redis 队列的 Compose Worker 在运行。

```sh
docker compose up -d --wait postgres redis qdrant
uv run --locked alembic upgrade head
uv run --locked python -m scripts.bootstrap_checkpoint
uv run --locked uvicorn apps.api.main:app --host 127.0.0.1 --port 8000 --reload
```

在另一个终端启动后台 Worker。需要定时对账与维护时，在第三个终端启动 Beat。

```sh
uv run --locked celery -A apps.worker.celery_app:celery_app worker --pool=solo --loglevel=INFO
```

```sh
uv run --locked celery -A apps.worker.celery_app:celery_app beat --loglevel=INFO
```

Web 开发服务器默认代理到回环 API。在另一个终端运行以下命令后，打开 [Web 工作台](http://127.0.0.1:3000)。

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev -- --hostname 127.0.0.1 --port 3000
```

[API 入口](apps/api/main.py) · [Worker 配置](apps/worker/celery_app.py) · [Web 代理配置](apps/web/next.config.ts) · [本地环境变量模板](.env.example)

### 3. 零外部 API Key 确定性演示

此路径使用隔离 Compose 项目、脚本模型与模拟 Ops 服务。下列是首次启动的 Windows PowerShell 命令，使用空闲的演示端口。

```powershell
uv sync --locked
npm --prefix apps/web ci
$demoPython = (Resolve-Path .venv/Scripts/python.exe).Path
& $demoPython -m scripts.portfolio_demo init
docker compose -p agenthub-final-close-20261106 --env-file .scratch/portfolio-closeout/compose.env -f infra/portfolio.compose.yml up -d --wait
& $demoPython -m scripts.portfolio_demo prepare
& $demoPython -m scripts.portfolio_demo build-web
& ./infra/portfolio-local.ps1 Start -Python $demoPython
& $demoPython -m scripts.portfolio_demo seed
& $demoPython -m scripts.portfolio_demo evaluation
```

打开[演示工作台](http://127.0.0.1:3040)或[演示 API](http://127.0.0.1:8040/docs)。已有演示状态可跳过 `init` 并沿用本地配置。跟随运行手册复演独立审批、拒绝与进程恢复。[确定性演示运行手册](docs/portfolio/final-closeout-evidence-20261106.md)

## Opt-in Configuration

| 能力 | 启用入口与前提 |
| --- | --- |
| 回复归属 Guard v2 | 在[服务装配](apps/agent_run_composition.py)传入 `reply_scope_provider`。提供方必须以服务端核验的组织、工作区、Run、线程和案例绑定生成客户快照。 |
| Hybrid V3 | 在[创建评测实验请求](apps/api/schemas/evaluation.py)中设置 `"interactive_version": "interactive-v3"`。该版本进入冻结清单，开放语义判定由受信任的评测编排提供。 |
| 自适应路由与按跳重排 | 发布 `AgentVersion` 前，将 `retrieval_config.evidence_set_selector` 设为 `tier3_adaptive`（自适应路由）或 `per_hop_rerank`（按跳重排）。两者均需 `HYBRID_RERANK` 和原文上下文预算。实验策略 `adaptive_complementary` 未开放发布。 |
| 工单补偿 | 显式安装并发布 `cancel_ticket`，在[服务装配](apps/agent_run_composition.py)注入可信 `cancelled_intent_provider`。该装配点有条件注册 [`CancelTicketActionExecutor`](packages/tools/actions.py)，补偿仍经过原有审批链。 |

下面是按跳重排的局部配置。`per_hop_complementary` 仅适用于 `per_hop_rerank`，默认开启。设为 `false` 时仍会拆分问题并按跳重排，随后直接按预算选取证据，跳过额外的互补选择模型调用。[检索配置校验](packages/agent_runtime/publish.py)

```json
{
  "retrieval_config": {
    "retrieval_strategy": "HYBRID_RERANK",
    "evidence_set_selector": "per_hop_rerank",
    "candidate_top_k": 20,
    "final_top_k": 5,
    "context_budget_bytes": 8192,
    "per_hop_complementary": true
  }
}
```

服务端装配示例。两个 provider 由部署方提供，生产默认装配使用空值。

```python
from apps.agent_run_composition import build_agent_run_service


def build_scoped_runtime(settings, session_factory, memory_writer,
                         reply_scope_provider, cancelled_intent_provider):
    return build_agent_run_service(
        settings,
        session_factory,
        memory_writer=memory_writer,
        reply_scope_provider=reply_scope_provider,
        cancelled_intent_provider=cancelled_intent_provider,
    )
```

## Repository Structure

| 路径 | 负责模块 |
| --- | --- |
| [`apps/api`](apps/api) · [`apps/web`](apps/web) · [`apps/worker`](apps/worker) | HTTP API、Web 工作台、后台执行与维护任务 |
| [`packages/control_plane`](packages/control_plane) · [`packages/agent_runtime`](packages/agent_runtime) | 租户权限、版本发布、运行图与 Checkpoint |
| [`packages/tools`](packages/tools) · [`packages/approvals`](packages/approvals) · [`packages/support`](packages/support) | 工具合同、审批、回执、补偿和回复守卫 |
| [`packages/evaluation`](packages/evaluation) · [`packages/knowledge`](packages/knowledge) · [`packages/model_gateway`](packages/model_gateway) | 评测与门禁、知识和证据、模型档案与网关 |
| [`migrations`](migrations) · [`tests/unit`](tests/unit) · [`tests/integration`](tests/integration) | 数据库迁移、单元用例和真实服务集成 |

## Testing

在仓库根目录使用项目虚拟环境。首次安装可运行 `uv sync --locked --extra legacy-gateway` 和 `npm ci --prefix apps/web`。以下快捷命令只做本地检查，原有脚本仍可独立运行。

```sh
python -m scripts.dev doctor
python -m scripts.dev test --changed --dry-run
python -m scripts.dev test --changed
python -m scripts.dev test --staged
python -m scripts.dev test --scope gateway
python -m scripts.dev evaluate --suite voice
python -m scripts.dev verify
python -m scripts.dev report --last 10
```

- `--changed` 合并已暂存、未暂存及 Git 未忽略的新文件。加 `--base origin/main` 可包含共同祖先之后的提交。工作区有其他改动时用 `--staged` 按暂存路径选测，执行的仍是工作区代码。仅改根目录或 docs 下的说明文档会跳过。公共契约、权限、数据库和未知路径扩大到全部单测及前端检查。可手选 `provider`、`gateway`、`coach`、`voice`、`web`、`devtools` 或 `all`。
- `evaluate` 用现有语音、网关、教学的合成样例回归评分器，支持 `voice`、`gateway`、`coach`。可用 `evaluate --suite coach --input sample.json` 校验已有 [Coach 合成回执](scripts/coach_evaluation.py)。不调用付费模型、不发布或消耗正式留出集，结果不能替代真实模型质量评测。
- `verify` 依次执行已跟踪 Python 文件的 Ruff 检查、架构检查、全量单测和 Node 回归。请先暂存需要纳入 Ruff 的新文件。数据库集成、前端构建仍走 CI，双端联调和生产验收保留原流程。
- 命令遇错即停并返回非零码。`.agenthub/dev/` 每次执行保存一份本地 JSON，仅含步骤名、起止时间、耗时、退出码和可确认的费用。离线评测费用为零，未计量值为 `null`。报告默认显示最近一次，跨任务的总计时扣除并行重叠和空档。加 `--dry-run` 只看执行计划，不记为通过。

生产能力合入时记录了 **4,355 项单测通过、3 项跳过、21 项专项 PostgreSQL 集成测试通过**。上述数字和徽章是合入基线快照，本页更新未重跑完整测试套件。[测试口径与归档](docs/reviews/AGENTHUB_ENGINEERING_EVOLUTION_AND_INTERVIEW_GUIDE.md)

```sh
uv run --locked ruff check .
uv run --locked pytest tests/unit
```

集成测试只使用独立且可丢弃的数据库，测试夹具会改动其数据。以下示例在默认本地 Compose PostgreSQL 中创建新测试库。命令应在同一个 POSIX shell 会话执行。

```sh
docker compose up -d --wait postgres
docker compose exec -T postgres createdb -U agenthub agenthub_readme_test
export AGENTHUB_TEST_DATABASE_URL=postgresql+asyncpg://agenthub:agenthub@127.0.0.1:5432/agenthub_readme_test
export AGENTHUB_DATABASE_URL="$AGENTHUB_TEST_DATABASE_URL"
uv run --locked alembic upgrade head
uv run --locked python -m scripts.bootstrap_checkpoint
uv run --locked pytest -o addopts= -q \
  tests/integration/test_ae6b_stable_preparation.py \
  tests/integration/test_ae6b_interactive_driver.py \
  tests/integration/test_langgraph_checkpoint_serde_restore.py \
  tests/integration/test_e25_agenthub_runtime.py \
  tests/integration/test_ticket_cancellation.py
```

## Docs

| 主题 | 入口 |
| --- | --- |
| 产品与接口合同 | [产品计划与规范](plan/plan.md) · [当前状态](docs/current-state.md) |
| 安全与部署 | [模型 Provider 出站合同](docs/security/provider-egress.md) · [Compose 配置](docker-compose.yml) |
| 验收与工程复盘 | [审阅索引](docs/reviews/README.md) · [工程演进与验证指南](docs/reviews/AGENTHUB_ENGINEERING_EVOLUTION_AND_INTERVIEW_GUIDE.md) |
| 研究协议、结果与归档 | [研究分支](https://github.com/lijihao-0804/AgentHub/tree/exp/e4-rag-e2e) · [全周期总报告](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/AGENTHUB_EXPERIMENT_COMPLETE_REPORT_20261218.md) |
| 专项报告 | [Hybrid V3](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e16-hybrid-v3-report.md) · [故障对账](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e25-report.md) · [Guard 精修](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-guard-v2-stress300-report.md) · [Saga V3](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e35-saga-v3-report.md) · [E4.8 多跳检索](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e48-highhop-120-report.md) · [E5-Lite 背压](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e5-backend-concurrency-report.md) |
