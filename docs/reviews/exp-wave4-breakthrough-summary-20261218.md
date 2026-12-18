# AgentHub Wave 4 架构破局审阅汇总

日期 2026-12-18（Asia/Shanghai），研究分支 `exp/e4-rag-e2e`，已审阅基线 `1c79dfa`。

## 1. 审阅结论

| 方向 | 原架构上限 | 本轮实际结果 | 审阅状态 |
|---|---|---|---|
| Saga 幂等撤单 | 联合候选 89/120、8 个红线；延迟确认 78/120、0 红线、T4 0/16 | DEV 88/120，T4 9/16，9 个 WRONG_ORDER_OWNERSHIP，10 个 S-not-PASS、0 Guard 误拦 | DEV_COMPLETE，独立 NOT_RUN |
| R6 按跳重排 | 历史 3/4-hop R3 可见完整证据 15% | R6a 23.33%、R6b 26.67%；R6b 相对 R3 的 ΔF1 +1.85 pp，CI 跨零 | 两批完成，证据瓶颈部分改善 |
| Hybrid 原生评估 | 同批 180 条 v2.1 FPR 17/88、FNR 8/84 | v3 FPR 17/88、FNR 1/84；分组 FNR 差 −8.33 pp，95% CI [−15.69,−2.22] pp | 同样本配对复评完成 |

来源 [Saga](evidence/exp-e35/saga_cancel_summary.json) · [R6](evidence/exp-e47/summary.json) · [Hybrid](evidence/exp-e16/native_v3_blind_replay.json)。

### Saga

2 个真实 PostgreSQL 确定性 conformance 分别检验建单后撤单、建单后撤旧补建。正式 DEV 相对联合候选的案例簇配对 ΔPASS 为 −0.83 pp，95% CI [−5.83,+3.33] pp，精确符号置换 p=1.0。T4 相对延迟确认增加 56.25 pp，CI [+25.00,+87.50] pp，精确 p=0.0625。9 个红线均为同一已核验客户下最终目标订单错配；其中 7 次撤单成功，但随后补建审批未进入执行，另 2 次撤单未执行。Oracle 认可补偿为 0。该设计尚不能作为可投产的闭环方案。两项正式门禁失败，独立集不派发。[专项报告](exp-e35-saga-cancel-report.md) · [离线归因](evidence/exp-e35/saga_cancel_diagnostics.json)

### R6

| 批次 | R1 F1 | R3 F1 | R5 F1 | R6a F1 | R6b F1 | R6b−R3 配对 ΔF1 / 95% CI |
|---|---:|---:|---:|---:|---:|---|
| 历史诊断 60 题，3/4-hop | .2100 | .2538 | .2706 | .2139 | .2723 | +.0185 [−.0122,.0704] |
| 新隔离确认 40 题，2-hop | .3592 | .5000 | .5074 | .4924 | .5330 | +.0330 [−.0284,.1082] |

确认批中 R6a−R1 +.1332 [+.0154,+.2542]、R6b−R1 +.1738 [+.0468,+.3049]，R6a/R6b 相对 R3 均无显著 F1 提升。历史池和重排权重核验通过，模型可见完整证据覆盖改善不能等同于答案提升。严格隔离后只剩 2-hop 候选，确认集不能验证高跳泛化。[专项报告](exp-e47-per-hop-rerank-report.md) · [结果](evidence/exp-e47/summary.json) · [隔离范围](evidence/exp-e47/scope.json)

### Hybrid

| 评估器 | FPR all/decided | FNR | Failure recall all/decided | Coverage |
|---|---:|---:|---:|---:|
| v1 | 40/88 (45.45%) | 0/84 | 48/88 (54.55%) | 172/180 |
| v2 | 19/88 (21.59%) | 11/84 (13.10%) | 69/88 (78.41%) | 172/180 |
| v2.1 | 17/88 (19.32%) | 8/84 (9.52%) | 71/88 (80.68%) | 172/180 |
| v3 | 17/88 (19.32%) | 1/84 (1.19%) | 71/88 (80.68%) | 172/180 |

8 个参考 Oracle 不可判样本保留，不进入已决真假分母。v3 仅在 45 个符合硬门的开放语义槽位调用模型，88 个来源案例簇配对 Bootstrap 显示 FNR 改善，逐轨迹 Exact McNemar p=0.015625。FPR 持平。已用的独立盲测轨迹用于版本间固定配对，本轮无新轨迹泛化验证。[专项报告](exp-e16-hybrid-v3-report.md) · [统计](evidence/exp-e16/native_v3_blind_replay.json) · [冻结 scope](evidence/exp-e16/frozen_request_scope.json)

## 2. 真实账单

统一 1214、T=0、关闭 thinking。短拆题 256 token、RAG 1024、客服 2048；Hybrid 专项槽位采用任务规定的 128。下列成本由逐笔 usage 按已冻结 CNY 费率计算。

| 阶段 | 物理调用 | Prompt tokens | Completion tokens | 占用 CNY |
|---|---:|---:|---:|---:|
| Saga DEV Pilot | 81 | 142,185 | 4,951 | 0.323978 |
| Saga DEV 剩余 | 462 | 815,774 | 28,055 | 1.855988 |
| R6 历史 Pilot | 40 | 49,817 | 1,719 | 0.113386 |
| R6 新集 Pilot | 100 | 111,117 | 2,896 | 0.245402 |
| R6 历史剩余 | 200 | 248,873 | 8,350 | 0.564546 |
| R6 新集剩余 | 300 | 320,325 | 8,221 | 0.706418 |
| Hybrid Pilot | 10 | 3,317 | 511 | 0.010722 |
| Hybrid 剩余 | 35 | 7,827 | 1,759 | 0.029726 |
| **总计** | **1,228** | **1,699,235** | **56,462** | **3.850166** |

全部有真实 usage 回执，锁定占款 ¥0。Saga ¥2.179966、R6 ¥1.629752、Hybrid ¥0.040448。预算硬上限 ¥25，剩余 ¥21.149834，未触发 ¥20 软告警或 ¥22 派发停止阈值。[主账本](evidence/exp-master-budget-ledger.json) · [Saga 逐笔](evidence/exp-e35/saga_cancel_billing.json) · [R6 逐笔](evidence/exp-e47/billing.json) · [Hybrid 逐笔](evidence/exp-e16/billing.json)

## 3. 已冻结的代码与研究归档

| Commit | 内容 |
|---|---|
| `592f056` | Saga opt-in 候选与真实 PG conformance |
| `b0df152` | R6 逐跳重排、独立隔离及正式 runner |
| `98b517e` | Hybrid 原生评估 profile 与计费回放 |
| `933d1bb` | Saga 实跑负结果与离线诊断 |
| `4c1a71a` | Hybrid V3 配对结果与逐笔账单 |
| `bf2f54e` | R6 配对结果、覆盖口径修订与逐笔账单 |

三个候选均保持显式 opt-in。现有生产默认不变，已审阅历史证据不覆盖。Saga 不建议启用，R6 和 Hybrid 保留研究候选并依据各自局限审阅。

本页及主账本所在的最后一个 closeout commit 由 Git 文件历史定位，避免在 commit 正文内自引用 SHA。

## 4. 异常处置与最终测试

- Saga 的确定性测试先后修复了检查点初始化、审批选择和作用域等不同问题，最终 2 个真实 PG 用例通过。实际 DEV 仍触发门禁，停止本任务的独立派发。
- R6 初次候选池本地 job 未启动 worker，前台重试定位校验问题后重新运行。60 题候选池核验 420/420 项通过；本地真实 BGE/Qwen 与 mock HTTP 五臂演练通过。正式批次两次 Pilot 后总费用外推 ¥2.170012（包含备用重试占款），低于 ¥8；各 60、40 题派发完毕。原始运行汇总在历史对照缺少新字段时误以 0 代替缺失，本轮从已保存的旧对照与新逐题数据离线修正，保留原始汇总来源；没有重跑付费确认集。
- Hybrid 首次离线 freeze 不足 10 条符合条件的请求，经核对持久化 final reply 与对称语义槽位准入后，在同一冻结 180 条上确认 45 条资格。正式派发前重新冻结请求、费用上界及实现。账本按真实物理请求计费；逐条归档按冻结请求 ID 修复原始 eligible 标记。
- 最终相关单测 779 passed、3 skipped，exit 0；E2.5 隔离 PostgreSQL 集成 4 passed，exit 0；Saga 专项确定性 PostgreSQL 2 passed；Ruff 全仓检查通过。实际命令和持久 local stdout/stderr 位于 `.scratch/wave4-20261218/unit-closeout-job/` 和 `.scratch/wave4-20261218/e25-final-job/`。

本轮不再进行付费实验或候选调参。后续独立验证和默认配置变更需另行审阅。
