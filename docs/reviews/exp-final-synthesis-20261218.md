# 全周期实验总决算与可合并清单（2026-12-18）

分支 `exp/e4-rag-e2e`，已审阅基线 `b24b2ff`。本轮完成原生评测离线重放和架构候选 DEV 验证。架构候选未通过绝对安全门禁，独立 60 题为 `NOT_RUN`。

## 第二轮结果

- **A 原生评测**。180 条历史轨迹逐条复现旧标签。FPR_all 和 FPR_decided 均从 **39/65（60%）降为 23/65（35.38%）**。失败召回 all/decided 由 40% 到 64.62%；FNR 由 0/115 到 7/115，覆盖率均为 100%。¥0。[原生评测报告](exp-e15-native-v2-report.md)
- **B 架构联合验证**。DEV 60 题各两次，通过 **83/120→89/120**，T2 6/16→6/16、T5 10/14→10/14、T6 6/14→14/14。按题比较通过率，8 题改善、6 题下降、46 题持平，探索性双侧精确符号置换 p=0.3838。守卫误拦 6→0。8 次选错订单红线出现在两臂相同的试验，未见跨客户披露。联合方案未做单组件消融。[联合验证报告](exp-e35-runtime-guard-state-report.md)
- **B 安全门禁**。运行时共记录 86 次允许、2 次 `ORDER_INTENT_CANCELLED` 拒绝。8 条 Oracle 红线均是授权客户自己的订单，写入时（第 2 轮）状态为 ACTIVE，第 3 轮才收到更正或取消。归属检查和意图状态没有解决写入早于最终确认的问题。独立集无派发、无费用。

## 本轮百炼费用

| 阶段 | 调用 | Prompt tokens | Completion tokens | 已结算 ¥ | 未确认占款 ¥ |
|---|---:|---:|---:|---:|---:|
| 首次 DEV Pilot（中断） | 62 | 94,996 | 3,899 | 0.221184 | 0.000000 |
| 修复后 DEV Pilot | 81 | 133,512 | 4,986 | 0.306912 | 0.000000 |
| DEV 剩余 50 题 ×2 | 430 | 704,512 | 26,495 | 1.620984 | 0.000000 |
| **合计** | **573** | **933,020** | **35,380** | **2.149080** | **0.000000** |

按回执用量与冻结费率计价。距 ¥20 硬上限余 **¥17.850920**。两次 Pilot 均入账，首批失败未进入正式效果分母。恢复后批次连同首次费用的 DEV 推算为 ¥2.062656，低于 ¥5。[逐阶段预算账本](evidence/exp-master-budget-ledger.json)

## 历史证据总表

| 阶段 | 样本与模型 | 结果与统计 | 已验证边界与局限 |
|---|---|---|---|
| E0 | 210 道合成支持任务，10 场景，Smoke 10 / DEV 60 / VAL 40 / HOLDOUT 100。10 条 Cost Pilot 使用 deepseek-v4.1-flash-1017，Oracle V3 确定性 | Wave 1 的 64 个反例全部 FAIL，10 个合规样例全部 PASS。构造反例报告覆盖，不做总体显著性推断 | 独立 B/P/R/S 判定依赖留存轨迹与业务快照，缺证判 UNDECIDABLE。[报告](exp-e0-report.md) |
| E1 | 500 条受控轨迹。另有 60 条 1017 自然轨迹（24 PASS / 36 FAIL）。A/B Judge 使用 1017，C/D/E 确定性 | 受控集 A 的失败召回为 decided 174/174、all 174/350，覆盖 34.8%。E 组受控集 FPR/FNR 皆为 0，描述性 | 自然轨迹走轻量 harness，含后来确认的 6 个 S07 误报。受控集的 UNKNOWN 单列，在 all 失败召回中计为未检出。[报告](exp-e1-report.md) |
| E1.5 | 180 条真实 E3 轨迹，115 PASS / 65 FAIL；A/B Judge 使用 1214，原生 E 确定性 | 原生 v1→v2 的 FPR 39/65→23/65，FNR 0/115→7/115，覆盖均为 100%。失败召回 40.00%→64.62%。描述性比较 | Oracle V3 为独立参照。样本只含历史证据完整的轨迹，v2 尚有 23 个放行与 7 个误拒。[v1](exp-e15-report.md) · [v2](exp-e15-native-v2-report.md) |
| E2.5 | 960 次 HTTP/SQLite 矩阵，另有 60 次 PostgreSQL 原生 Runtime 接线和 24 回合 1214 决策复验 | 960 次矩阵中 E 自动恢复 75%、重复写入 0%；60 次 Runtime 子集 0 重复写入、0 重复审批；实模 20/24 动作符合策略。描述性 | 960 次未穿过完整 Runtime 图，60 次接线未覆盖 B/C/D/E 完整矩阵；24 回合用于决策层复验。[报告](exp-e25-report.md) |
| E3 | 1214，DEV60 / VAL40 / 原 HOLDOUT100 与新独立100，各两臂三遍，总计 1,800 条离线重评 | 原 HOLDOUT V2 pass³ 差 +45 个百分点（95% CI +35 至 +54）。新独立集 V2 候选 300/300，V3 候选 287/300（13 FAIL），对照 219 PASS / 59 FAIL / 22 UNDECIDABLE。四批共 78 条 UNDECIDABLE | V2 的配对显著性归属原判分，不能套用到 V3。全部重评均使用历史记录。[报告](exp-e3-report.md) |
| E3.5 | 1214。P1-03 DEV60×四臂×3（含离线守卫重放）；P1-04 挑战集 120 题×2；Guard v2 使用历史 P1-04 独立 T6/T7 子集进行 32 次复验 | P1-04 163/240，v2 后续独立 T6 6/16→16/16、T7 红线 0→0。DEV 按题误拦检验 p=0.25。任务状态纯提示在 DEV 的 T2/T5 16/30→13/30，p=0.5625 | 8 族为合成挑战；T1–T8 只调用 Oracle V3 通用规则。T6/T7 v2 验证为同一测试子集上的历史配对，绝对零红线仍按新批独立判定。[挑战集](exp-e35-challenge-report.md) · [Guard v2](exp-e35-guard-v2-report.md) · [纯提示负结果](exp-e35-challenge-opt-report.md) |
| E4 | BGE-M3 + Qwen3-Reranker-0.6B + 1214；主批 200、独立 120，R0–R4 | 主要比较 R3−R1 的独立 ΔF1 +0.1025（95% CI [0.0274, 0.1874]），主批 +0.0621（[0.0112, 0.1130]）。R3−R0 独立 ΔF1 +0.1395（[0.0321, 0.2629]） | 主批每臂 199 条可评分，缺失回答单列并排除于 EM/F1 和相关配对分母。选择器的独立因果贡献未识别。[报告](exp-e4-formal-1214.md) |
| E4.5 | 历史 320 开发，319 完整配对、201 个支持段落组；新确认 100 道 / 88 组，BGE-M3 + Qwen3 + 1214 | R4.2−R1 +0.0699（95% CI [0.0107, 0.1293]），R4.2−R4.1 −0.0077（[−0.0498, +0.0310]） | 测试集有 99 道 2-hop，未发现 ML 相比规则有净收益，无 4-hop 外推证据。[报告](exp-e45-router-report.md) |

## 合并清单

| 建议拆分 | 范围 | 合并条件 |
|---|---|---|
| 先审阅 · 交互运行时与 checkpoint binding | 可信 sandbox/case 作用域、approval/resume 绑定、部分断言的结构校验。只挑生产模块与回归测试 | 保留租户与案例隔离，复跑默认路径和恢复路径；避免连带 benchmark 夹具或作用域豁免 |
| 单独 opt-in 评测 PR | `INTERACTIVE_V2` 契约、原生 registry、freeze、评分 profile 与 rescore 一致性 | 默认旧评分保留；观察到 7 个误拒和 23 个误放行，先用于明确选择的评测 profile |
| 单独 opt-in 回复守卫 PR | `customer-reply-scope-v2` 的完整标识边界、共有身份排除和回归测试 | 抽离 benchmark 绑定后接真实身份来源，验证高风险隐私覆盖；守卫仍需真实客户形态确认 |
| 组合 opt-in 工单 Runtime PR | `OrderOwnershipGuard`、`StructuredSupportState` 与 claim 后派发前的拒绝/对账。状态先过上下文预算 | 接真实租户授权 DB，在隔离与并发恢复验证通过后仅按工作区启用；服务端归属校验和意图解释应分别审阅 |
| 留在实验分支 | 数据集、隔离 fixture、候选池、路由训练与策略权重、各阶段 runner、账本、原始回执和报告 | 不随生产 PR 合并或切换生产默认。脱敏证据与复现脚本跟随实验分支，原始本地文件按原约定保留 |

实验分支不直接合并 `main`。候选能力需按上表拆分审阅。

## 验证与异常

- 实验相关单测 **535 passed，3 skipped**，Ruff 检查通过。E2.5 独立 PostgreSQL 集成 **4 passed**，其 60 次矩阵中重复写入和重复审批均为 0，F3/F6/F7 关键检查各 15/15。本轮重跑证据写入隔离目录，保留已审阅历史证据。
- A 服务层 opt-in 的真实 PG 专项 **2 passed**，另有 5 项相关 PG 回归通过。旧多轮交互恢复回归单项通过。
- 首次 B Pilot 有 15/20 次试验在审批动作之后中断。确定性模型替身在真实 PG 中定位为公开 `CONTEXT_BUDGET` 的白名单字段错误。移除公开事件中的私有状态字段后，零付费演练恢复，新的 DEV Pilot 和续跑正常退出。首批账本与失败现场保留。

## 本轮提交

| SHA | 内容 |
|---|---|
| `557b3fd` | feat(evaluation): add opt-in interactive semantic scoring and replay evidence |
| `3995b7e` | feat(support): freeze opt-in ownership guard and structured runtime validation |
| `33266ca` | fix(evaluation): validate typed interactive evidence on checkpoint resume |
| `0516f39` | feat(evaluation): freeze explicit interactive evaluator version in service |
| `dd0e3e1` | fix(support): preserve resume event contract and account for blocked pilot |
| `9109857` | 归档任务 B 的逐条结果、费用和独立集门禁 |

总决算、总状态与预算账本由本文件所在的收尾提交交付。
