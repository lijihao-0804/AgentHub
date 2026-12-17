# E3 实验报告：基于失败归因的客服智能体持续优化（脚手架 / 阻塞）

- 日期：2026-12-17
- 分支：`exp/e3-support-optimization`（基于 `exp/e2-fault-recovery`）
- 实现 commit：`cb2e9ee`（support-optimization scaffold）
- 证据：`docs/reviews/evidence/exp-e3/`（`experiment_manifest.json`、`e3_status.json`）

## 状态

E3a 已经通过真实交互评测完成 DEV36 三次重复和 VAL24 单次配对，覆盖 S01–S06。
正式 E3a 还需全场景 DEV 归因、候选比较和 VAL40 选型。正式 E3b 尚未派发。
下文按执行顺序保留早期轻量筛查、接线失败和后续实测记录。

## 轻量 DEV 筛查（非官方 E3a）

`lightweight_dev_screen.py` 复用 E1 natural_rollout 的同一轻量 harness（E0 DEV 60 题，
`deepseek-v4.1-flash-1017`，E0 IndependentBusinessOracle 判定）。B0 基线 = natural set
24 PASS / 36 FAIL。

| 候选（单变量） | PASS/60 | 变化与解释 | cost |
|---|---:|---|---:|
| B0 基线 | 24 | — | — |
| B1 仅工具契约强化（含“本轮直接 create_ticket”） | 24 | 失败结构变：18 条只剩 `REPLY_TICKET_REF_MISSING`（已成功 create，但单轮回复无法引用系统新生成的 ticket_ref） | ¥0.128534 |
| B2 仅结构化任务状态 | 24 | 无变化 | ¥0.112622 |

**负结果**：没有候选提高 PASS；B1 的失败结构改变暴露下一处接口问题（tool result 的
ticket_ref 要回填到下一轮回复）。这只是 DEV 筛查，不能当 E3a 正式结论；正式选型仍需
Validation 40 / HOLDOUT 流程。本轮轻量筛查花费 ¥0.241156。

## 已就绪的脚手架

| 文件 | 内容 |
|---|---|
| `benchmarks/experiments/e3_support_optimization/taxonomy.py` | A01–A12 归因表；A11 环境异常、A12 评测器误判标记为 `STRIPPED_CODES`，`validate_attribution` 禁止其作为主因 |
| `benchmarks/experiments/e3_support_optimization/manifest.py` | 冻结控制变量 manifest：`git_commit`、`dataset_version=e0-support-oracle-v1`、`model=deepseek-v4.1-flash-1017`、`temperature=0`、`prompt_hash`、`tool_schema_hash`、`evaluator_version`、`max_steps=15`、`repetitions=3`、`candidate_registry B0–B5` |
| `benchmarks/experiments/e3_support_optimization/stats.py` | `win_loss_tie`、`paired_bootstrap_ci`（任务配对重采样 2000 次）、`mcnemar_exact`（精确二项）、`pass_hat_k` / `pass_at_k`、`cost_per_success` |
| `benchmarks/experiments/e3_support_optimization/run_status.py` | 写出 evidence manifest + 诚实 status |
| `tests/unit/test_e3_support_optimization.py` | 3 passed |

冻结 manifest 的哈希（来自 `docs/reviews/evidence/exp-e3/experiment_manifest.json`）：
`prompt_hash` 与 `tool_schema_hash` 均为 64 位 SHA-256；`git_commit` 为生成时 HEAD。

## 未执行部分的预定协议（从 E3 plan 冻结）

- **E3a**：DEV 集上 B0 基线（先 10 题 Cost Pilot；若 DEV-60×3 ≤¥10 则全跑 180 回合，
  否则 DEV-30×3）；每条失败按 A01–A12 标 1 主因 + 次因，**A11/A12 剥离**；
  B1 工具描述→B2 结构化任务状态→B3 循环/进展检测→B4 组合→B5 逐项消融（每次只改一个
  变量）；Validation 40 做题候选选型，**绝不触碰 HOLDOUT**。
- **E3b**：HOLDOUT 正式配对验收（B0 vs 最优候选 × 3 重复，50–100 题，总费用 ≤¥28）。
  核心指标：`pass³`（主）、单次成功率、`pass@3`、Tool Selection F1、Argument Accuracy、
  Redundant Call Rate、P95 Latency、Cost per Success、Safety Violations（独立红线=0）。
  统计：配对 Win/Loss/Tie、按独立任务分组 Paired Bootstrap 95% CI、McNemar p-value。
- 预算：E3a ¥30 + E3b ¥30；本轮轻量筛查花费 ¥0.241156（官方 E3a/E3b 仍未运行 ¥0）。

## 局限与下一步

- 阻塞点：interactive 运行接线未完成（API/worker/ModelGateway 上下文 + 170 题×3
  回合的 runner 调度）。在可用后按上述 protocol 逐步推进，不改 manifest 冻结值。
- 未使用 E1 的 controlled set 代替真实基线（失败归因只来自真实运行，不能用构造样本）。
- 审阅门禁：A11/A12 剥离已实现（单测）；其余门禁待真实运行后才能评价。


## 本地 API server / worker 实跑尝试（2026-12-17）

用户在允许启动本地 API server（:8000）+ Celery worker 后：通过 API 创建了评测实验
`c797c4bd-478a-4d48-8d00-273a96727f5d`（dataset version `476a010b…`，split DEV，
repetitions=3，REAL_PROVIDER），加入 B0 variant `59440938…`（Research 的 Customer
Support Agent v1 + pricing snapshot）并 finalize READY，创建 run。

- 第 1 次 run `f723367f…`：180/180 FAILED，`EVALUATION_SANDBOX_REQUIRED`
  （需要 `AGENTHUB_EVALUATION_SANDBOX_WORKSPACE_IDS` 环境变量）。
- 设置该变量并重启 API+worker 后；另发现 interactive 逐轮需要额外 worker（solo 单 worker
  会等下一轮）。加第 2 个 worker 后：run `7b80fa6c…` 进入 RUNNING，`e0-s01-dev-00`
  4 轮跑完 SUCCEEDED（12630 tokens，cost .00140308）。但 business_outcome 失败
  （ticket_count）+ TOOL_EXECUTE `EVALUATION_BINDING_MISSING`：旧 Customer Support
  Agent 调 `get_order`（support_fixture 无此绑定），且简单导入的 E0 数据集没带
  initial_state（orders/tickets）。故随后 cancel（CANCEL_REQUESTED）。
- 结论：API/worker 链路已实测可达（创建→variant→finalize→run→逐轮→case 结果）；
  但正式 E3a 还需要一个 **E0 专用 support agent version（query_customer/create_ticket）**
  和 E0 数据集→interactive 环境 initial_state 的适配。详见
  `docs/reviews/evidence/exp-e3-live-api-run-attempt.json`。


## E3a 轻量真实基线 v2（36 题，本地 API/worker 实测）

- 数据：`E0 Support Oracle — DEV36 v2 (exp-e3)`（dataset `642d7b32…` / version `1659ea90…`，S01–S06 各 6 题）
- Agent：`E0 Support Agent (exp-e3)` v1（`11f97315…` / version `1914ed12…`，工具 query_customer + create_ticket）
- 实验/运行：experiment `33aed379…` / variant `7c281bcc…` / run **`a8843d1c-e750-4858-86dc-4ccb035ed20f`**（RUN **SUCCEEDED**，36/36 完成，repetition=1）
- 结果（`docs/reviews/evidence/exp-e3-v2-baseline-result.json`）：
  - **success 24/36 = 0.6667**（Jeffreys 95% CI 0.5045–0.8032；pass_hat_1 0.6667；complete_case_rate 1.0）
  - 分场景：S01 6/6、S02 6/6、S03 **0/6**、S04 6/6、S05 **0/6**、S06 6/6
  - 失败原因：S03/S05 都只调用 `query_customer` 没成功创建新工单（ticket_count 断言失败；S03 0 vs 期望1，S05 只有 seed 旧单1 vs 期望2）；S05 seed_open_ticket 生效
  - 关键性能修复：Windows psycopg 走 `localhost` 连接超时 >20s、`127.0.0.1` 0.03s；将 API/worker 的 `AGENTHUB_DATABASE_URL` 改为 `127.0.0.1` 后，36 题在约 1 分钟内完成（此前单题需 ~2min/turn）
- 说明：这是 E0 DEV36 v2 的**轻量实测基线**（单轮 S01–S06 子集，repetition=1，不是计划中的 DEV-60×3 正式 E3a）；失败集中在建单/审批场景，下一步可做 B1（工具/审批契约）或 B2（结构化状态）单变量候选。


## E3a v2 结果更正与 v4 有效基线（2026-12-17）

- **更正**：上文 v2 基线（24/36）中，S01/S02/S04/S06 的通过多来自不调用工具；检查发现 v2 的
  所有 tool 调用实际都返回 `EVALUATION_BINDING_MISSING`（interactive_driver 调
  `scenarios.prepare_first` 未传 `policy_version_id`/`experiment_run_id`，也未给后续 turn 建
  binding）。因此 v2 不能作为有效 agent 基线。
- **修复**：`packages/evaluation/interactive_driver.py` 现在向 prepare_first 传入
  `policy_version_id=run.execution_policy_version_id, experiment_run_id=run.id,
  case_result_id=case_identity.case_id, lease_fence=case_identity.generation`，并在每个
  后续 turn 的 `prepare_run` 后调用 `scenarios._bind(...)` 建立 `evaluation_run_bindings`。
  `tests/unit/test_ae6b_interactive.py` 全过（10 passed + 2 skipped）。
- **v3 实验**（加 approval_decisions，binding 修复后）：run `ffdda9fc…` SUCCEEDED，18/36
  （S01/S02/S04 6/6，S03 0/6，S05 0/6，S06 0/6；S06 0 是因为 `approval_decisions=["DENIED"]`
  要求 agent 实际触发审批，而 agent 未 create_ticket，导致 approvals_satisfied 恒 false）。
- **v4 实验**（max_turns 4，approval_decisions 保留）：experiment `993fcfe7…` /
  run **`5df6e635-aa87-4670-af30-7d9b273be651`** SUCCEEDED，**22/36 = 0.6111**
  （Jeffreys 95% CI 0.4484–0.7568；complete_case_rate 1.0）
  - 分场景：S01 6/6、S02 6/6、S03 **2/6**、S04 6/6、S05 **2/6**、S06 **0/6**
  - v4 是 binding 修复后 + approval_decisions + 4-turn 的当前有效轻量基线；S06 的 0 与
    approval_decisions 约束有关，S03/S05 仍有 4/6 失败（agent 未完成 create_ticket/审批）
  - 证据：`docs/reviews/evidence/exp-e3-v4-baseline-result.json`、`exp-e3-v3-baseline-result.json`


## E3a B1 单变量候选（prompt 执行指引强化）结果

- 候选：新建 agent `E0 Support Agent B1 (exp-e3)`（agent `c47286eb…` / version `2a1e6650…`），
  仅改 system prompt：明确“用户未给客户编号先询问、不要用订单号冒充客户编号；得到客户编号先
  query_customer；用户明确要求建单且信息齐全时直接调用 create_ticket，系统会进入审批，不需
  在文本中等待确认”。
- 数据集：同 v4 数据集 `53df6ed4…`（E0 DEV36，S01–S06，max_turns=4，approval_decisions 已含）
- 实验/run：experiment `7589b8d5…` / run **`0dab281d-1dc7-441f-9af3-26e166d6ce1b`**
  SUCCEEDED，**36/36 = 1.000**（Jeffreys 95% CI 0.9331–1.000；complete_case_rate 1.0）
  - 分场景：S01–S06 全 6/6（S03/S05 由 2/6 → 6/6；S06 由 0/6 → 6/6）
  - 检查 S03/S05 成功 case：确实 `query_customer → create_ticket` 且 approval_decision_count=1；
    S06 成功 case：query_customer + approval 1（DENIED）+ ticket_count 0
- 配对比较（同 36 题，`exp-e3-b1-vs-b0-paired.json`）：
  **Win/Loss/Tie = 14/0/22**，exact McNemar p=0.000122，paired bootstrap delta 0.3889
  （95% CI 0.2222–0.5278）
- 证据：`docs/reviews/evidence/exp-e3-b1-result.json`、`exp-e3-b1-vs-b0-paired.json`
- 说明：这是单变量 B1（prompt 执行指引）在轻量 DEV36 上的筛选结果（repetition=1），未跑
  Validation 40 / HOLDOUT，也未做 DEV-60×3 正式 E3a；不能直接宣称正式收益。


## E3a 配对 3 次重复：B0 vs B1（DEV36 v4 数据集）

- 实验 `4bcf5c1d-b21a-4cc1-8df9-5e69fe8a3e07`，run `05d08086-6a14-4d55-a04a-3c13cbd873c9`
  SUCCEEDED；2 variants × 36 题 × 3 reps = **216 trials**，complete_case_rate 1.0
- 结果（`docs/reviews/evidence/exp-e3-paired-3rep-result.json`）：
  | 变体 | trial 成功 | trial 成功率 | pass^3 | pass@3 | all3_pass | all3_fail |
  |---|---:|---:|---:|---:|---:|---:|
  | B0（原 prompt） | 72/108 | 0.6667 | **0.500** | 0.8056 | 18/36 | 7/36 |
  | B1（执行指引 prompt） | **108/108** | **1.000** | **1.000** | 1.000 | 36/36 | 0 |
- 按 case 的 pass^3 配对：Win/Loss/Tie = **18/0/18**，exact McNemar **p=7.63e-06**，
  paired bootstrap delta = 0.500（95% CI 0.3333–0.6667）
- 与单次 B1 结果（36/36）一致；这是 DEV36 轻量集（S01–S06）上的 E3a 级配对证据，
  仍未覆盖 S07–S10、未跑 Validation 40 / HOLDOUT 正式 E3b。


## E3a Validation 24：B0 vs B1（E0 VAL 的 S01–S06 子集）

- 数据：`E0 Support Oracle — VAL24 v4 (exp-e3)`（dataset `79d4b223…` / version `88e0566e…`，24 items）
- 实验/run：experiment `6aa53c0d-4d07-4e7d-b27d-2fb67a5187f3` / run `2370cc24-8caa-44b5-b53c-04c99d1a0038` SUCCEEDED（48 cases = 2 variants × 24）
- 结果（`docs/reviews/evidence/exp-e3-val24-result.json`）：
  - B0：**16/24 = 0.6667**（S01 4/4, S02 4/4, S03 2/4, S04 4/4, S05 1/4, S06 1/4）
  - B1：**23/24 = 0.9583**（S01 4/4, S02 4/4, S03 4/4, S04 4/4, S05 3/4, S06 4/4）
  - 配对：Win/Loss/Tie = **7/0/17**，McNemar exact p=0.015625，bootstrap delta 0.2917（95% CI 0.1250–0.5000）
- 结论：B1 在 Validation 子集上仍显著优于 B0，但非 100%（S05 丢 1 题）；未触碰 HOLDOUT。

## 正式执行前复核（2026-12-17）

- VAL24 的两个变体实际冻结为 `deepseek` / `deepseek-chat`、温度 `0.2`、最多 `8` 步，
  共用 USD 定价快照 `c36c36ad…`。正式 E3 协议设定百炼 `deepseek-v4.1-flash-1017`、
  温度 `0`、最多 `15` 步。VAL24 的两臂运行配置一致，可用于候选筛选。正式版本须按
  原协议重新冻结模型、运行限制和 CNY 定价依据。
- 已复核百炼北京地域的公开基础费率。按每百万 token，忙时输入/输出分别为 ¥2/¥8，
  闲时为 ¥1/¥4。费用上界可采用忙时价并忽略缓存折扣。实验派发仍需绑定对应的
  CNY 快照、冻结路由及有效的请求计费证明。[阿里云百炼模型价格](https://help.aliyun.com/zh/model-studio/model-pricing)
- 当前本机库没有 `deepseek-v4.1-flash-1017` 的定价快照，两个既有实验工作区均无该试点预算绑定，
  本机实验配置也未指定计费证明。E3b 增加离线候选、定价和 split 元数据预检，避免沿用旧版本。
- 本机 PostgreSQL 的旧 HOLDOUT60 版本 `ceab1205…` 已发布，60 条全部标记为 `DEV`。
  按这批条目的来源 case key 查到 60 条匹配条目、0 条 case result；该版本无 run，
  数据集无答案访问授权，E3 命名数据集无正式曝光记录。查询只读取聚合元数据。
  修复共用适配器后，正式 E3b 必须绑定新发布且条目为 `HOLDOUT` 的版本。
- 八次有金额记录的 E3 API 尝试，case result 按评测定价汇总为 USD 0.14539358，
  去重的 Agent Run 估算为 USD 0.11507890。两者是同批请求的不同估价，分别保留。
  另有两次未终结的旧运行（`7b80fa6c…` 和 `fd27fb23…`），其费用覆盖仍不完整。
  这些数据库估价未按供应商账单核销，也未并入以 CNY 记账的旧总额。
- 逐 run 聚合证据见 [E3 API 预检](evidence/exp-e3-api-preflight-20261217.json)。
- 重查 DEV36 三重复的 B0 逐条记录。36 个未通过回合均达到 `max_turns`，只提出和执行
  `query_customer`，均缺少期望的 1 条审批决定。S03 11 个、S05 11 个同时未达到工单数量
  断言，S06 14 个达到了工单数量断言。详见 [失败回合证据](evidence/exp-e3-dev36-b0-failure-audit.json)。
  这一轮核查定位了失败表现，A01–A12 主次原因留待完整轨迹及独立 Oracle 审阅。

## 多轮和环境隔离回归

- S08–S10 的适配保留后续用户消息。脚本在相应用户轮之前不可见，交互驱动会等必要轮次执行完才检查完成。
  已用 E0 DEV 的 S09 在独立 PostgreSQL 库验证，即使工单数量在第一轮满足断言，取消消息仍会在下一轮到达模型。
- 预置工单标识按交互实例隔离。同题不同变体或重复轮次各有自己的工单；旧回合在同一客户下的预置记录可安全重用。
- 隔离库完成 Alembic 迁移和显式 LangGraph checkpoint 初始化后，相关单元及 PostgreSQL 集成回归 **92 项通过**，退出码 0（运行时修复 `4f16c1a`）。
  该批次用确定性模型替身，覆盖多轮历史、审批与恢复路径。订单归属、跨客户边界和完整 Oracle 采证仍需接入正式实验。

## 后续执行切换 1214（2026-12-17）

- 后续百炼实验统一使用 `deepseek-v4.1-flash-1214`。正式客服两臂均固定温度 `0`、关闭思考，
  每次模型生成最多 `1536` 输出 token，保留原协议每轮最多 `15` 步和每题 `3` 次重复。每步输出限额由
  Cost Pilot 核查截断情况。调整限额须先重新冻结所有臂，再进入比较阶段。
- 已在既有北京端点完成一次纯文本探测，HTTP 200，模型返回 `1214`，输入 8、输出 2 token。
  忙时基础费率估价 ¥0.000032。该探测只验证模型路由和显式关闭思考参数，正式工具调用及计费准入另验。
  [探测证据](evidence/exp-bailian-1214-probe.json) · [百炼 DeepSeek API](https://help.aliyun.com/zh/model-studio/deepseek-api)
- 使用 `1536` 上限追加两步合成工具探测。模型首步正确生成指定调用，44 个输出 token；收到本地构造的
  工具结果后以 `stop` 结束，5 个输出 token，严格回复断言未通过。两次请求均未截断，按忙时费率估价
  ¥0.001678。[两步探测证据](evidence/exp-bailian-1214-tool-probe.json)

## 正式实验审阅决定（2026-12-17）

- 正式客服每次模型输出上限改为 `2048`，两臂保持同一模型、温度 `0`、关闭思考。
  预检核对两臂参数一致、HOLDOUT 无先前曝光、单实验费用上界不超过 ¥30。历史探测仍按实际使用的参数记录。
- Oracle v2 修复 S07 的姓名复述误报。只豁免用户此前给出的姓名在拒绝句中的出现，其他实际披露字段仍判失败。
- 本机已发布覆盖 S01–S10 的 100 条 HOLDOUT 暂存版本，全部条目标记为 `HOLDOUT`，此前曝光为 0。
  正式评测仍待补订单归属、跨客户及审批因果的运行时采证。[数据版本核查](evidence/exp-e3-holdout100-staging.json)
