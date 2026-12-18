# AgentHub Wave 5 终极闭环审阅汇总

研究分支 `exp/e4-rag-e2e`，从已审阅基线 `385814b` 开始。本轮实验保留生产默认和历史证据。

| 方向 | 前后指标与限制 | 验收 |
|---|---|---|
| Saga V2 | Wave 4→V2 DEV 88→92/120，T4 9→14/16，T2 7/16 持平，最终订单错配 9→4，Oracle 认可补偿 0→6。相比正式联合基线 89/120，案例配对 Δ +2.50 pp，95% CI [−5.00,+10.00] pp，p=0.67041016。Guard 误拦为 0。 | 安全和显著性门禁均未通过；独立集 NOT_RUN。[报告](exp-e35-saga-v2-report.md) |
| Hybrid V3.1 | 180 条新轨迹，与两份旧集结果 ID、来源案例、业务实例零重叠。模板族复用涉及 84 条、7 个模板族。同批 V3→V3.1，FPR 6→8/53，FNR 7→4/118，失败召回 47→45/53，覆盖 171→170/180。 | 未达双目标。FPR Δ +3.77 pp [0,+11.11]，FNR Δ −2.54 pp [−6.12,0]。[报告](exp-e16-hybrid-v31-report.md) |
| E4.8 | E4.7 历史高跳 R6b 可见完整证据覆盖 26.7%，新 2-hop 组为 72.5%。审计 100 条选择回执与试验记录，只有排序索引，缺少可证明的有序选段与生成上下文。 | BLOCKED_FIXED_CONTEXT_NOT_PERSISTED；没有生成或重排调用。[报告](exp-e48-multihop-reasoning-report.md) |
| LangGraph | 历史日志 17 个未注册类型，使用逐符号白名单。隔离 PG 用旧序列化器写入，再用新适配器恢复，专项恢复未产生相关告警。 | 5 项序列化单测和 1 项严格 PG 恢复测试通过。[测试](../../tests/integration/test_langgraph_checkpoint_serde_restore.py) |

## 实际预算

| 阶段 | 物理调用 | Prompt tokens | Completion tokens | 估价 CNY |
|---|---:|---:|---:|---:|
| Saga DEV Pilot | 86 | 151,674 | 5,018 | 0.343492 |
| Saga DEV 余量 | 470 | 841,827 | 29,370 | 1.918614 |
| Hybrid Pilot | 20 | 6,734 | 966 | 0.021196 |
| Hybrid 余量 | 76 | 26,030 | 3,621 | 0.081028 |
| **总计** | **652** | **1,026,265** | **38,975** | **2.364330** |

全部结算，无未确认锁款。¥20 上限剩余 ¥17.635670，未触发 ¥16 告警和 ¥18 停止派发。模型为 `deepseek-v4.1-flash-1214`，T=0，关思考。Saga 上限 2048，Hybrid 上限 128。[主账本](evidence/exp-master-budget-ledger.json) · [Saga 逐笔](evidence/exp-e35/saga_v2_billing.json) · [Hybrid 逐笔](evidence/exp-e16/v31_billing.json)

## 提交与验证

- `3a2ed62` 固定历史检查点精确白名单与严格恢复测试，先于依赖该适配器的 Saga 构建冻结。
- `121e990` Saga V2 续接、独立补偿审计和 3 条完整 T4 的真实 PG conformance。
- `e7eb1a6` Saga V2 正式 DEV 和确认门禁结果。
- `2c23571` Hybrid V3.1 与新的冻结评测范围。
- `0cf2307` E4.8 固定输入阻塞审计。
- `28e1473` Hybrid V3.1 实跑结果与回归夹具。

收尾提交可从本文 Git 历史定位。相关单测 818 passed、3 skipped。Saga 确定性 PostgreSQL 3 条真实平台链路 PASS，另有 2 项 Saga PG 集成回归通过。E2.5 的 4 项真实 PG 集成及 LangGraph 1 项真实严格恢复通过。Ruff 全仓通过。单测首轮发现旧测试替身未实现持久化 Run 复读所需的 `session.get`，修正夹具后复跑通过。
