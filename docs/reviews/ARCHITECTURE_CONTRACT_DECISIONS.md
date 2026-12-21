# D05 契约导出与装配检查

检查基于 `363dcffb86c820669c6a7dc371bb8e2ef6ef832b` 上的 D 阶段共享工作区，包含同期未提交的改动。保留两个现有导入入口。Memory 到期边界同步统一。

## 依赖图与冷导入

[A01 扫描器](../../scripts/architecture_dependencies.py) 的全量图有 104 条包间边，排除函数体和静态类型分支后有 100 条。两张图的最大强连通分量均为 14，Core 与 Evaluation 均在环外，Core 到其他业务包、Knowledge 到 Apps 的直接导入均为 0。包级图仍有以下两组双向依赖。

| 入口 | 独立解释器实际加载的对端 | 反向引用 |
| --- | --- | --- |
| `model_gateway.gateway` | `observability` 包及其 `contracts`、`noop`、`timing` | [cited_chunks.py](../../packages/observability/cited_chunks.py) 读取 `model_gateway.contracts.ModelMessage` |
| `memory.store`、`memory.rendering` | `agent_runtime` 包、`context` 包、治理兼容入口及实现叶模块 | Runtime 使用 Memory 的选择、渲染、准入契约和提取任务模型 |

包级双向引用没有在这些入口形成相互初始化。每次冷导入都在独立进程读取实际导出，避免其他测试预热模块。测试不锁定模块总数。静态扫描能发现函数内的普通导入，不能穷举运行时拼接的模块名。

## Gateway 与 Observability

[网关](../../packages/model_gateway/gateway.py) 接受 `TraceSink`，通过 `TraceSpan.end` 结束记录。[空实现](../../packages/observability/noop.py) 用于未装配或启动记录失败的情况。[计时包装](../../packages/observability/timing.py) 使用请求上下文汇总时长和回执计数，不提交业务事务，也不决定扣费或重试。这两个具体实现只依赖标准库或观测协议，保留在当前边界内。

[应用装配](../../apps/agent_run_composition.py) 显式选择 `ProductionTraceSink`。观测包有按名称解析的兼容导出，网关不应经包根请求生产 Sink、指标或 Run 查询服务。反例是把生产 Sink 作为网关默认值，或者让异常消息进入日志。冷导入测试拒绝加载这些实现，故障测试让 Sink 抛出含合成标记的异常，检查只调用一次、仍能结束空 span 且日志没有标记。该测试不证明任意自定义 Sink 都能脱敏。

## Memory 与 Runtime

[兼容入口](../../packages/agent_runtime/memory_governance.py) 直接导出[同一份数据类和函数](../../packages/agent_runtime/context/memory_governance.py)。[存储层](../../packages/memory/store.py) 在工作区、Agent、所有者分区、状态和有效期过滤后检查敏感内容和范围，再进入语义评分。[渲染层](../../packages/memory/rendering.py) 负责转义及格式化。治理函数不持有会话、授权或派发能力。反例是从兼容入口加载执行图，或复制过滤函数后独立修改范围规则。测试检查冷导入和对象身份。

**到期反例**　固定同一个 UTC 时刻，原治理函数接受恰好到期的记录，生产 SQL 已将其过滤。治理函数现与 SQL 采用相同的右端开区间，到期即拒绝。[等时刻测试](../../tests/unit/test_memory_governance.py)覆盖该差异。冻结快照按原 ID 和已有哈希重读，不能据新选择的过滤推断历史重放已重新授权。

另外两处涉及持久化的依赖需单独看待。[Memory 服务](../../packages/memory/service.py) 只查询同工作区的 `Agent.id`。[Run 完成事务](../../packages/agent_runtime/runtime_service.py) 在允许线上副作用、成功、有线程、已装配写队列且无试点预算时写入唯一的 `MemoryExtractionJob` 派发意图。它没有经治理函数写入记忆内容。评测装配禁用记忆触碰，保留[评测隔离测试](../../tests/unit/test_evaluation_memory_composition.py)。

## 回归入口

[契约短测](../../tests/unit/test_arch_contract_exports.py) 同时检查 Core Auth 与 Settings、Knowledge、Tools、Memory、Gateway 和观测导出。认证路由由 [Apps](../../apps/api/routes/auth.py) 选择 Control Plane 实现。若兼容导出把实现带回 Core，或 Knowledge 在函数体内导入 Apps，全量图检查会失败。

```powershell
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider -q tests/unit/test_arch_contract_exports.py tests/unit/test_memory_governance.py
```
