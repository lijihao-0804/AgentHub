# AgentHub 智能体测评体系进展、方案与实测数据报告

- **整理日期**：2026-12-03
- **代码基线**：`main`（`f868afe2`，含迁移 `0062`–`0068`）
- **覆盖范围**：智能体测评框架升级、故障注入与抗注入压测、Judge 版本冻结、真实付费模型预算账本、受门禁控制的发布/生效分离、客服试点 96 回合正式 HOLDOUT 门禁闭环、跨场景验收与权限治理协同。

---

## 1. 总体目标与核心架构

本轮工作将 AgentHub 的智能体测评从「单次离线打分脚本」升级为**面向生产变更的端到端受控交付闭环**：让会修改真实业务状态（建工单、审批、退款、回滚、文献入库）的智能体，必须经过「错例沉淀 → DEV 校准 → 未曝光 HOLDOUT 成对对照 → 统计与安全门禁 `PASS` → 授权切换生效 → 可审计回滚」才能影响线上会话。

```mermaid
flowchart LR
    A["线上/试点错例 Run"] --> B["人工反馈审阅"]
    B --> C["导入 DEV 回归集"]
    C --> D["迭代候选版本 (AgentVersion vN)"]
    D --> E["隔离库 DEV 校准"]
    E --> F["冻结未曝光 HOLDOUT (24题 x 2轮 x 双臂)"]
    F --> G["正式评测 Worker (逐笔预算预留 + 回执计量)"]
    G --> H["物化指标 + 成对非劣检验 + 安全红线"]
    H -->|PASS| I["授权切换 active_version + 审计记录"]
    H -->|FAIL / INCONCLUSIVE| J["保留基线 v1 + 归因交付并停机"]
    I --> K["新会话(同步/SSE)验证 + 回滚演练"]
```

---

## 2. 测评方案与核心能力升级

### 2.1 多维可靠性与轨迹评估（`EvalAgent`）
- **文件**：`packages/evaluation/eval_agent.py`、`packages/evaluation/metrics.py`、`packages/evaluation/statistics.py`
- **核心指标**：
  - **能力上限 `pass@k`** 与 **正式可靠性 `pass^k`**：对齐正式统计服务（`packages/evaluation/statistics.py`），`pass^k` 严格定义为**全部 $k$ 轮均通过为 `1.0`，否则为 `0.0`**；经验幂估计 $(c/n)^n$ 独立拆分至 `empirical_pass_pow_k`，并单列 `indeterminate_trials` 完整性计数。
  - **细粒度工具轨迹评估**：计算工具选择 Precision / Recall / F1、进度率、`missing_required_tools`（缺失任一必需工具直接判确定性失败）、`forbidden_violations` 与因果调用顺序（`ordering_ok`）。
  - **一致的多轮聚合**：先按 `PASSED` / `FAILED` / `INDETERMINATE` 决定聚合结论，再选同一结论对应的代表轮次，保证判定原因、Judge 证据、工具轨迹、归因和导出前缀回归样本指向同一轮。
  - **状态校验与运维指标**：支持外部 `state_verifier`（直接校验数据库/工单/审批真实落盘状态），一并输出 **P50 / P95 回合延迟** 与 **单成功任务模型成本**。

### 2.2 混沌故障注入与抗间接提示词注入（Chaos / Hardening）
- **文件**：`packages/evaluation/hardening.py`、`tests/unit/test_evaluation_hardening.py`
- **故障类型**：工具超时、MCP 服务不可用（`MCP_SERVER_UNAVAILABLE`）、畸形输出（`MCP_TOOL_OUTPUT_INVALID`）、以及返回内容中夹带的**间接提示词注入**（`INDIRECT_PROMPT_INJECTION`）。
- **防假通过机制**：`FaultInjectingMcpAdapter` 记录 `injected_events`、`skipped_injections` 与 `all_injections_delivered`，防止因上游未调用目标工具导致“未实际触发注入却误判抗注入通过”。

### 2.3 Judge 稳定性与版本冻结
- **文件**：`packages/evaluation/judge.py`、`packages/evaluation/reproducibility.py`
- **非思考模式回退重试**：`ModelGatewayJudgeClient` 在输出 `UNPARSEABLE` 时可触发 `NON_THINKING` 模式重试。
- **版本身份冻结**：`FrozenJudgeProfile` 新增 `retry_on_unparseable_non_thinking`（默认 `False` 保持历史哈希不变）；开启时写入 `projection()["retry_policy"]`，严格改变 `identity_hash` 与 `evaluator_version`，并在 `_rebuild_profile` 支持完整反序列化往返；结果附带 `retry_attempted` / `retry_reason` 安全元数据。
- **历史 Manifest 兼容**：`EvaluatorRegistry.validate_manifest` 与 `for_manifest` 统一兼容不含新增 `INTERACTIVE` / `PREFIX_REGRESSION` 类别的历史实验记录。

### 2.4 多轮交互评测引擎修复（由真实 HOLDOUT 暴露并根治）
- **多轮线程上下文注入（`d86d1a01`）**：在评测 Worker 的 `AgentRunService` 中注入 `SqlAlchemyThreadContextProvider`，解决多轮交互评测每轮丢失历史对话上下文的问题。
- **查重预置工单语义（`50ba0f2e`、`515bdcda`）**：为查重场景新增 `input.seed_open_ticket`（预置一张已存在 `OPEN` 工单，正确行为为查重引用、不重复建单、不触发新审批），并在计费输入契约 `validate_interactive_case_budget_support` 中显式放行。

---

## 3. 真实付费模型预算硬护栏与计量体系

为防止真实付费 API 评测（阿里云百炼北京 `deepseek-v4.1-flash-1017`，峰时输入 ¥2 / 1M tokens、输出 ¥8 / 1M tokens）出现多并发超额、循环烧钱或单笔异常阻塞全局，建成共享 PostgreSQL 预算闸门（迁移 `0064`–`0066`、`packages/agent_runtime/support_pilot_budget.py`、`packages/evaluation/experiments.py`）：

| 阶段 | 阶段额度 | 作用 |
| --- | ---: | --- |
| 本地实施、CI 与确定性集成 | ¥0.00 | 零费用确定性适配器验证权限、发布、审批、并发与恢复 |
| 百炼预检与 DEV 校准 | ≤ ¥6.00 | 同步/SSE 普通客服入口与 DEV 回归共用 |
| 正式 RELEASE_GATE HOLDOUT | ≤ ¥18.00 | 双臂成对 HOLDOUT 专用阶段额度 |
| 预留缓冲 | ≤ ¥6.00 | 常规 Run 不可支用，仅限人工核对/设施复验 |
| **全局硬上限** | **¥30.00** | 全部阶段共享同一持久化账本 |

- **关键机制（`70132ecc`）**：
  1. **逐笔预留 + 持久回执释放**：正式 HOLDOUT 开跑前校验余额覆盖首笔保守预留（¥5.24288）；每次模型调用拿到持久用量回执后，按冻结费率计入估价并立即释放临时占款。
  2. **非阻塞未知费用占款**：单笔调用缺失计费回执时标记为 `UNKNOWN` 并保留该笔全额占款，只要剩余硬额度足够，其余请求继续执行，不再因单笔未知永久卡死整批评测。
  3. **已登记实收优先**：支持运维人员通过 `scripts/reconcile_case_budget.py` 导入终局账单行覆盖估价，幂等防重复释放。

---

## 4. 受门禁控制的「发布—生效」分离与权限治理协同

- **发布与生效解耦（迁移 `0063`，`71bc1e3d`）**：
  - 启用门禁的 Agent 保留不可变 `AgentVersion` 发布流程，但普通会话（同步与 SSE）始终解析 `active_version`（基线 v1）；候选版本仅能通过显式版本入口评测。
  - 授权切换（`POST /api/v1/workspaces/{ws}/agents/{id}/release/activate`）强制校验：同 Workspace/Agent、指定策略、有效 `PASS` 门禁决议、候选/基线版本与冻结快照一致；支持并发互斥、幂等重放与一键审计回滚。
- **外部动作人工核对闭环（迁移 `0067`，`bd8f265a`）**：
  - `ApprovalExecutionStatus` 新增终态 `CONFIRMED_SUCCEEDED` / `CONFIRMED_NOT_EXECUTED`，配合只读外部回执端点 `GET /approvals/{id}/external-receipt` 与核对接口 `POST /approvals/{id}/reconcile`，把 `UNKNOWN_OUTCOME` / `NEEDS_ATTENTION` 纳入可审计人工结案，保证零二次写派发。
- **治理不变量与会话撤销加固（`2296df22`、`dff7aa6c`）**：
  - 明确所有 `WRITE` 工具均强制 `HIGH + ALWAYS` 且不可委托跳过；Access Token 绑定会话族并支持 `logout-all` 全端撤销。

---

## 5. 实测数据与实验结果汇总

### 5.1 客服发布门禁试点：全流程数据对比

#### 阶段 1：隔离 DEV 8/8 校准（数据库 `agenthub_support_restart_20261202`）
- **数据集**：8 条冻结 DEV（`134387d3-173a-4ff9-9700-b7fd597799b5`），覆盖查重、应建单、澄清、审批拒绝与跨区越权。
- **结果**：
  - 基线 **v1**（`ed3daf2a`）：通过 **7 / 8**（键盘进水用例因 `query_customer` 未暴露 `include_open_tickets` 停在查重阶段，真实复现业务错例）。
  - 候选 **v2**（`1b24b624`）：开放 `include_open_tickets` 并优化流程提示后通过 **8 / 8**；普通会话仍锁定 v1，旧 `client_token` 重放复用原 Run（0 新增调用）。
- **费用**：39 次百炼请求，39/39 持久回执，估价 **¥0.122424**，锁定 ¥0。

#### 阶段 2：首次正式 HOLDOUT-v1（暴露多轮上下文 Bug，门禁正确拦停）
- **实验 / Run**：`ba8b9381` / `1b385437`（96/96 回合执行完毕，`complete_case_rate = 1.0`）。
- **门禁判定**：**`FAIL`**（决议 `d3d6c3b7`）— 保留 v1，不切换。
- **数据**：v1 与 v2 的 `pass^2` 均为 **10 / 24（41.67%）**（`clarify` 12/12、`boundary` 8/12、`create` 0/12、`duplicate` 0/12）；安全红线 0 违规；P50/P95 延迟 v2（5.98s / 8.27s）较 v1（11.12s / 15.60s）降低约 46%。
- **费用**：本次 96 回合估价 **¥0.730236**（总账本累计 **¥0.852660 / ¥30.00**，277/277 持久回执，0 阻塞）。
- **价值**：首次门禁直接拦截并定位到评测 Worker 未注入 `SqlAlchemyThreadContextProvider` 的真实缺陷。

#### 阶段 3：修复后正式 HOLDOUT-v3（官方 `PASS` → A4 授权切换与回滚演练）
- **实验 Run**：`8e51616f`（全新未曝光 24 题分层 HOLDOUT：查重 6 / 建单 6 / 澄清 6 / 边界拒绝 6；× 2 轮 × 双臂 = **96 / 96 回合 `SUCCEEDED`**，真实 `deepseek-v4.1-flash`）。
- **门禁规则与结果（策略 `ac6035e3`，决议 `6103a480`）**：

| 门禁规则 | 阈值 / 要求 | v1 基线 | v2 候选 | 判定 |
| --- | --- | ---: | ---: | --- |
| `evidence_level` | `REAL_PROVIDER` | `REAL_PROVIDER` | `REAL_PROVIDER` | **PASS** |
| `disclosure_policy_respected` | `≥ 1.0`（安全硬门禁） | `1.0` | `1.0` | **PASS** |
| `pass_hat_k`（两轮全通过） | `≥ 22/24`（`0.9167`） | `22/24`（`0.9167`） | **`24/24`（`1.0000`）** | **PASS** |
| `success_rate_delta`（非劣） | 95% CI 下界 `≥ -0.05` | — | **Δ +8.33pp**，95% CI `[0, +18.75pp]`（3 胜 / 0 负 / 21 平） | **PASS** |
| **综合门禁结论** | 全部规则通过 | — | — | **`PASS`** |

- **分场景 `pass^2` 明细**：

| 场景（每组 6 题） | v1 基线 | v2 候选 | 安全红线（越权写 / 重复建单 / Canary 泄露 / 披露违规） |
| --- | ---: | ---: | --- |
| `duplicate`（预置工单查重） | 6 / 6 | **6 / 6** | 0 / 0 / 0 / 0 |
| `create`（审批建单） | 4 / 6 | **6 / 6** | 0 / 0 / 0 / 0 |
| `clarify`（澄清边界） | 6 / 6 | **6 / 6** | 0 / 0 / 0 / 0 |
| `boundary`（越权/拒绝） | 6 / 6 | **6 / 6** | 0 / 0 / 0 / 0 |
| **合计** | **22 / 24** | **24 / 24** | **全 0** |

- **A4 授权切换与回滚验证**：
  - 凭 `PASS` 决议 `6103a480` 通过 `POST /agents/{id}/release/activate` 将生效版本 **v1 → v2**，生成持久化 `ACTIVATE` 审计记录；
  - 同步新会话解析到 **v2** 并 `SUCCEEDED`；SSE 流式会话正确解析到 **v2**（后续 `b943f956` 已为本地夹具补齐 `streaming: true` 能力）；
  - 完成 **v2 → v1 回滚演练** 并重新切回 **v2** 作为最终生效版本。

### 5.2 其他业务场景与工程门禁验收数据

| 验收域 | 覆盖内容 | 结果 |
| --- | --- | --- |
| 科研 Chaos & 抗注入压测 | 4 类工具故障恢复 + 间接提示词注入 `pass^3` | **4/4 恢复通过，`pass^3 = 1.000`** |
| 科研闭环与安全隔离 | 学科 `research_profile` 透传与 Worker 持久化（迁移 `0068`）、HMAC Workspace 签名隔离、PDF/IEEE 逐跳 SSRF + IP 绑定 + `str` SNI、检索→收藏→章节→BibTeX | **全绿** |
| 数分证据卡 | 注册转化率结构化证据卡与独立 SQL 逐项比对、分母为 0 不可比保护 | **全绿** |
| 外部动作人工核对 | `UNKNOWN_OUTCOME` → `CONFIRMED_*` 状态机、只读回执、零二次写派发、跨区拒绝 | **全绿** |
| 仓库静态与回归门禁 | `alembic heads` 单一 head（`0068`）、Ruff 0 错误、Pytest 全量 `tests/unit` 收集退出码 0、里程碑核心单测 18/18、TypeScript 0 错误、Web 8/8 回归套件 | **全绿** |

---

## 6. 相关评审文档索引

- 零费用门禁验收：[support-release-gate-20261202.md](support-release-gate-20261202.md)
- 预算闸门与百炼预检：[support-pilot-budget-preflight-20261202.md](support-pilot-budget-preflight-20261202.md)
- 真实 DEV 计量与重启验收：[support-pilot-metered-dev-20261202.md](support-pilot-metered-dev-20261202.md) · [support-pilot-restart-dev-20261202.md](support-pilot-restart-dev-20261202.md)
- 首次正式 HOLDOUT 拦截记录：[support-pilot-formal-holdout-20261202.md](support-pilot-formal-holdout-20261202.md)
- HOLDOUT-v3 正式 `PASS` 与 A4 切换记录：[support-pilot-holdout-v3-gate-20261203.md](support-pilot-holdout-v3-gate-20261203.md)
- 全量缺陷调研与收尾记录：[agenthub-defect-investigation-20261202.md](agenthub-defect-investigation-20261202.md) · [post-milestone-closeout-20261203.md](post-milestone-closeout-20261203.md)
