# 审查、复盘与验收记录索引

> 本目录根目录仅保留长期维护的核心总览入口；所有按日期归档的过程审阅与阶段记录已统一收拢至 `archive/`，原始机器可读证据保留在 `evidence/` 原位不动。

---

## 一、根目录核心入口（活跃）

| 主题 | 文档 | 说明 |
|---|---|---|
| **全周期工程演进与面试复盘** | [AGENTHUB_ENGINEERING_EVOLUTION_AND_INTERVIEW_GUIDE.md](AGENTHUB_ENGINEERING_EVOLUTION_AND_INTERVIEW_GUIDE.md) | 按问题、代码落点、实测结果与局限系统梳理核心架构演进线与高频追问 |
| **RAG 研究总进展入口** | [AGENTHUB_RAG_PROGRESS.md](AGENTHUB_RAG_PROGRESS.md) | 遵循 `AGENTS.md` 规范的 RAG 优化、源码 SHA、负结果与边界总台账 |
| **历史开发与实验演进总索引** | [../CHANGELOG_AND_HISTORY.md](../CHANGELOG_AND_HISTORY.md) | 按时间线一页速查 2026-09 至 2026-12 全周期里程碑与 Wave 1–8 成果 |

---

## 二、历史审阅归档目录

| 目录 | 覆盖范围 | 说明 |
|---|---|---|
| **[archive/2026-12/](archive/2026-12/)** | 2026-12-02 – 12-03（14 份） | 客服试点预算预检、Holdout v2/v3 发布门禁、缺陷排查与 Evaluation V2 审计修复 |
| **[archive/2026-11/](archive/2026-11/)** | 2026-11-14 – 11-24（28 份） | 业务场景收口、PR #27 表格/句子交付、RAG 重建、Qwen3 基准与集成决策 |
| **[archive/](archive/)** | 2026-09 – 11-05（200+ 份） | M1–M7、AE6b/AE10、上下文预算统一、Memory/Wiki 与 Provider 出站安全历史审查 |
| **[evidence/](evidence/)** | 机器可读证据 JSON | 保留原位供单测与历史复核直接引用 |

---

## 三、Wave 1–8 专项实验报告（位于研究分支）

2026 年 12 月中下旬的全部专项实验（E0–E3.5 客服与 Saga V4.2、E1–E1.6 Hybrid V3、E2.5 故障恢复、E4–E51 多跳 RAG 与时延优化、E5-Lite/E52 后端压测）的完整报告、运行脚本与逐笔费用账本统一保存在研究分支 [`exp/e4-rag-e2e`](https://github.com/lijihao-0804/AgentHub/tree/exp/e4-rag-e2e) 的 `docs/reviews/` 与 `docs/reviews/evidence/` 下。
