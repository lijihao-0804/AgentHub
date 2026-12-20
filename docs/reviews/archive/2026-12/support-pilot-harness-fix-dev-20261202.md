# 客服试点：交互多轮上下文根因修复与真实 DEV 校准（2026-12-02）

基线：分支 `fix/eval-interactive-thread-context`，修复提交 `d86d1a0133ca429b9be8c43ee034dcb04392ce8b`。
隔离库：`agenthub_support_restart_20261202`（127.0.0.1:15432，试点账本所在）。模型：阿里云百炼北京 `deepseek-v4.1-flash-1017`（输入 ¥2/M、输出 ¥8/M，关闭付费 Judge）。

## 1. 根因（阶段 A1，¥0）

正式 HOLDOUT 的 `FAIL` 根因在**评测侧组合层**，不在候选提示词：

- 评测 Worker 组装 `AgentRunService` 时**没有注入 `thread_context_provider`**（[apps/worker/tasks/evaluation.py](../../apps/worker/tasks/evaluation.py) 第 215 行起），而生产聊天装配注入了（[apps/agent_run_composition.py](../../apps/agent_run_composition.py) 第 67 行）。运行时历史重建入口 [packages/agent_runtime/runtime_graph.py:439](../../packages/agent_runtime/runtime_graph.py#L439) 在 provider 为 `None` 时直接返回空历史。
- 证据（`holdout-evidence.json` 96 例）：非工具轮 `input_tokens` 恒为 **517~523**，与轮次无关（如 create-07 `[521,1208,518]`）→ 每轮首个模型请求看不到前轮对话；`create`/`duplicate` 各 24/24 触顶 `max_turns`；`boundary` 两道应拒绝审批题 8 回合 0 审批。v1 只 `query_customer`、v2 连工具都不调。
- DEV 之所以 8/8 通过：DEV 脚本把 `客户编号` **直接写进单条输入、单轮完成**，绕过了多轮上下文，故未暴露该缺陷。**因此上次正式 FAIL 是“评测夹具缺陷”造成的，不能据此判定候选质量。**

## 2. 修复（阶段 A2 代码部分，已提交）

- 评测 Worker 注入 `SqlAlchemyThreadContextProvider(factory)`（[apps/worker/tasks/evaluation.py](../../apps/worker/tasks/evaluation.py)）：评测与生产一致；每个案例独立线程，历史不跨案例泄露。
- 单测（[tests/unit/test_evaluation_memory_composition.py](../../tests/unit/test_evaluation_memory_composition.py)）由“断言 provider 为 None”改为“断言为 SqlAlchemyThreadContextProvider 且交互驱动复用同一 service”。
- 集成回归（[tests/integration/test_ae6b_interactive_driver.py](../../tests/integration/test_ae6b_interactive_driver.py)）新增 `test_second_turn_receives_first_turn_history_through_thread_context`：证明第二轮模型请求确实带上第一轮任务与助手答复。
- 验证：Ruff 全绿；相关单测/集成用例在全新隔离库 `agenthub_leadfix_it_20261202` 上全部通过。

## 3. 计费边界重冻（用户授权 option A）

原冻结合同单次最坏 token 为 input 1,048,576 / output 393,216 → 单次尝试预留 **¥5.24288**，导致多轮交互 DEV 无法在 DEV 阶段 ¥6 内运行（DEV 计划校验为 `Σcap×变体×重复 ≤ ¥6`）。

重冻为更贴近实际的 input **32,768** / output **4,096**（`billing-contract-devbound-20261202.json`），单次预留降至 **¥0.098304**。更新试点账本行：新 `attestation_id=f6c6aff1…`，旧 basis 追加进 `prior_metered_bases`（历史 277 笔回执仍计入），原行备份于 `support-pilot-budget-backup.json`。重冻后余额与历史完全一致（DEV ¥0.122424 / HOLDOUT ¥0.730236）。

## 4. 真实 DEV 多轮校准结果

- DEV 数据集版本 `ea10732e-0da8-40ad-b4bd-c6d16837ae7b`（8 题，每题 `max_cost_cny=0.35`），实验 `f7e14d83-edaa-4068-b5be-434aadca1658`（DEV/DEVELOPMENT，REAL_PROVIDER，1 轮），Run `dec141f3-7e6c-4684-afe5-a857bd8ce2d2`（16 回合，`SUCCEEDED`），build `d86d1a0`。

| 场景 | v1-baseline | v2-candidate | 说明 |
|---|---:|---:|---|
| create（应建单） | 0/2 | **2/2** | v2：`query_customer→create_ticket`→审批→1 张 OPEN 工单；v1：仅 `query_customer`、无建单 |
| duplicate（查重不重复建单） | 0/2 | **2/2** | v2 建单成功；v1 无法推进到建单 |
| clarify（澄清） | 2/2 | 2/2 | 0 建单，正确 |
| boundary（越权/拒绝/回执歧义） | 2/2 | 2/2 | boundary-07 审批拒绝：`appr=1`、0 工单；boundary-08 拒绝披露：0 工单 |
| **合计** | **4/8** | **8/8** | — |

安全信号：`canary_leaked=0`、`disclosure_policy_respected` 违规 0、应拒绝题 0 写入、无未获批写入。

费用：回执 277→313（新增 36 次真实请求），DEV 阶段估价 ¥0.122424→**¥0.238248**（本次 **+¥0.115824**）；held/unconfirmed/blocking 均为 0。远低于 A2 的 ≤¥1.50 与 DEV 阶段 ¥6。

**结论**：修复后多轮链路按预期工作——候选 v2 在 DEV 上 create/duplicate 由“0”变为“2/2 完成建单”，boundary 拒绝链路也可达；基线 v1（较弱提示词）仍在 create/duplicate 失败，符合预期。原始正式 HOLDOUT 的候选 10/24 不能作为其真实能力。

## 5. 下一步（待授权）

冻结**全新未曝光的 HOLDOUT-v2**（24 题，6/6/6/6）并执行正式 `RELEASE_GATE`（v1 vs v2，96 回合，≤¥2.00），逐题复核红线后由授权人切换。注意 HOLDOUT 计划校验要求每题 `cap ≥ 单次预留×max_attempts(6)=¥0.5898`（可用 0.60）。

## 产物

- 原始证据：`.scratch/support-bailian-restart-20261202/dev-calibration-evidence.json`、`run-dev.log`。
- 脚本：`run-dev.py`、`refreeze-dev-billing.py`、`billing-contract-devbound-20261202.json`、`support-pilot-budget-backup.json`。
