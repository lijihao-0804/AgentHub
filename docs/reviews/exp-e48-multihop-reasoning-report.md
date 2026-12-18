# E4.8 多跳固定上下文推理复核：输入未持久化

## 判定

**`BLOCKED_FIXED_CONTEXT_NOT_PERSISTED`。** 本轮只读审计了 E4.7 `wave4-r6-20261218` 的本机持久化结果；没有模型调用、检索、重排或重算检索候选。由于 E4.8 的目标是固定同一份已交付上下文比较推理配置，不能从候选池、原始数据或排序模型重新构造上下文来代替原请求。

可复现审计入口：

```powershell
& .venv/Scripts/python.exe benchmarks/experiments/e4_rag_e2e/audit_e48_fixed_context.py
```

运行结果写入 [`context_audit.json`](evidence/exp-e48/context_audit.json)。JSON 只含状态、指标、字段计数和文件 SHA-256，不含请求、响应、检索文本或候选 ID。

## 本地持久化证据

审计覆盖 `.scratch/wave4-task2/r6-run/`、`.scratch/wave4-20261218/r6-job/`、`docs/reviews/evidence/exp-e47/`，以及 E4.7 的冻结范围、pool provenance、exposure 和 pool-verification 作业文件。未发现另一份包含该 run 固定输入的导出件。实际文件数量及摘要见审计 JSON。

发现：

- 100 条 R6b selector settled receipts 的 `content` 都是 `{"ids": [...]}`，其中 `ids` 元素全为整数排序索引。它们无法把选择映射回每跳候选的具体 ID 和文本。
- 历史诊断与新确认的 R6b trial 分别有 60 和 40 行；内容是指标、阶段计数、账单引用和延迟，不含模型请求消息或交付段落。
- run summary 声明 prompt/provider content 不写入 summary 或 trial 文件。pool provenance 保存候选池校验摘要和哈希，不保存请求时的有序候选内容。worker stdout 是摘要，stderr/status/events 不含可复原的请求上下文。
- 本次审计的正式产物中没有 `prompt/messages`、精确有序候选 ID、`admitted_chunk_ids` 或交付文本字段。工作区里其他 E4 检索产物对应其他 run/build；使用它们会变成重新检索/重排或跨 run 拼接，不能证明与 R6b 实际请求相同。

所以缺失的是将排序索引解释成固定输入所需的绑定：**逐题原始问题及精确渲染请求、每个 hop 的有序候选 ID/文本、选择后的有序 admitted snippets，以及最终发给 answer 模型的完整消息序列**。从原始 query 重跑向量检索、融合或 Qwen rerank 都会产生新候选，不能填补历史证据缺口。

## E4.7 R6b 基线覆盖

| Cohort | 样本与跳数 | F1 | EM | 可见证据召回 | 模型可见完整证据覆盖 |
|---|---:|---:|---:|---:|---:|
| `historical_diagnosis` | 60；40 个 3-hop、20 个 4-hop | 27.2% | 18.3% | 73.2% | 26.7% |
| `fresh_confirmation` | 40；全部 2-hop | 53.3% | 37.5% | 86.2% | 72.5% |

这些是 E4.7 R6b 的已报告结果，不是 E4.8 推理效果。E4.7 两个 cohort 的跳数不同，必须分 cohort 报告，不把 2-hop 确认结果外推为 3/4-hop 泛化。

## 输入可用后的目标协议

只有取得可验证的历史固定输入后才启动 E4.8：

1. 比较同一题、同一份冻结上下文的成对生成：`deepseek-v4.1-flash-1214`，temperature `0`；cot arm `enable_thinking=false, max_tokens=1024`，thinking arm `enable_thinking=true, max_tokens=1536`。
2. 保留两个既有 cohort：历史诊断 60 题（3/4-hop）和 fresh confirmation 40 题（2-hop）。每个 pilot cohort 都同时运行两臂，候选题和顺序在运行前冻结；每题两臂共享完全相同的原问题、上下文文本和证据顺序，指令差异限定为推理协议。
3. 全部 pilot、正式扩展和重试共用一个 **¥5 总 cap**，按物理调用记账；不按 arm/cohort 各自重置。pilot 先确认 token/费用投影，未达 cap 安全线不扩展。
4. 使用原 E4.7 逐题评分定义和 source-group 配对 bootstrap，分别报告两个 cohort 的 EM、F1、证据覆盖、token/cost 和失败/截断；报告相对 E4.7 的 R6b 结果时明确这是 generation-only 的配置差异。
5. 固定输入包须在任何模型 dispatch 前验证完整：保留原始消息序列、逐 hop 有序候选 ID 与文本、selector 输出映射、admitted 文本顺序、模型参数及输入 SHA-256。缺任一映射就停止，不通过新检索或重排补齐。

当前没有实现或启动 runner：输入包不完整，执行任何生成调用都无法满足固定上下文对照。`docs/reviews/evidence/exp-e48/context_audit.json` 是本轮审计证据，不是模型试验结果。
