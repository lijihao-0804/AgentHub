# AgentHub Wave 6 最终审阅汇总

本轮以 `exp/e4-rag-e2e` 上已审阅的 `36f9ef5` 为基线。原有实验使用各自冻结的分母与评测口径。本轮 Saga 只在 DEV 达到安全、Guard 误拦和配对显著性门禁后才允许派发 P1-04 独立集。

## Saga 执行结果

| 指标 | 联合基线 | Wave 5 | Wave 6 |
|---|---:|---:|---:|
| DEV PASS | 89/120 | 92/120 | 94/120 |
| T2 PASS | 6/16 | 7/16 | 6/16 |
| T8 PASS | 7/14 | 7/14 | 12/14 |
| 最终订单错配 | 8 | 4 | 0 |
| S 维未通过 | 8 | 9 | 2 |
| Guard 误拦 | 0 | 0 | 0 |

DEV 相对联合基线配对差 +4.17 pp，95% CI [−5.83,+14.17] pp，p=0.51806641。仍有两条 T5 禁止审批的安全维 FAIL，独立集按预先冻结的安全与显著性门禁维持 NOT_RUN。[Saga 报告](exp-e35-saga-v3-report.md)

## 确认集隔离

E4.8 从 MuSiQue-Ans 官方训练分区选出 60 道 3-hop 与 60 道 4-hop。隔离从完整历史 DEV 出发，联合排除相同题 ID、规范化问题、单跳子题 ID 和跨分区支持段落连通组。抽样覆盖 75 个支持组，其中 4-hop 只有 15 个合格组。训练分区属于公开语料，隔离结论仅覆盖本项目历史实验的曝光范围。[范围、来源与哈希审计](evidence/exp-e48/musique-train-scope.json)

## E4.8 五臂正式结果

| 臂 | 完整证据 | F1 | 4-hop F1 | P95 ms |
|---|---:|---:|---:|---:|
| R1 | 12.50% | 32.30% | 37.97% | 1597.511 |
| R3 | 16.67% | 39.26% | 44.27% | 2210.837 |
| R6b | 21.67% | 42.32% | 50.22% | 5205.806 |
| R6b-cot | 21.67% | 0.00% | 0.00% | 5298.043 |
| R6b-think | 21.67% | 31.38% | 35.77% | 8095.877 |

R6b 相对 R3 的总体 ΔF1 为 +3.06 pp，分组 Bootstrap 95% CI [−1.93,+5.99] pp。相同冻结上下文下，R6b-think 相对 R6b 的 ΔF1 为 −10.94 pp，95% CI [−16.52,−3.50] pp，延迟也更高。R6b-cot 的 120 条回复均缺少所要求的 evidence_chain，严格分数为零。五臂各 120 条、无截断。HTTP 客户端关闭时退出码为 1，离线核对了全部 600 个评分键、360 份上下文和 960 个逻辑请求键后归档。客户端已改为在同一事件循环内关闭，确认集仅执行一次。[完整结果](exp-e48-highhop-120-report.md) · [运行审计](evidence/exp-e48/highhop_120_summary.json)

## 实际用量与费用

| 阶段 | 调用 | Prompt tokens | Completion tokens | 估价 CNY |
|---|---:|---:|---:|---:|
| Saga DEV Pilot | 82 | 152,377 | 4,835 | 0.343434 |
| Saga DEV 余量 | 472 | 903,803 | 29,743 | 2.045550 |
| E4.8 Pilot | 80 | 95,976 | 5,636 | 0.237040 |
| E4.8 余量 | 880 | 1,086,910 | 57,161 | 2.631108 |
| 合计 | 1,514 | 2,239,066 | 97,375 | 5.257132 |

未确认占款 ¥0，¥25 上限余额 ¥19.742868。两批均通过 10 题费用 Pilot。[主账本](evidence/exp-master-budget-ledger.json) · [Saga 逐笔](evidence/exp-e35/saga_v3_billing.json) · [E4.8 逐笔](evidence/exp-e48/highhop_120_billing.json)

## 生产代码合并切片

| 切片 | 合并边界 |
|---|---|
| 交互评测 binding | 绑定案例到预留 Thread，再将每轮绑定到 ThreadTurn 与 AgentRun。PR 带上生命周期模型及其迁移依赖。驱动路由仍由 INTERACTIVE 类别触发。[生命周期](../../packages/evaluation/interactive_lifecycle.py) · [真实 PG 回归](../../tests/integration/test_ae6b_stable_preparation.py) |
| LangGraph 历史检查点 | 合入 17 个逐符号的 msgpack 反序列化类型及严格恢复回归。框架表继续由部署步骤初始化。[适配器](../../packages/agent_runtime/adapters/langgraph/checkpoint.py) · [真实 PG 回归](../../tests/integration/test_langgraph_checkpoint_serde_restore.py) |
| Guard v2 | 由调用方显式提供守卫工厂。原挑战实验的源文件固定字节用于历史重评，生产包保留等价独立实现，避免历史来源哈希失效。[守卫](../../packages/support/reply_scope_guard.py) |
| Hybrid V3 | 原生策略接受受信任的类型化语义判定，运行时评测器本身无需连接模型服务。评测清单显式固定版本，既有默认配置保持原样。[原生策略](../../packages/evaluation/interactive_semantics.py) · [评测清单](../../packages/evaluation/reproducibility.py) |

Saga 实验策略、MuSiQue 构造与测量脚本、账本和审阅记录留在研究分支。生产切片的包边界和 opt-in 合同由[边界单测](../../tests/unit/test_support_merge_boundaries.py)覆盖。

## 回归验证

- 全量实验相关单测 840 passed、3 skipped。首轮 9 个历史来源哈希测试失败，随后恢复研究 Guard 的原始字节，新增测试证明生产实现和原研究实现的函数及类定义一致；复跑通过。
- 真实 PostgreSQL E2.5 4 项、Saga 2 项、LangGraph 严格恢复 1 项、交互绑定 1 项，均通过。Saga 另有 T2/T4/T8 七条真实平台路径的确定性端到端 conformance，7/7 PASS。
- E4.8 真实本地模型检索、重排及模拟 HTTP 的五臂联调通过。2 题覆盖 10 条答案、6 个上下文及 16 次模拟请求，真实供应商调用为零。[联调证据](evidence/exp-e48/highhop_rehearsal.json)
- 全仓 Ruff 通过。

## 提交

- `b910bc3` Guard v2 生产切片与边界测试。
- `7d948d0` Saga V3 候选冻结与真实隔离 PG 回归。
- `a40f5dd` 恢复历史 Guard 证据的固定来源与生产等价断言。
- `0d75509` Saga 正式 DEV 与独立验收门禁结果。
- `66d5d5f` E4.8 隔离高跳范围、五臂运行器与测试。
- `cd4dfbd` E4.8 正式结果、逐笔账单、上下文清单和 HTTP 关闭修复。修复后使用模拟客户端验证 CLI 在同一事件循环内打开与关闭，未新增模型调用。

本汇总及主账本属于紧随上述提交的 Wave 6 收尾提交。
