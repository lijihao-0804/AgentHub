# Exp E52: AgentHub 后端全链路性能优化实测报告（Real PostgreSQL + Redis）

- **日期**：2026-12-20
- **实验分支**：`exp/e4-rag-e2e`
- **外部大模型调用**：0 次（费用 **¥0.00**）
- **实测环境**：真实 PostgreSQL (`127.0.0.1:5432/agenthub_e25_test`) + 真实 Redis (`127.0.0.1:6379/0`)
- **基准脚本**：`benchmarks/experiments/e5_backend_concurrency/exp_e52_backend_benchmark.py`
- **原始证据 JSON**：`docs/reviews/evidence/exp-e52/backend_benchmark.json`

---

## 1. 优化内容总览

1. **数据库连接池生产化加固**（`packages/core/database.py`、`packages/core/config/settings.py`、`apps/api/app.py`）
   - 在 `Settings` 与 `create_database()` 中新增可配置连接池参数：`db_pool_size=10`、`db_max_overflow=20`、`db_pool_timeout=3.0`、`db_pool_recycle=1800`、`db_command_timeout=30.0`。
   - 严格方言隔离：仅对 `postgresql+asyncpg://` 传递 `connect_args={"command_timeout": ...}` 及 `QueuePool` 参数；`sqlite` 路径保持最小参数集，兼容既有单测与 `create_database(database_url)` 签名。
2. **Celery Worker 进程级持久化 Event Loop 与 DB 连接池复用**（`apps/worker/runtime.py`、`apps/worker/celery_app.py`、`apps/worker/tasks/{agent_runs,approvals,evaluation,knowledge,memories,wiki}.py`）
   - 新增 `WorkerRuntime`，在每个 Worker 子进程内维护唯一持久化 `asyncio` Event Loop 与 `AsyncEngine` / `async_sessionmaker`，并在 `worker_process_init` / `worker_process_shutdown` 中完成初始化与优雅释放。
   - 全部 6 个任务模块共 11 处 Celery 任务入口从“每任务 `asyncio.run` + `create_database` + `engine.dispose`”切换为 `run_in_worker_runtime(...)` 复用进程级 Loop 与连接池；底层协程保留 `session_factory` 注入与回退兼容，确保既有单测零破坏。
3. **API 进程内 O(1) 无 IO 准入背压控制器**（`packages/core/http/admission.py`、`packages/core/errors/{exceptions,handlers}.py`、`apps/api/app.py`、`apps/api/routes/agent_runs.py`）
   - 新增 `InProcessAdmissionController`（`max_inflight`、`max_queue_depth`、`queue_timeout_ms`、`retry_after_seconds` 与实时计数器），默认 `run_admission_enabled=False`（opt-in）。
   - 挂载于 `create_agent_run` 与 `stream_agent_run` 依赖链**最前端**（在 `get_agent_run_workspace_context` 之前执行），满载或排队超时时**零 PostgreSQL / 零 Redis 访问**，返回 AgentHub 标准错误信封 HTTP 429 (`RATE_LIMITED`) + `Retry-After` 响应头。
4. **跨进程 SSE 事件流 Redis Pub/Sub 轻量唤醒**（`packages/agent_runtime/event_wakeup.py`、`packages/agent_runtime/event_store.py`、`packages/agent_runtime/runtime_service.py`、`apps/agent_run_composition.py`）
   - 严格保持 PostgreSQL `agent_run_events` 为唯一权威真值源与断线重放日志；Redis 频道 `agenthub:run_events:{run_id}` 仅传递极简唤醒信号。
   - `attach_stream()` 在跨进程跟随模式下采用“先订阅、再重放、2.0s 兜底等待唤醒”，并优化 `replay()` 避免 `len(events) < 500` 时的多余空 `SELECT`；Redis 不可用或中途断连时静默自动降级回原有 `0.25s` DB 轮询，零丢帧。
   - 安全边界零变动：未改动 `provider_http.py` 的 DNS-pinning 与 `max_keepalive_connections=0`。

---

## 2. 真实 PostgreSQL + Redis 前后对比实测结果

### 基准 A：Celery Worker DB 连接池复用（n = 100 次连续真实 PG 任务）

| 指标 | 优化前（每任务 `asyncio.run` + `create_database` + `dispose`） | 优化后（`WorkerRuntime` 持久化 Loop + 连接池复用） | 变化 |
|---|---:|---:|---:|
| **P50 延迟** | 44.605 ms | **3.783 ms** | **-91.52%** |
| **P95 延迟** | 49.114 ms | **4.481 ms** | **-90.88%** |
| **P99 延迟** | 53.622 ms | **4.992 ms** | **-90.69%** |
| **100 次总耗时** | 4510.419 ms | **388.079 ms** | **-91.40%** |
| **吞吐量** | 22.171 ops/s | **257.679 ops/s** | **11.62×** |
| **新建 PG 后端连接数 (`pg_backend_pid`)** | 100 | **1** | **-99.00%** |
| **AsyncEngine 创建次数** | 100 | **1** | **-99.00%** |

### 基准 B：API 准入背压保护（真实 FastAPI + PG + Redis 过载：48 并发 POST + 30 次同机 `/api/v1/ready` 真实 PG 只读探测）

| 指标 | 优化前 (`run_admission_enabled=False`) | 优化后 (`run_admission_enabled=True`) | 变化 |
|---|---:|---:|---:|
| **POST 201 / 429 分布** | 48 / 0 | **4 / 44**（40 `queue_full` + 4 `queue_timeout`） | 精准削峰 |
| **429 标准错误信封 & `Retry-After` 合规** | — | **44/44 (100%)** | 符合契约 |
| **被拒请求触发的 DB / Redis IO 次数** | — | **0 / 0**（总 DB/Redis 调用仅 4 次 = 放行请求数） | **零 IO 拒绝** |
| **拒绝路径 P50 / P95 延迟** | — | **0.501 ms / 127.168 ms**（快速拒绝 < 1 ms；4 条排队超时 80 ms） | O(1) 内存拒绝 |
| **同机 `/api/v1/ready`（PG `SELECT 1`）P95** | 404.504 ms | **9.748 ms** | **-97.59%** |
| **同机 `/api/v1/ready`（PG `SELECT 1`）P99** | 460.730 ms | **108.891 ms** | **-76.37%** |
| **放行 POST P95 延迟** | 950.289 ms | **241.801 ms** | **-74.55%** |

### 基准 C：跨进程 SSE 事件流 Redis Pub/Sub 唤醒（真实 PG `agent_run_events` + 真实 Redis）

| 场景 | 指标 | 优化前（固定 250 ms DB 轮询） | 优化后（Redis Pub/Sub 唤醒 + 2.0 s 兜底） | 变化 |
|---|---|---:|---:|---:|
| **高频事件流**（60 条，60 ms 间隔） | 端到端送达 P50 | 164.003 ms | **4.783 ms** | **-97.08%** |
| **高频事件流**（60 条，60 ms 间隔） | 端到端送达 P95 | 270.815 ms | **5.691 ms** | **-97.90%** |
| **高频事件流**（60 条，60 ms 间隔） | 序号完整性 / DB `SELECT` 次数 | 60/60 / 19 次（批量合并延迟高） | **60/60** / 63 次（按事件即时读取） | 零丢帧 |
| **稀疏/步骤级事件流**（12 条，450 ms 间隔） | 端到端送达 P50 | 130.657 ms | **4.904 ms** | **-96.25%** |
| **稀疏/步骤级事件流**（12 条，450 ms 间隔） | 端到端送达 P95 | 266.349 ms | **5.192 ms** | **-98.05%** |
| **稀疏/步骤级事件流**（12 条，450 ms 间隔） | DB `SELECT` 轮询次数 | 22 次 | **15 次** | **-31.82%** |
| **Redis 中途断连降级验证**（10 条真实 PG 事件） | 收到事件数 / 顺序一致性 | — | **10/10 (100% 顺序一致，0 丢帧)** | 自动降级回 0.25s 轮询 |

> **诚实说明**：在事件间隔远小于 250 ms（如 60 ms 高频连续写）时，固定 250 ms 轮询会天然将多条事件合并进一次 `SELECT`（代价是 164–271 ms 端到端延迟），而事件驱动唤醒按事件即时读取（每条约 1 次 `SELECT`，端到端延迟降至 ~4.8 ms）；在真实 LLM 推理/工具调用间隔（≥ 450 ms 至数秒）下，Redis 唤醒配合 2.0 s 兜底同时实现 **-96% ~ -98% 延迟降幅** 与 **-31.8% 以上 DB 轮询降幅**。
