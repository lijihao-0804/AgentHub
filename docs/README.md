# AgentHub 文档导航

> 当前导航同步至 `main` 主线最新状态（2026-12-20）。历史阶段报告、过程审阅与已完成待办均已按主题与月份收拢至对应归档目录，零删除、一秒可查。

---

## 一、核心活文档（推荐从这里开始）

| 想了解什么 | 入口文档 |
|---|---|
| **项目总览、实证指标与本地启动** | [根目录 README](../README.md) · [工程规范 AGENTS.md](../AGENTS.md) |
| **全周期开发与实验演进总索引（2026-09 – 12）** | [CHANGELOG_AND_HISTORY.md](CHANGELOG_AND_HISTORY.md) |
| **架构演进复盘与工程验证指南** | [工程演进与面试复盘指南](reviews/AGENTHUB_ENGINEERING_EVOLUTION_AND_INTERVIEW_GUIDE.md) |
| **产品规范与评测总纲** | [产品主计划 plan/plan.md](../plan/plan.md) · [Evaluation V2 总纲](../plan/EVALUATION_V2_MASTER_TODO.md) |
| **系统架构、API 契约与数据模型** | [architecture.md](architecture.md) · [api-contracts.md](api-contracts.md) · [data-model.md](data-model.md) · [current-state.md](current-state.md) |
| **架构决策记录（ADR-001 ~ 020 / 0051）** | [docs/adr/](adr/) |
| **Evaluation V2 设计与指标字典** | [docs/design/](design/) |
| **安全基线、Provider 出站合同与部署** | [security/baseline.md](security/baseline.md) · [security/provider-egress.md](security/provider-egress.md) · [docs/deployment/](deployment/) · [versioning.md](versioning.md) |
| **RAG 研究总进展（权威入口）** | [AGENTHUB_RAG_PROGRESS.md](reviews/AGENTHUB_RAG_PROGRESS.md) |
| **Wiki 集成与交互式学习站点** | [docs/wiki/README.md](wiki/README.md) · [docs/learning/README.md](learning/README.md) · [交互式历程](development-history/index.html) |

---

## 二、历史归档索引（按需查阅）

| 归档类别 | 路径 | 说明 |
|---|---|---|
| **审阅与验收索引** | [docs/reviews/README.md](reviews/README.md) | 收拢 2026-10 早期归档、2026-11 与 2026-12 过程审阅及原始证据 |
| **历史里程碑验收** | [docs/milestones/](milestones/) | M1–M7、AE6b、AE10 等 52 份历史里程碑验收记录 |
| **早期阶段报告与基准** | [docs/report/](report/) · [docs/benchmark/](benchmark/) · [docs/research/](research/) | 早期架构报告、M3/M4/M7 基准与调研记录 |
| **已完成历史计划清单** | [plan/archive/](../plan/archive/) | 2026-11 至 12 月已完成的历史阶段待办与收口清单 |
| **12 月完整实验归档分支** | [`exp/e4-rag-e2e`](https://github.com/lijihao-0804/AgentHub/tree/exp/e4-rag-e2e) | 保留全部 Wave 1–8 实验脚本、逐条明细 JSON、预算总账与专项实验报告 |

---

## 三、阅读口径说明

- **证据分级**：代码存在、单元/集成测试通过、隔离基准/真实模型对照实验、以及完整线上生产部署属于不同级别的证据，各报告均按各自提交与范围独立记录，不跨集拼凑。
- **主线与研究分支分离**：`main` 仅保留经验证的零研究依赖生产代码、测试与核心文档；研究脚本、原始实验轨迹与账本保留在 `exp/e4-rag-e2e`。
