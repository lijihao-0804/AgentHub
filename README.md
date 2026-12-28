# AgentHub

**多租户智能体运行与评测平台** · 版本发布、工具审批、故障恢复与可复核的实验

[![CI](https://github.com/lijihao-0804/AgentHub/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lijihao-0804/AgentHub/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12-346998)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-API-087F73)](apps/api)
[![Next.js](https://img.shields.io/badge/Next.js-Workbench-262B39)](apps/web)

[快速开始](#快速开始) · [运行链路](#运行链路) · [评测与证据](#评测与证据) · [应用接入](#应用接入) · [开发手册](docs/platform-guide.md)

客户只提交了一次工单。工具写入后网络超时，智能体应该再试一次吗？

AgentHub 记录每次执行使用的模型、知识版本、工具权限与动作标识。遇到写入结果不明时，系统暂停自动执行，按原动作查回执。评测时可以把助手的答复和工单的实际状态放在一起核对。

![AgentHub 架构图，从冻结运行规格、调用模型与工具，到按动作回执评分并审核发布](docs/guide/architecture.svg)

## 快速开始

需要 Python 3.12、[uv](https://docs.astral.sh/uv/) 和 Docker Compose。运行 Web 工作台还需 Node.js 24（CI 使用版本）。在仓库根目录执行以下命令，启动阶段无需模型密钥。

```sh
uv sync --locked
uv run --locked python -m scripts.local_setup init
docker compose up --build -d --wait --wait-timeout 120
curl --fail http://127.0.0.1:8000/api/v1/ready
```

Windows 和 Linux 默认安装 CPU 版 PyTorch。已使用 Windows CUDA 13.0 的开发者应在同步前选择 `uv sync --locked --no-group cpu --extra cuda`。后续使用项目解释器或 `uv run --no-sync`，避免普通同步切回 CPU。原有数据库、凭据和数据卷升级前，先看[运行环境切换清单](docs/deployment/review27-upgrade.md)。

也可用 `docker compose --profile web up --build -d --wait` 启动容器版工作台，此时跳过下面的本机 npm 启动步骤。

服务就绪后打开 [API 文档](http://127.0.0.1:8000/docs)。在另一个终端启动工作台。

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev -- --hostname 127.0.0.1 --port 3000
```

打开 [工作台](http://127.0.0.1:3000)。首次试用建议按[本地演示手册](docs/portfolio/final-closeout-evidence-20261106.md)在独立环境复现一次工具审批和故障恢复。连接真实模型前，在工作区配置模型档案并检查费用上限。复用已有数据库时请保留原凭据加密主密钥。

## 运行链路

| 要回答的问题 | 系统怎么做 | 从哪里读代码 |
|---|---|---|
| 当时用的是什么配置？ | 发布不可变的 `AgentVersion`，运行绑定解析后的规格和知识引用。 | [版本发布](packages/agent_runtime/publish.py) |
| 哪些内容可以发给模型？ | 校验权限，按上下文预算组织证据和消息。网关统一解析流式内容、工具调用和用量。 | [运行图](packages/agent_runtime/runtime_graph.py) · [自研网关](docs/adr/ADR-022-native-model-gateway.md) |
| 审批通过后，写入成功了吗？ | 分开记录决策与执行。回执不明时动作进入 `UNKNOWN_OUTCOME`，运行进入 `NEEDS_ATTENTION`。 | [动作](packages/tools/actions.py) · [对账](packages/approvals/reconciliation.py) |
| 这次升级值得发布吗？ | 固定数据集、评测器、价格和构建版本，对照业务断言与回答质量。 | [实验复现](packages/evaluation/reproducibility.py) · [评测规则](packages/evaluation/interactive_semantics.py) |

**工单超时后如何恢复**　 如果找到了可信的成功回执，系统可以沿原动作继续执行。如果没有足够证据，就保留待处理状态，交给人工核实。即使助手声称“已创建”，评测仍要检查实际写入、审批与客户归属。[查看状态转换和恢复条件](docs/platform-guide.md#architecture)

## 评测与证据

[第四轮交接与复工条件](docs/reviews/night-1228/README.md) · [客服终态、RAG 答案与评测误放](docs/reviews/night-1228/sprint4.md) · [匿名配对复算](docs/reviews/night-1228/sprint4-results.json)　新一轮离线测试中，180 个合成评测案例里，失败或未知被判通过从 37/120 降至 6/120，明确判定也从 149/180 降至 113/180。HotpotQA 新抽样联合答对并引对从 35/240 增至 44/240，答案 F1 差值区间仍含零。应退任务三遍完成两版均为 0/60。未切换生产策略。

[阅读、真实状态核账与裁判复核](docs/reviews/night-1228/sprint3.md) · [匿名配对统计](docs/reviews/night-1228/sprint3-results.json)　第二批 HotpotQA 600 题中，答案及引用同时正确从 33 增至 110，答案 F1 从 27.74% 到 29.45%，区间仍含零。合成退款完成率退化，保留原默认策略。

[口述项目与退款独立复核](docs/reviews/night-1228/focus90.md) · [版本、分母与费用](docs/reviews/night-1228/focus90-results.json)　1,152 对快照输出一致，宿主处理 P95 从 39.01 降到 31.18 ms。模型连续正确率与退款安全仍未达到发布条件。

[最终交付与五条技术主线](docs/reviews/final-1227/README.md) · [372 条量化记录](docs/reviews/final-1227/metrics.csv) · [生产链路与性能](docs/reviews/final-1227/production.md) · [面试深挖](docs/reviews/final-1227/interview-guide.md)

[四跳检索与缺证拒答](docs/reviews/close33/README.md) · [公开数据复算](benchmarks/public_rag/guarded_audit.py) · [收尾清单](docs/reviews/close33/TODO.md)

[项目指标绑定与证据校准](docs/reviews/close32/README.md) · [追问双遍对照](docs/reviews/close32/interview.md) · [检索收益与迁移退化](docs/reviews/close32/retrieval.md) · [缺证拒答三臂实验](docs/reviews/close32/reader.md) · [发布记录](docs/reviews/close32/release.md)

[项目深挖与多跳检索验收](docs/reviews/close31/README.md) · [自然叙述与误拒复盘](docs/reviews/close31/interview.md) · [MuSiQue 与 SciFact 对照](docs/reviews/close31/retrieval.md) · [联合判分与迁移边界](docs/reviews/close31/reader.md)

[项目证据与复核入口](docs/reviews/close30/README.md) · [意图规划的真实模型对照](docs/reviews/close30/intent.md) · [公开 RAG 基准](docs/reviews/close30/rag.md) · [双端发布验收](docs/reviews/close30/release.md)

[用一句话准备评测](docs/reviews/evaluation-intent-20261227.md) · [模型接手与双端实测](docs/reviews/evaluation-intent-live.md)　在评测概览描述希望验证的结果，检查推荐的开发数据和评分档案。可以选用工作区模型，创建实验前仍需确认。结果页可直接定位漏收、缺判和重复运行不一致的记录。

[怎样评测不同智能体](docs/reviews/convergence-20261226/platform-evaluation.md)　从研究问答、故障调查、数据分析和客服出发，按任务选择评分档案。15 种模板可直接建档，5 个外部渠道按冻结计划分别报告漏收、未判完和结果波动。用同为 50% 通过率的两个版本，说明如何看出哪一类任务不稳定。

[真实项目材料与三臂业务验证](docs/reviews/convergence-20261226/business-validation.md) · [分领域指标与发布门槛](docs/reviews/convergence-20261226/business-metrics.json)

[六阶段验收与保留项](docs/reviews/convergence-20261226/acceptance.md) · [工程收敛与业务接入审计](docs/reviews/convergence-20261226/README.md) · [生产接入矩阵与 RAG 缺口](docs/reviews/convergence-20261226/production.md) · [整改清单](docs/reviews/convergence-20261226/todo.md)

[评测 V5.0 · 工具已经写对，为什么用户还是拿到错答？](docs/reviews/context-evaluation-v50.md) 状态约束下，八轮工具卷前两遍整段通过从 229 增至 252/256，第三遍超时停发。跨记录卷中，16 次引用完整却答错值，全部来自同一记录内多个候选值的映射。未切换默认策略。[聚合指标与中断上下界](docs/reviews/context-evaluation-v50-results.json)

[评测 V4.9 · 工具写入全对，为什么仍未发布？](docs/reviews/context-evaluation-v49.md) 在 30 个合成领域检验检索、语义核对和八轮执行。候选写入 96/96，整段成功从 189 降至 170/192。冻结后的发布检查保留默认策略。[分域指标和风险上界](docs/reviews/context-evaluation-v49-results.json)

[评测 V4.8 · 引用正确，为什么还是没办成？](docs/reviews/context-evaluation-v48.md) 从证据送达追踪到工具落库。主卷 960 次派发全部对账，发现 54 次本应写入却违反字段约束。独立补卷只明确字段规则，写入通过从 2/24 恢复到 24/24。仍有无据作答和自然语言误拒，保留默认。

[评测 V4.7 · 哪些步骤可以交给确定性规则？](docs/reviews/context-evaluation-v47.md) 40 个新八轮场景，模型调用减少 73.75%，整段通过保持 101/120，候选多漏写 3 笔。原生主卷中断后追查出写入金标与执行门不兼容，已加发布前检查，未切默认。

[评测 V4.6 · 证据送到了，为什么还会选错？](docs/reviews/context-evaluation-v46.md) 220 道新题、20 个八轮任务。缺证时仍给确定答案从 18/81 降至 4/81，整段三遍全过仍为 17/20。拆开同版冲突、跨记录漏证和核账多引，保留默认策略。

[评测 V4.5 · 引对了，为什么还会拒答？](docs/reviews/context-evaluation-v45.md) 200 道独立新题，三次全过从 128 题增至 157 题，估算成本降低 56.9%。八轮整段通过从 0/45 增至 26/45。误拒上升，暂不切换默认策略。

[评测 V4.4 · 证据齐了为什么仍会答错？](docs/reviews/context-evaluation-v44.md) 主卷 100 题、双策略各三次。候选把无据作答从 11/81 降至 4/81，估算成本下降 42.9%，但三次全过从 68/100 降至 62/100。另用六轮会话核验版本冲突、撤回、提交与核账。保留现行策略。

[评测 V4.3 · 哪些历史值得留下？](docs/reviews/context-evaluation-v43.md) 在五个领域的短窗口试验里，按任务选取证据将严格通过率从 36.7% 提至 68.3%，但不适用的引用也从 8 次增至 20 次，暂时保留现行策略。运行 `python -m scripts.dev evaluate --suite context` 可离线检查压缩、隔离与恢复，无需模型密钥。

[评测 V4.2 · 一笔退款为什么连续五轮失败？](docs/reviews/evaluation-v42-decisions.md) 在同一批新题上，收窄模型负责的字段后，五轮任务通过从 16/63 提到 44/63。科研和教育仍有分项退步，默认方案保持不变。[RAG 实验](docs/reviews/evaluation-v42-retrieval.md)把找回材料、模型实际看见和引用正确分开计量。[48 条 AI 评审金标](docs/reviews/evaluation-v42-gold.md)可在本机检查裁判误放与误拒。

[评测 V4 使用指南](docs/deployment/evaluation-v4.md)介绍如何核对业务事实与完整证据、比较跨领域稳定性，并接入编码回归和多轮面试的签名回执。[首轮验收](docs/reviews/evaluation-v4-first-run.md)记录了三领域 72 题、432 次真实模型调用的配对结果与未通过项。

[从一张调课单到八域评测](docs/reviews/evaluation-v4-stability.md)展示如何找出工具漏掉的授权对象、构造相邻案例，并用独立试验判断提速是否值得。[专家校准](docs/reviews/evaluation-v4-experts.md)和[盲评操作卡](docs/reviews/evaluation-v4-panel-guide.md)说明如何采集独立业务判断。

[评测 V4.1 · 错的是动作、证据，还是一句“办好了”？](docs/reviews/evaluation-v41-transactions.md)跟踪退款、选课和科研配额的五轮事务。新方案整段通过从 13/54 提到 24/54，退款却退化。报告解释为何保留默认版本，以及如何用真实账本、评分器自检和双人盲评区分问题来源。

[评测 V3 使用指南](docs/deployment/evaluation-v3.md)涵盖裁判校准、逐条事实核验、成对盲审与线上反馈回流。[外部评测 CLI](docs/deployment/external-evaluation.md) 可将语音和交互界面的实际交付结果关联到冻结的实验计划。

开发样例用于定位问题。正式留出集按发布版本记录曝光，保留失败与未确定结果。下表选自不同历史实验，每项结论只适用于对应的样本、配置和对照条件。

| 实验 | 观察结果 | 阅读边界 |
|---|---|---|
| [故障恢复](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e25-report.md) | 60 次 PostgreSQL 运行验证中，重复写入和重复审批均为 0 次。 | 另有 960 次 HTTP / SQLite 故障矩阵，单独统计。 |
| [评测器前瞻盲测](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e16-hybrid-v31-report.md) | V3 检出 53 次失败中的 47 次，另有 6 次误放。 | 旧模板族有复用，仍需要独立业务家族验证。 |
| [跨数据集检索](https://github.com/lijihao-0804/AgentHub/blob/a64fb78fcf3e3c0a02eb201ac858b711f4bbef3f/docs/reviews/exp-e50-2wiki-tier3-router-report.md) | 120 题 2WikiMultiHopQA 对照中，路由方案 F1 为 52.48%。 | 公开数据无法排除预训练重叠。 |

[完整指标、负结果与统计口径](docs/platform-guide.md#capabilities--benchmarks) · [留出集操作说明](docs/deployment/coach-holdout.md) · [审阅与复盘](docs/reviews/README.md)

## 应用接入

[InterviewForge](https://github.com/lijihao-0804/interview-forge) 把 AgentHub 用在面试练习中。站点保留账号、学习数据和写入权限。平台按会话运行教练、生成交互视图，并处理语音面试。

- **文字与图解**　用户选择演示中的一步，站点核对来源，教练结合当前状态回答追问。[会话与流式接口](docs/deployment/coach.md)
- **学习操作**　涉及写入时生成提议，由用户确认，再由站点执行并保存回执。[权限边界](docs/deployment/coach-privacy.md) · [确认与回放](docs/deployment/coach-actions.md)
- **语音面试**　独立语音会话支持中途打断，区分服务端音频首包与浏览器首声。[联调与在线评测](docs/deployment/voice.md)

## 开发与验证

```sh
uv run --locked python -m scripts.dev doctor
uv run --locked python -m scripts.dev test --changed --dry-run
uv run --locked python -m scripts.dev evaluate --suite coach
```

最后一条命令离线验证评分逻辑，不调用真实模型，也不消耗正式留出集曝光。完整回归和独立测试数据库配置见[测试手册](docs/platform-guide.md#testing)。

[产品规范](plan/plan.md) · [目录与模块](docs/platform-guide.md#repository-structure) · [可选能力配置](docs/platform-guide.md#opt-in-configuration) · [安全与部署](docs/security/provider-egress.md) · [CI](.github/workflows/ci.yml)
