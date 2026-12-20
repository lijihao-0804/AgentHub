# AgentHub 历史开发与实验演进总索引

> 本页按时间线汇总 AgentHub 从基础架构落地到多轮实验优化与生产收口的全部关键节点，方便日后快速定位任意阶段的架构变更、实验结论与原始档案。所有历史过程文档均完整保留在对应 `archive/` 目录中，零删除。

---

## 一、核心架构与平台里程碑（2026-09 — 2026-11）

| 时间 | 阶段 / 里程碑 | 核心交付内容 | 归档入口 |
|---|---|---|---|
| **2026-09 – 10** | **M1 – M7 基础平台** | 多租户工作区与权限模型、LangGraph 运行时适配器、Model Gateway（LiteLLM + SSRF 出站约束）、Approval 状态机、Qdrant 混合检索与评测基线 | [docs/milestones/](milestones/) · [docs/adr/](adr/) · [docs/benchmark/](benchmark/) |
| **2026-10** | **RAG 交付链与预算统一** | 上下文语言中性预算统一、交付层修复、结构重构（`runtime.py` 三分）与首轮 RAG 负结果定案 | [docs/reviews/archive/](reviews/archive/) · [docs/reviews/AGENTHUB_RAG_PROGRESS.md](reviews/AGENTHUB_RAG_PROGRESS.md) |
| **2026-11-04 – 06** | **AE6b / AE10 / Context / Memory / Wiki** | 交互式 Experiment 驱动与 Worker 执行、评测结果 UI、Memory 快照与恢复、衍生 Wiki 与 Provider DNS-pinning 安全修复 | [docs/reviews/archive/2026-11/](reviews/archive/2026-11/) · [plan/archive/](../plan/archive/) |
| **2026-11-14 – 24** | **业务闭环与本地/API RAG 验收** | 客服/科研/运维/数据分析四业务场景收口、表格/句子证据传递与 Qwen3 API 基准测试 | [docs/reviews/archive/2026-11/](reviews/archive/2026-11/) |

---

## 二、Evaluation V2 评测闭环与全周期实验演进（2026-12）

> 说明：12 月全部科研实验的运行脚本、逐条证据 JSON 与逐笔费用账本完整保存在研究分支 [`exp/e4-rag-e2e`](https://github.com/lijihao-0804/AgentHub/tree/exp/e4-rag-e2e)（远端提交 `f91ccfb`）；经严格门禁验收通过的通用生产能力已分批干净合入 `main`。

| 阶段 / 实验 | 核心解决的问题与方法 | 关键验证结果 | `main` 生产落点 / 归档入口 |
|---|---|---|---|
| **2026-12-02 – 03**<br>客服试点与评测审计 | 首轮客服 24 题试点与 Evaluation V2 审计收口 | 跑通端到端发布门禁，暴露样本偏少与回复校验盲区 | [docs/reviews/archive/2026-12/](reviews/archive/2026-12/) |
| **E0 / E1 / E1.6**<br>独立 Oracle V3 & Hybrid V3 | 零 LLM 独立业务裁判（64/64 反例）；分层混合评测（75% 确定性硬门 + 25% 128-token 语义槽位） | 500 条受控集 FPR `42.9% → 0%`；180 条配对盲测失败检出 `54.5% → 80.7%`，正确任务误判率 `1.2%`（$p=0.0156$） | `packages/evaluation/interactive_semantics.py`<br>`packages/evaluation/reproducibility.py` |
| **E2.5**<br>工具故障恢复与回执对账 | 稳定动作 ID + DB 行锁 + `UNKNOWN_OUTCOME → NEEDS_ATTENTION` + 只读回执对账 + LangGraph 17 类型严格恢复 | 960 次隔离故障矩阵较仅 Checkpoint 自动恢复 `25% → 75%`、重复写入 `75% → 0%`；60 次真实 PG 集成 0 重复写入/审批 | `packages/tools/actions.py`<br>`packages/approvals/receipt_connector.py`<br>`packages/agent_runtime/adapters/langgraph/checkpoint.py` |
| **E3 / E3.5 / Wave 7.8**<br>客服优化、Guard v2 & Saga V4.2 | 10 场景常规集轨迹归因；8 类高难多轮挑战集引入 Guard v2、审批前取消硬拦截、幂等撤单补偿与回复真实性护栏 | 常规 100 题（600 回合）`pass³ 34% → 79%`、单成功任务模型成本 `−53.5%`；60 题独立挑战盲测 `66.7% → 91.7%`（$p=0.00005$，未触发预设安全违规）；Guard 300 题对抗压测误拦 `66.7% → 0%`、拦截 `150/150` | `packages/support/reply_scope_guard.py`<br>`packages/support/structured_state.py`<br>`packages/support/reply_truthfulness_guard.py`<br>`packages/support/ticket_cancellation.py`（`cab4c11`） |
| **E4 / E4.5 / E4.9 / E50 / E51**<br>多跳 RAG 与检索时延优化 | 互补证据选择（R3）、6 特征无泄露自适应路由（R4.1）、并发按跳重排（R6b）、2Wiki 16-token 语义三级路由与长连接池/延迟隐藏 | MuSiQue 100 题 F1 `39.1% → 46.9%`（减少 `45%` 额外调用次数）；2/3-hop 120 题 `38.5% → 52.4%`；2Wiki 独立 120 题语义路由站上 Pareto 前沿（F1 `52.48%`）；零精度损失时延优化实测 P95 `−52.7%` | `packages/knowledge/multihop_strategies.py`<br>`packages/knowledge/adapters/api_reranker.py`<br>`packages/knowledge/adapters/api_embeddings.py`（`e1dbea0`） |
| **E5-Lite / Exp E52**<br>运行时与后端性能优化 | SQLAlchemy 生产连接池加固、Celery Worker 进程级 Event Loop 与连接池复用（清零 11 处 `asyncio.run`）、进程内 O(1) 无 IO 准入背压、跨进程 SSE Redis Pub/Sub 唤醒 | 隔离 PG/Redis 基准（不含模型推理）：Worker 数据库任务 P95 `49.1 → 4.5 ms`（吞吐 `11.6×`）；跨进程 SSE 推送 P95 `270.8 → 5.7 ms`（断连自动降级）；过载同机只读 `/ready` P95 `404.5 → 9.75 ms` | `packages/core/database.py`<br>`apps/worker/runtime.py`<br>`packages/core/http/admission.py`<br>`packages/agent_runtime/event_wakeup.py`（`57db342`） |

---

## 三、如何快速查找原始资料

* **看架构与工程复盘**：[AGENTHUB_ENGINEERING_EVOLUTION_AND_INTERVIEW_GUIDE.md](reviews/AGENTHUB_ENGINEERING_EVOLUTION_AND_INTERVIEW_GUIDE.md)
* **看 RAG 全周期研究记录**：[AGENTHUB_RAG_PROGRESS.md](reviews/AGENTHUB_RAG_PROGRESS.md)
* **看历次审阅档案**：[docs/reviews/README.md](reviews/README.md)（含 `archive/`、`archive/2026-11/`、`archive/2026-12/`）
* **看历史里程碑与阶段报告**：[docs/milestones/](milestones/)、[docs/report/](report/)、[plan/archive/](../plan/archive/)
* **看 12 月全部实验脚本、明细 JSON 与费用总账**：切换或浏览研究分支 `exp/e4-rag-e2e`（`docs/reviews/exp-*` 与 `docs/reviews/evidence/`）
