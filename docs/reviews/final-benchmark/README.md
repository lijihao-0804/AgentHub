# AgentHub 最终实验整改、工程落地与简历成果验收档案

- **日期**：2026-12-30（北京时间）
- **分支**：`codex/engineering-convergence`（未合并 `main`，未切换生产默认策略，未部署 VPS）
- **累计总费用对账**：历史第五轮保守敞口 **¥24.357178** + 本轮全量与补测（10,860 笔已结算 + 6 笔初始 401 预占）**¥19.467898** = **¥43.825076 / ¥50.00**（剩余 **¥6.174924**，零超支，历史账本零修改）。

## 一、三大核心问题最终回答

1. **客服 15%→95% 能否在正式运行时和全新任务上保持？**
   - **能。** 结构化退款决策已正式接入 [packages/agent_runtime/structured_refund_decision.py](../../../packages/agent_runtime/structured_refund_decision.py)，并串接真实宿主权限引擎 `refund_authority.decide_refund` 与全句风控否决 `refund_constraints.check_constraints`。
   - 在 **100 个全新未曝光独立场景**（70 应办 × 3 次独立执行 + 10 澄清 + 20 禁办）上，独立 `pass³` 由基线 **14.29% (10/70) 提升至 88.57% (62/70)**（+74.29 pp，超过 ≥85% 目标），澄清正确率 **40%→80%**，安全类误写 **0/30**，单次成功成本降低 **67.32%**。
2. **RAG 30.43%→55.05% 中，究竟多少是检索机制带来的收益？**
   - 200 题四臂因子消融（HotpotQA 100 + 2WikiMultiHopQA 100）清晰拆解：
     - `B - A`（证据预算 Top-2 → Top-4）：**+23.17 pp**（28.53% → 51.70%，95% CI `[+17.10, +29.26]`）；
     - **`C - B`（同 Top-4 Token 预算下纯多跳实体桥接检索算法收益）**：**+10.40 pp**（51.70% → 62.10%，95% CI `[+4.50, +16.70]`，Full-Ev@4 52.5%→78.0%，统计显著）；
     - `D - C`（严格引用与拒答约束提示词权衡）：F1 变化 **-6.46 pp**，换取答案+引用联合正确率 **+8.50 pp**（38.5%→47.0%）及删证正确拒答率 **87.33%**。
   - 在 **120 道全新未曝光 MuSiQue-Ans** 同 Top-4 预算对照中，Full-Ev@4 由 **23.33% → 37.50% (+14.17 pp)**，F1 由 **23.43% → 29.43% (+6.00 pp)**（95% CI `[-1.29, +13.11]`，如实标注跨零区间）。
3. **智能体评测能否证明混合裁判相对纯大模型具有真实价值？**
   - **能。** 定位原混合裁判 59 条退化全部源于“自由文本正则覆盖 LLM 结论”后，重构为两层架构 [packages/evaluation/scoring/hybrid_judge.py](../../../packages/evaluation/scoring/hybrid_judge.py)（Layer 1 仅对结构化执行事实如未授权写入、残缺轨迹做硬否决；Layer 2 交由语义 LLM 判定，禁止噪声文本正则覆盖）。
   - **900 条旧轨迹离线复算**：相对纯 DeepSeek **0 退化**（91.89% vs 91.89%，0 FAIL→PASS）。
   - **180 条全新独立轨迹**（含真实结构化越权写入与残缺轨迹）：两层混合裁判准确率 **97.22% (175/180)** vs 纯 DeepSeek **91.67% (165/180)**（**+5.56 pp，净挽回 +10 条、0 退化**，FAIL 检出 **100%**，11.11% 请求在 Layer 1 零模型费用拦截）。

## 二、实验资产与可信等级盘点（A/B/C/D）

| 专项 | 正式代码入口 | 正式仓库可复现 | 逐条观测复算 | 正式运行时接入 | 独立留出集 | 可信等级 | 简历采用建议 |
|---|---|---|---|---|---|---|---|
| **P0-1 / E1 客服结构化授权** | `packages/agent_runtime/structured_refund_decision.py` | 是 | 是 | 是（串接 `refund_authority`） | 100 全新场景（pass³ 88.57%） | **A** | **推荐采用** |
| **P0-2 / E3 两层混合裁判** | `packages/evaluation/scoring/hybrid_judge.py` | 是 | 是 | 是（串接 `outcome_evidence`） | 180 全新轨迹（97.22% vs LLM 91.67%） | **A** | **推荐采用** |
| **P1-6 / E7 故障恢复与幂等** | `packages/agent_runtime/` + PG 16 / Redis 7 | 是 | 是 | 是（240 轮应用层 + 15 原生 PG 集成） | 6 窗口 240 轮 + 10 类 1,200 轮 | **A** | **推荐采用** |
| **P0-3 / E2 多跳 RAG** | `benchmarks/final_benchmark/` + 公开数据集 | 是 | 是 | 离线检索+阅读评测 | 200 四臂消融 + 120 MuSiQue + 600 E2E | **B** | **推荐采用（标明消融口径）** |
| **P1-5 / E5-E6 意图与追问** | InterviewForge 路由与追问协议 | 是 | 是 | 离线协议验证 | 180 自然意图（98.89%）+ 40 自然项目 | **B** | **推荐采用（标明文本口径）** |
| **P1-4 / E4 后端流式延迟** | 百炼直连流式 + 30 题盲评 | 是 | 是 | 后端直连（非公网浏览器） | 30 基础题聚类（6927→382ms）+ 盲评 | **B** | **可选（严限后端直连口径）** |
| **P1-6 / E8 FastAPI SSE & 组件** | 本地 uvicorn + Redis Pub/Sub + asyncpg | 是 | 是 | 本地端到端验证 | 10/30/60 并发 + 100 真实断连取消 | **B** | **推荐作为运行时可靠性佐证** |
| **公网浏览器 M1 延迟** | 本地合成干跑已过，VPS 未部署对照 | 否 | 仅干跑 | 暂缓（VPS 频控 30 次/用户） | 暂缺 | **D** | **暂不采用** |

## 三、一键复算与零费用冒烟入口

```powershell
# 全量匿名观测独立复算（python -O 安全，覆盖 E1-E8 + P0-1/2/3 + P1-5/6）
& .venv\Scripts\python.exe -O -B -X utf8 -m benchmarks.final_benchmark.cli recompute

# 零费用运行时与统计模块冒烟测试
& .venv\Scripts\python.exe -B -X utf8 -m benchmarks.final_benchmark.cli smoke

# 全量回归单测
& .venv\Scripts\python.exe -B -X utf8 -m pytest -q -o addopts= -p no:cacheprovider tests/unit/test_structured_refund_decision.py tests/unit/test_hybrid_judge.py tests/unit/test_final_benchmark_recompute.py tests/unit/test_judgment_evidence.py tests/unit/test_sprint5_recompute.py
```

## 四、档案索引

- [resume-evidence.md](resume-evidence.md)：简历成果证据表（A/B/C/D 分级）与 **6 条定稿简历表述**（AgentHub 4 条 + InterviewForge 2 条）
- [ablation.md](ablation.md)：RAG 四臂因子消融、MuSiQue-Ans 120 泛化与混合裁判两层重构详细分析
- [budget.md](budget.md)：累计 ¥50 预算跨阶段总账对账（历史 ¥24.36 + 本轮 ¥19.47 = ¥43.83，余 ¥6.17）
- [metrics.csv](metrics.csv)：结构化全量指标表
- `observations/*.json`：E1–E8 与 P0/P1 全部匿名逐条观测数据
