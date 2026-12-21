# Agent Runtime 模块边界（RT-08）

应用层继续从 [runtime.py](runtime.py) 导入 `AgentRunService`。新增实现应直接导入下表中的子模块。各子包的 `__init__.py` 只声明模块清单，避免导入一个工具时连带初始化整个运行图。

| 子包 | 职责 | 主要入口 |
| --- | --- | --- |
| [graph](graph/) | 运行排队、执行租约、工具结果分流与制品读取 | `queue`、`execution_lease`、`tool_offload`、`tool_artifacts` |
| [domain_hooks](domain_hooks/) | 论文引文与句子选择、客服事实约束、试点预算 | `paper_quotes`、`paper_sentences`、`domain_prompts`、`support_facts`、`support_pilot_budget` |
| [context](context/) | 历史转录和规划、记忆有效性、上下文校准及压缩 | `history_transcript`、`history_planner`、`history_runtime`、`memory_governance`、`context_calibration`、`micro_compact`、`kv_prefix`、`status_bar` |
| [summary](summary/) | 摘要作业契约、状态迁移、提示词、源身份与输出校验 | `summary_contracts`、`summary_state`、`summary_prompt`、`summary_source`、`summary_validation`、`summary_prewarm`、`experiment_permit` |
| [streaming](streaming/) | 持久事件、唤醒通知、进程内订阅及 SSE 编码 | `event_store`、`event_wakeup`、`stream_hub`、`sse` |

运行入口、图节点、发布与冻结逻辑、ORM 模型和服务编排仍在包根。框架适配器仍由 [adapters/langgraph](adapters/langgraph/) 管理。执行租约通过事件存储写入终态；跨进程唤醒只通知读取方重新读取持久事件。历史规划和摘要校验保留各自的数据契约。分包本身不会启用任何候选策略。

## 导入和持久化兼容

根目录保留 28 个旧路径，文件只做具名导入并声明 `__all__`。例如，旧的 `packages.agent_runtime.summary_state.SummaryJobStatus` 和新的 `packages.agent_runtime.summary.summary_state.SummaryJobStatus` 指向同一枚举。需要替换函数依赖时，应在使用方查找该符号的模块中打补丁。兼容文件和实现文件不是同一个模块对象。

* 保留 `packages.agent_runtime.frozen.FrozenAgentSpec` 的定义路径及 `runtime` 的历史导出。不要为了目录调整扩大 [检查点反序列化白名单](adapters/langgraph/checkpoint.py)。
* 本次迁移不改变图节点名、检查点通道、线程标识、命名空间、转录版本、摘要身份和数据库结构。迁移后的新类型路径不能直接假定为旧进程可读的持久化格式。
* [兼容测试](../../tests/unit/test_rt08_runtime_packages.py) 使用迁移前生成的合成 msgpack 数据，验证原有白名单能够恢复冻结规格、模型计划和消息。该测试不涵盖真实 PostgreSQL 断点续跑。

## 离线实验边界

[本地摘要实验适配器](../../scripts/local_summary_experiment.py) 负责把模型尝试接到离线实验账本。服务导入只需要 [许可类型与作用域校验](summary/experiment_permit.py)。只有显式使用本地许可并通过运行范围校验后，才会加载独立脚本。部署镜像缺少脚本时，该实验路径会在派发前失败。普通运行无需安装脚本或改动服务配置。

记忆存储和渲染仍使用 `context.memory_governance`。运行预算账本和评测仍使用 `domain_hooks.support_pilot_budget`。二者属于生产依赖。历史基准脚本继续使用原导入路径。
