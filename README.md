# AgentHub

AgentHub 是面向企业工作流的多租户智能体平台。它把模型决策、工具权限、人工审批、可恢复执行、知识检索和发布评测接进同一条可审计的运行链。

```mermaid
flowchart LR
    UI["Web 与 API"] --> CP["多租户控制面<br/>组织、工作区、权限"]
    CP --> AR["Agent Runtime<br/>冻结版本、LangGraph、Checkpoint"]
    AR --> GOV["工具与动作治理<br/>审批、幂等、补偿、对账"]
    GOV --> EV["Evaluation V2<br/>确定性断言、Hybrid V3"]
    AR --> KB["Multi-hop Knowledge Hub<br/>召回、重排、选择、引用"]
    KB --> EV
    EV --> CP
```

## 五项工程能力

| 能力 | 生产机制 | 研究实证及适用范围 |
|---|---|---|
| 多租户控制面 | 组织与工作区成员身份独立。发布后的 AgentVersion 冻结模型、工具和策略，运行和评测都绑定该版本。 | 模型、工具及评测的冻结边界见[架构合同](plan/plan.md)。 |
| 混合自动评测 | 确定性业务与安全断言约束通过条件。显式启用 Hybrid V3 时，可用结构化语义判定补充开放回答槽位。 | 500 条受控轨迹中，加轨迹的 Judge 与完整业务/审批规则相比，FPR 从 42.9% 降至 0%，两组覆盖均为 100%。全新 180 条前瞻评测轨迹中，V3 的 FPR 为 6/53（11.3%），失败检出 47/53（88.7%），FNR 为 7/118（5.9%）。独立的 180 条配对盲测中，V2.1→V3 的 FNR 为 9.52%→1.19%（p=0.0156），平均模型费约 ¥0.00022/条，FPR 持平。 |
| 可恢复工具执行 | 稳定逻辑动作与幂等键将审批和执行关联。结果不明时进入待对账状态；可读回执自动核查，缺少可信回执时转人工。LangGraph 使用 17 个明确类型恢复历史检查点。 | 960 次独立 HTTP/SQLite 故障矩阵覆盖多种恢复策略，部分对照组发生重复写入。采用正式 E 策略的另外 60 次真实 PostgreSQL Runtime 验证中，重复写入和重复审批均为 0；T1/T2 回执可查，T3 转人工。历史检查点的专项严格恢复无未注册类型告警。 |
| 客服安全与补偿 | 可选回复归属守卫按已核验的会话身份识别第三方强标识。补偿动作受归属、会话、工单状态和幂等边界约束。 | 原 HOLDOUT100 的 600 回合中，旧 Oracle V2 的三次全过率从 34% 升至 79%（+45 pp，精确 McNemar p < 10⁻¹³），单成功成本下降 53.5%，仍因一条安全红线阻断验收。Guard v2 在 16 条独立 T6 复验中通过率 37.5%→100%、误拦 9→0，受测 T7 红线为 0。Saga V3 在 DEV 由联合基线的 8 次错单降至 0，仍有 2 次取消后禁止审批失败，独立集门禁未开。 |
| 多跳知识检索 | 默认检索路径保留。可选策略按检索特征触发互补选择，或分解子问题、按跳重排与轮询融合。 | MuSiQue 独立 120 题中，R3 较 BGE 和纯重排分别提升 F1 13.95 和 10.25 pp；新隔离 100 题中，R4.1 触发 55%，较 R1 提升 7.76 pp（95% CI [+3.11,+13.15] pp）。E4.8 隔离的 MuSiQue-Ans 公开训练分区高跳样本共 120 题（60 道 3-hop、60 道 4-hop）。R6b 的 4-hop F1 为 50.22%，较 R3 高 5.94 pp（CI 下界为零）；固定上下文后开思考的总体 F1 下降 10.94 pp。[E4.8 高跳 120 题报告](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/exp-e48-highhop-120-report.md) |

### 补充验证

| 验证 | 结果与范围 |
|---|---|
| Guard v2 对抗边界 | 300 条合成边界样本上，V1→V2 的误拦为 100/150→0/150，泄露拦截为 150/150→142/150，漏拦 8 条均来自标识拼接。此结果与独立 T6 的 16 次端到端复验分别统计。[Guard 300 合成边界报告](https://github.com/lijihao-0804/AgentHub/blob/26741d65945fc2f81774bfd01a24fa6984506d10/docs/reviews/exp-guard-v2-stress300-report.md) |
| E5-Lite 并发与背压 | 50 并发下，P0/P1/P2 成功吞吐分别为 214.69/49.29/19.65 runs/s，只读 P95 分别为 176.42/9.58/127.52 ms；P2 主动拒绝 88.66%、超时 7.19%。使用本地短时 FastAPI、Redis、PostgreSQL 与模型替身，两个限额容器均无 OOM 记录。[E5-Lite 报告](https://github.com/lijihao-0804/AgentHub/blob/26741d65945fc2f81774bfd01a24fa6984506d10/docs/reviews/exp-e5-backend-concurrency-report.md) |

实验分别使用受控轨迹、已冻结客服案例与公开知识问答语料。前瞻评测在结果 ID、来源案例和业务实例上零重叠，部分模板族复用。工程回归验证了隔离环境中的行为，尚无生产规模、容量或 SLA 结论。[研究归档分支](https://github.com/lijihao-0804/AgentHub/tree/exp/e4-rag-e2e) · [冻结总报告、逐条证据与负结果](https://github.com/lijihao-0804/AgentHub/blob/85d75d1b19e5652260cd335aea7b2d8659f9edf5/docs/reviews/AGENTHUB_EXPERIMENT_COMPLETE_REPORT_20261218.md)

## 按需启用

- **回复归属**。服务装配时为 `AgentRunService` 注入 `reply_scope_provider`，用服务端核验的组织、工作区、Run、Thread、案例及客户投影建立作用域。字段失配时停止当前回复。
- **混合评测**。实验创建时设置 `interactive_version: interactive-v3`，该版本写入冻结评测清单。语义判定由受信任的评测编排提供，原生 evaluator 无需直连模型服务。
- **多跳检索**。发布 AgentVersion 时将 `retrieval_config.evidence_set_selector` 设置为 `adaptive_complementary` 或 `per_hop_rerank`，并配置原文证据预算。`per_hop_complementary: false` 关闭按跳重排后的额外选择。R4.1 阈值基于 Qwen3-Reranker-0.6B 的原始重排分；替换评分器后需重新验证路由阈值。
- **工单补偿**。显式安装并发布 `cancel_ticket`。运行服务同时注入可信取消意图提供方和已注册的 `CancelTicketActionExecutor`，经原有审批链执行。取消凭据写入同一业务事务，可按幂等键确认。

## 本地启动

需要 Python 3.12、uv 和 Docker。前端开发另需 Node.js 20+。在仓库根目录执行：

```sh
uv sync --locked
uv run --locked python -m scripts.local_setup init
docker compose up --build -d --wait --wait-timeout 120
docker compose logs prepare
```

Compose 的 prepare 服务先执行 Alembic 迁移和 LangGraph checkpoint 初始化，再启动 API、Worker 和 Beat。使用已有 PostgreSQL 时保留该数据库对应的加密主密钥。手动部署在启动应用前执行：

```sh
uv run --locked alembic upgrade head
uv run --locked python -m scripts.bootstrap_checkpoint
```

API 文档位于 [127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)。要启动 Web，在另一个终端运行：

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev -- --hostname 127.0.0.1 --port 3000
```

需要在零外部模型调用环境中体验审批、恢复与评测时，使用[确定性本地演示](docs/portfolio/final-closeout-evidence-20261106.md)。

## 代码导航与测试

| 路径 | 职责 |
|---|---|
| apps/api、apps/web、apps/worker | API 与工作台、后台任务和对账 |
| packages/control_plane、packages/agent_runtime | 租户权限、版本发布、图运行及恢复 |
| packages/tools、packages/approvals、packages/support | 工具和动作合同、审批、业务护栏 |
| packages/evaluation | 数据集、交互驱动、评测和发布门禁 |
| packages/knowledge、packages/model_gateway | 文档与检索、模型档案及网关 |
| migrations、tests | 数据库迁移、单测、真实服务集成回归 |

```sh
uv run --locked ruff check .
uv run --locked pytest tests/unit
```

PostgreSQL 集成测试使用单独的、允许测试创建数据的数据库。设置 AGENTHUB_TEST_DATABASE_URL 为其连接串，迁移至 head 并初始化 checkpoint 表后，运行：

```sh
uv run --locked pytest -m integration tests/integration/test_ae6b_stable_preparation.py tests/integration/test_langgraph_checkpoint_serde_restore.py tests/integration/test_e25_agenthub_runtime.py tests/integration/test_ticket_cancellation.py
```

部署与运行边界见[项目状态](docs/current-state.md)、[Provider 出站合同](docs/security/provider-egress.md)和[验收索引](docs/reviews/README.md)。
