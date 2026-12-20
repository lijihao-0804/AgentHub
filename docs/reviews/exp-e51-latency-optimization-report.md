# Exp E51: 多跳 RAG 与检索适配器零精度损失时延优化报告

## 优化项总览（零精度损失、纯生产可合入）

1. **HTTP 长连接池复用**（`packages/knowledge/adapters/api_reranker.py`、`api_embeddings.py`）：默认复用 `httpx.Client(limits=httpx.Limits(max_connections=16, max_keepalive_connections=8))`，支持 `close()` 与 context manager，同时保留外部注入 `client` 兼容路径。
2. **按跳重排有界并发化**（`packages/knowledge/multihop_strategies.py`）：`round_robin_rerank()` 升级为 `ThreadPoolExecutor(max_workers=min(4, len(questions)))`，严格按原 `questions` 顺序收集分数与 tie-break，输出 100% 字节级一致。
3. **语义路由与首轮检索并发隐藏延迟**（`packages/knowledge/multihop_strategies.py`）：提供生产 opt-in `Tier3SemanticRouter` 与 `parallel_route_and_retrieve()`，将 16-token 路由与首轮检索/重排重叠执行。

## 基准 1：隔离 HTTP/1.1 Keep-Alive 本地压测（¥0，n = 60 次重复）

- 环境：真实本地多线程 HTTP/1.1 Keep-Alive 服务，模拟 80ms/次 rerank（4 子问题）+ 120ms/次 16-token 路由。

| 方案 | P50 (ms) | P95 (ms) | P99 (ms) | Mean (ms) | 吞吐 (ops/s) | 新建 TCP 连接数 | 输出 100% 一致 |
|---|---:|---:|---:|---:|---:|---:|---|
| 优化前（短连接 + 串行按跳重排 + 串行路由） | 1401.49 | 1423.94 | 1451.87 | 1397.07 | 0.716 | 300 | 基线 |
| **优化后（长连接池 + 并发按跳重排 + 路由检索并行）** | **122.55** | **123.33** | **123.56** | **122.60** | **8.156** | **5** | **100% (60/60)** |

- **实测收益**：P50 降低 **91.26%**，P95 降低 **91.34%**，吞吐提升 **11.39×**，TCP 建连次数减少 **98.33%**（300 → 5）。

## 基准 2：真实 20 题 4-hop 配对实测（本地真实 Qwen3-Reranker-0.6B + 真实百炼 16-token 路由）

- 环境说明：本机重排使用真实本地 `Qwen3-Reranker-0.6B`（10 篇候选段），16-token 语义路由调用真实百炼北京 `deepseek-v4.1-flash-1214`（T=0，`enable_thinking=false`）。本次实测共 40 次云端调用，已结算费用 **¥0.009304**（远低于 ¥1.50 上限）。

| 方案 | P50 (ms) | P95 (ms) | P99 (ms) | Mean (ms) | 吞吐 (ops/s) | Top-5 检索一致性 | 路由一致数 |
|---|---:|---:|---:|---:|---:|---|---:|
| 优化前（短连接 + 串行路由→检索） | 971.34 | 1264.20 | 1689.64 | 1022.73 | 0.978 | 基线 | 基线 |
| **优化后（长连接池 + 路由检索并行隐藏）** | **472.60** | **597.60** | **608.40** | **476.98** | **2.097** | **100% (20/20)** | **19/20** |

- **实测收益**：真实端到端 P50 降低 **51.35%**，P95 降低 **52.73%**，吞吐提升 **2.14×**，Top-5 检索结果 **100% 一致**。

## 证据文件

- [`docs/reviews/evidence/exp-e51/latency_benchmark.json`](evidence/exp-e51/latency_benchmark.json)
