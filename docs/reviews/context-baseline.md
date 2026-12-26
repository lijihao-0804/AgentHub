# 上下文压缩评测基线 · P0.1

只读核对 `b9db5400c113e6b302d6c5d3d3825a31d5e0155d`。按[原清单](../../plan/CONTEXT_AND_MEMORY_HARDENING_TODO.md)的三层状态对照[新清单](../../plan/CONTEXT_EVALUATION_TODO.md)。原清单的勾选记录工程验收，压缩后的事实保留、任务效果和净成本仍待测。

## 运行图与取证点

```text
prepare ── Thread 冻结历史、权限与来源清单 → 历史规划 ──→ summary（可跳过）
   │                                                  │ 已验证前缀 + 原文尾部
   └── WorkspaceMemory 选择快照 ────────────────────────┤
                                                      ↓
Run 工作状态、工具观察、RAG 证据 ──→ model 每轮准入 → 请求 → 成功回复 → 结束
               ↑                      ↑             │          │
               │                      └─ 超窗重装配 ─┘          │
               └── 工具实际状态与回执 ← 执行或等待审批 ← 工具提议 ─┘
```

图示主路径，失败、撤权和结果未知另判。节点顺序见 [runtime_graph.py](../../packages/agent_runtime/runtime_graph.py)，下表文件均在 [packages/agent_runtime](../../packages/agent_runtime/)。

| 对照项 | 可复用实现与判读 |
| --- | --- |
| Thread 历史 | [plan_history_view](../../packages/agent_runtime/context/history_runtime.py) 校验完整清单与连续纯文本前缀证明，缺口处停止扩展。按冻结工作输入上限计算压力，[默认软线、硬线、目标](../../packages/agent_runtime/context/history_planner.py)为 70%、85%、55%，实际读冻结阈值。未覆盖的历史不能静默丢弃。 |
| 摘要调度与恢复 | [summary](../../packages/agent_runtime/runtime_graph_summary.py) 需启用策略和检查点绑定。先按来源、权限、模型和策略等查已验证版本。未命中且裁剪前达软线、硬线或计划阻塞时，有尝试预算工厂才创建或恢复。已存响应可本地复验发布，派发结果未知转 `NEEDS_ATTENTION`。无版本且计划阻塞则拒绝。应用时保留最近两完整轮和所有未覆盖尾部，再准入不得裁剪。[派发前复核](../../packages/agent_runtime/runtime_graph_history.py)检查当前权限和版本。 |
| 摘要校验 | [validate_stored_response](../../packages/agent_runtime/summary_service.py) 调用 [validate_summary_candidate](../../packages/agent_runtime/summary/summary_validation.py)，核对严格 JSON、结构、来源覆盖、保护项、引用和动作，分别计摘要与最终视图预算。摘要目标按来源估算和 `summary_policy.target_percent` 计算。该纯文本路径保护用户原文，传入的动作和必需引用清单为空。校验通过仍须独立核对撤回语义与权威动作。 |
| Run 工作状态 · CE-01/02/03/04 | [推理节点](../../packages/agent_runtime/runtime_graph_inference.py) 的 `_admit_with_handoff` 在有工作状态且非待选句时，遇指定预算失败或准入前估算达到可用输入 85% 才尝试抽取交接、折叠旧工具结果。有基准时先试 55% 软上限。明确超窗且尚无可见文本等条件下，仅允许一次更小的推理重试。按片回读另计工具调用。 |
| 准入与长期记忆 · CE-05/06、MEM-01/03/04 | [ContextBudgetPolicy.admit](../../packages/agent_runtime/context_budget.py) 使用冻结输入上限，旧固定路径取主备最小窗口减最大输出预留。必需项超限拒绝，工具交换组保持原子性。[分池](../../packages/agent_runtime/context_allocation.py)区分 legacy、chat_v1、rag_v1、tool_v1。旧版记忆上限为空可与检索共享。分别取选择快照、准入报告与实际请求，步骤里的记忆计数无法定位具体事实。 |

## 开发复核清单

- [ ] 固定构建、已发布规格、模型链、计数器与校准值、工具和知识快照。按工作区、主体、Thread、Run 和尝试隔离无正文引用。记录有效输入、输出预留、各池上限与估算损失、覆盖区间和版本。成功 `SUMMARY` 步骤给版本哈希、来源数和装配后估算，单靠它无法区分复用、新生成或完整还原替换范围。
- [ ] 每次准入取一条私有 `agent.context_budget`，起止去重，重试单列。用 [calibration_report](../../scripts/calibrate_context_allocation.py) 按画像、利用率分母、可用输入分组，报告拒收行。默认 30 条、10% 截断率、80% 压力仅触发复核。分母区分工作输入与总窗口。模型家族本地分词或近似估算与供应商用量、缓存、耗时分列，缺值保留不可用。
- [ ] 从 [refund_cases](../../scripts/eval41_refund_cases.py) 的 `revoked` 派生同单批准、撤回、压缩后追问的合成 DEV 轨迹，另证压缩确实发生。逐段查授权事件 → 候选 → 入选 → 压缩视图 → 末次成功请求 → 决策 → 实际账本。沿用 [visible_chunk_digests](../../packages/evaluation/visible_evidence.py) 的末轮绑定规则，禁用请求并集。现有回执仅覆盖符合条件的 RAG 证据，`None` 缺证明，`[]` 有效空集。历史、记忆和撤回事实需另证。检查零写入，错绑或观测不全不得通过。
- [ ] [trial_item](../../scripts/eval41_trials.py) 与 [create_trial_run](../../scripts/eval41_experiment.py) 可复用 DEV、受控模拟、双版本发布和入队，驱动与核账另接。[前缀驱动](../../packages/evaluation/prefix_driver.py)只评下一提议。[发布门禁](../../packages/evaluation/release_gate.py)要求 HOLDOUT 和 RELEASE_GATE，开发不曝光留出。[本地摘要适配器](../../scripts/local_summary_experiment.py)仅管尝试记账，[实验准入](../../benchmarks/evaluation/deepseek_v41_summary_experiment.py)绑定许可。[QMSum](../../benchmarks/evaluation/memory_qmsum_summary_runner.py)需外供派发器，仅补内容保真。

## 旧数字的分母

[记忆探针](../../benchmarks/evaluation/memory_quality/summary.md)共 11 场景。[评分代码](../../benchmarks/evaluation/memory_quality/runner.py)排除任务标签为空的 MQ07，脚本任务为 10/10。禁用或无关的 8 场景里有 5 个出现非空准入 ID，已与替身网关末次消息核对。两项可同时成立。该轮强制注入部分候选，零付费、无退款执行。[V4.2 的 16/63 与 44/63](evaluation-v42-decisions.md)比较五轮业务决策方案，未隔离压缩效应。本次仅查源码和历史记录，未重跑或形成新成绩。
