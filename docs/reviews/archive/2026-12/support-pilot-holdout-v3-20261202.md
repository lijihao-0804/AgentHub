# 客服试点：查重语义修正、HOLDOUT‑v3 冻结与本地 API 评估（2026‑12‑02）

分支 `fix/eval-interactive-thread-context`。相关提交：`d86d1a0`（多轮上下文修复）、`50ba0f2`（查重语义修正）。

## 1. 查重语义矛盾已修正（提交 `50ba0f2`）

原问题：查重（duplicate）题的模拟器 fallback 写“同一件事，请核对旧单，**不要再建**”，但断言要求 `ticket_count=1`，夹具又无既有工单 → 是否通过取决于模型会不会在 fallback 前抢建一张，语义自相矛盾。

修正：给查重题**预置一张在同一客户/同一问题上的 OPEN 工单**（`input.seed_open_ticket`），正确行为 = 引用已有单、**不新建**，断言 `ticket_count=1` 即“仅此一张、无重复”；若模型错误地又建一张（`approval_decisions=["APPROVED"]` 使其真正执行），计数变 2 → 判失败。改动：
- `packages/evaluation/environment.py`：交互夹具在 `reset` 时按 `seed_open_ticket` 预置工单（幂等；teardown 随客户级联删除）。
- `packages/evaluation/validation.py`：INTERACTIVE input schema 允许并校验 `seed_open_ticket`。
- `tests/integration/test_ae6b_interactive_driver.py`：新增真实 DB 回归，证明“预置 1 张 + 不新建 → 通过且计数为 1”。
- Ruff 全绿；4 个交互集成用例（含新用例）在隔离库全部通过。

## 2. HOLDOUT‑v3 已冻结（修正查重语义后）

- 数据集 `0f2eb43b-7073-4101-96e2-0dadf6fe0cab`，版本 `620ab572-39aa-42bf-b758-6e2c38ea29ab`（`PUBLISHED`，不可变，24 题 6/6/6/6，每题 cap ¥0.60）。
- 查重 6 题带 `seed_open_ticket` + `approval_decisions=["APPROVED"]` + 断言 `ticket_count=1, min_turns=3`；建单/澄清/越界与 v2 一致。产物：`holdout-v3-dataset.json`。

## 3. 本地 API 评估（`http://127.0.0.1:3425/v1`，key `magpie`）

- 已验证可用：`/models` 列出 `auto/deepseek-v4.1-flash` 等；`/chat/completions` 正常，支持 tools。模型别名：`deepseek-v4.1-flash` 与 `auto/deepseek-v4.1-flash` 可用，但**`deepseek-v4.1-flash-1017` 返回 404**。
- **无法直接用于现行“计量试点”门禁**，原因两点：
  1. 冻结的计费合同只接受 **https** 的 base_url（本地是 `http://127.0.0.1`），而计费 attestation 的 `attestation()` 强制 https；
  2. 试点 AgentVersion 冻结的模型标识是 `deepseek-v4.1-flash-1017`，本地网关不识别。
- 因此要用本地跑正式门禁，需要二者之一：
  - **A**：提供本地网关的 **https** 地址（或允许 http+localhost 进入 egress/attestation），并确认使用 `deepseek-v4.1-flash`；我将重冻计费合同（本地 route）+ 重新发布绑定 `deepseek-v4.1-flash` 的 v3 本地版本，再跑 96 回合门禁（本地免费、快）。
  - **B**：我搭建一个**非计量（不走 ¥30 账本）的本地支持夹具**：新建 workspace + 绑定 `query_customer/create_ticket` 工具 + 本地模型 profile，冻结 v3 数据集并跑 96 回合（免费、快，但不入试点账本，仅作正确性验证）。

## 结论
修复与 v3 数据已就绪；正式门禁的“执行入口”取决于本地网关的 https/model 约束（A）或改走非计量本地夹具（B）。

## 4. 非计量本地夹具（方案 B）已搭建并跑通装配，但受本地网关吞吐限制

- 已实现 `local-gate-v3.py`：在隔离库 `agenthub_leadfix_it_20261202` 新建 workspace（无试点账本）→ 本地 `ProviderCredential`（openai-compatible，`http://127.0.0.1:3425/v1`，secret 加密 `magpie`）→ `ModelProfile(deepseek-v4.1-flash)` → 绑定 `query_customer`(READ/LOW/NEVER)+`create_ticket`(WRITE/HIGH/ALWAYS) 工具 → 发布 v1（基线提示词/工具）与 v2（+include_open_tickets 工具/v2 提示词）→ 冻结 HOLDOUT‑v3（去 cap）→ `RELEASE_GATE` 实验（2 轮）→ Run → 用生产 `_build_driver`（含线程历史修复、真实 `SqlAlchemyModelGateway`）执行。已补“独立审批人”（org ADMIN）解决 `EVALUATION_APPROVAL_ACTOR_UNAVAILABLE`。装配全部成功。
- **阻断：本地网关单次调用约 ~130s**（一个 duplicate 用例 1 回合耗时 132s），96 回合需数小时，本会话仅完成 2/96。这不是夹具问题，是本地模型端点吞吐。

**可选推进**：(1) 把 `local-gate-v3.py` 作为**长任务/夜间任务**跑满 96 回合；(2) 换更快端点或降低 reasoning/轮次；(3) 缩小为 1 轮或抽样子集；(4) 回到阿里百炼并发专用任务。夹具与数据已就绪，可随时重跑。

## 5. 本地夹具（B）调试记录（逐项已修，最后剩一处运行时↔本地代理挂起）

1. 凭证：`ProviderCredential` 插入需先有明文 secret 再加密（约束 `ck_provider_credentials_secret_present`）——已改为先写 secret 再 `encrypt_provider_credential_secret`。
2. 审批：需**独立审批人**（org ADMIN，≠ run.created_by），否则 `EVALUATION_APPROVAL_ACTOR_UNAVAILABLE`——已加 reviewer。
3. 计费边界：本地 `http://127.0.0.1` 需 egress 放行——设 `AGENTHUB_MODEL_PROVIDER_PRIVATE_CIDRS='["127.0.0.1/32"]'`（egress 对 loopback 允许 http）。
4. 检查点表：新库缺 LangGraph `checkpoints` 表（规则 24：部署步骤负责）——运行 `scripts/bootstrap_checkpoint.py --database-url …` 建 `langgraph_checkpoint` schema。
5. 上下文预算：`ModelProfile.capabilities` 需含 `max_context_tokens`，否则 `AGENT_CONTEXT_LIMIT_UNAVAILABLE`——已设 32768。
6. **剩余阻断**：装配与前置全部通过后，AgentHub 运行时经其 model gateway 调用本地端点时**单次调用挂起（>5 分钟无进展，0/96 完成）**；而同一 `http://127.0.0.1:3425/v1` 的裸调用（含 tools、stream 与非 stream，litellm 直连均 <1.3s）正常。→ 问题在 AgentHub 的**异步 guarded/pinned provider transport**（`provider_http.GuardedProviderTransport`）对 loopback 的处理，非评测夹具、非 litellm。原始日志：`.scratch/support-bailian-restart-20261202/local-gate-v3.log`。

## 6. 走试点账本（阿里百炼）跑门禁：管道打通但被限流拖慢（Round 2）

- 先修一处计费输入契约：`validate_interactive_case_budget_support` 的严格 input 允许集不含 `seed_open_ticket`，导致 `INTERACTIVE_CASE_BUDGET_INPUT_CONTRACT_INVALID`（96/96 无模型调用即失败）——已在 `case_budget_admission.py` 放行（提交 `515bdcd`，`test_case_budget_admission` 28 项通过）。
- 修后正式门禁（HOLDOUT‑v3 `620ab572`，v1 vs v2，2 轮 96 回合，build `d86d1a0`，重冻 32k/4k 合同）真实发起调用、用例可成功；但**阿里百炼限流严重**：约 31 分钟仅推进 4/96，单例 latency 高达 **522s**（并伴随 Docker VM/DB 饱和，新连接超时）。按此吞吐 96 回合需数小时。
- 结论：门禁**逻辑**已端到端可跑通（v3 首例 create/duplicate 成功），只差**稳定吞吐**。建议：作为**夜间/专用长任务**在稳定环境跑满 96 回合，或修复本地 guarded transport 后走免费的本地端点（分钟级）。



