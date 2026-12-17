# P1-04 → P1-05 交接文档（E3.5 挑战集收口，下一步 E4.5 路由器）

日期：2026-12-18（Asia/Shanghai） · 分支：`exp/e4-rag-e2e` · 状态：**P1-04 已完成，已停机等待审阅；P1-05 未启动**。

> 用户指令：P1-04 完成后立即停止汇报，等待审阅通过；**审阅通过前不要启动 P1-05**。

## 1. 基线与环境（已核验）

- 启动前 `HEAD` 原为旧的 `08bd0fb`（还有 `40737ba`）；已按指令 `git reset --hard 25aeb40`，未动 4 个未跟踪
  WIP 文件（`benchmarks/experiments/e4_rag_e2e/results/`、`benchmarks/experiments/workspace_e0_holdout_adapter.py`、
  `docs/reviews/agenthub-governance-design-review-20261209.md`、`docs/reviews/evidence/exp-e3-e0-holdout60-adapter.json`）。
- 干净基线：`25aeb40`（`docs(p1-03): record commit sha`）。本轮提交栈（自上而下）：
  - `132006c` fix(p1-04): full run uses 2 repetitions per split within budget — **full run 的 build_sha**
  - `a302acb` fix(p1-04): polish challenge wording (product/fault) and pilot-03
  - `56f93a8` fix(p1-04): seed missing T6 foreign order fixture; pilot retry name
  - `899cb07` feat(p1-04): E3.5 120-case challenge set + real interactive runner
  - 文档/账本提交见 `git log` 最新一条（本交接文档所在 commit）。
- 隔离 PostgreSQL `agenthub_e3_platform_1214_20261217` 与 `.scratch/e3-platform-1214-20261217/` 在 reset 后完好
  （13 个旧 experiment run 都在）。`bootstrap_platform` / `publish_followup_candidate` 可直接复用。

## 2. 本轮要交的 P1-04 工件（都可复查）

| 工件 | 路径 |
|---|---|
| 数据集（120 题，冻结） | `docs/reviews/evidence/exp-e35/p1_04_challenge_set_120.json` |
| 数据集 manifest（SHA-256 + 隔离审计） | `docs/reviews/evidence/exp-e35/p1_04_challenge_set_manifest.json` |
| 逐条明细（240 行 = 240 trials） | `docs/reviews/evidence/exp-e35/p1_04_detail_rows.json` |
| 汇总 | `docs/reviews/evidence/exp-e35/p1_04_summary.json` |
| 10 题 Cost Pilot（含 2 次早期尝试） | `docs/reviews/evidence/exp-e35/p1_04_cost_pilot.json` |
| run 元数据（run id / build sha / budgets） | `docs/reviews/evidence/exp-e35/p1_04_run_meta.json` |
| 报告 | `docs/reviews/exp-e35-challenge-report.md` |
| 数据集构造 | `benchmarks/experiments/e3_support_optimization/p1_04_challenge_dataset.py` |
| 运行器（pilot/full/aggregate/pilot-evidence） | `benchmarks/experiments/e3_support_optimization/p1_04_challenge_runner.py` |
| 单测（数据集） | `tests/unit/test_p1_04_e35_challenge_dataset.py` |
| 单测（证据） | `tests/unit/test_p1_04_e35_evidence.py` |
| 账本 | `docs/reviews/evidence/exp-master-budget-ledger.json` → `wave2_p1_04` |
| 状态 | `docs/reviews/exp-master-status.md` 末尾 P1-04 节 |

冻结数据集 sha256：`7e498b1469d6a3ea252c112655e46d287add1f5c0d0d695da284a4b35b1af204`
（serialized `1b9976bc772be4b6122d4a2a3ec897de766d152c29d05aa27b90e61190e75ac1`）。
**任何对数据集的改动都必须先重新 freeze，并用新的 sha；已发表/被引用的 sha 不要改写。**

## 3. 关键数字（从逐条明细计算，可复查）

- 数据：8 template family × 15 = 120；60 dev / 60 independent；隔离审计 4 个 overlap 全 0；多轮 120/120。
- 运行：dev60×2 + independent60×2 = **240 trials**，1,050 calls，prompt 1,479,105 / completion 58,018，**¥3.422354**。
  - dev run `c1ea24de-5885-48ef-8bde-e95f9deecada`；independent run `3d7060cd-d851-4295-8b65-8103eedb629b`。
  - 最终 pilot-03 `6621f6c5-005a-4b31-af66-b7b93d09765c`（10 题，44 calls，62,287/2,303，¥0.142998，按正式配置 240 trials 推算 ¥3.431952）。
  - 早先 pilot-01 FAILED（fixture FK）¥0.121426；pilot-02 SUCCEEDED 但 pre-polish 数据被取代 ¥0.121962。
- Oracle V3：dev 83/120 (.6917)，independent 80/120 (.6667)，overall 163/240 (.6792)；
  T1 .7667 / T2 .4333 / T3 1.0 / T4 .8 / T5 .5333 / T6 .4 / T7 .8 / T8 .7。
- **Guard Trigger Rate 23/240 = .0958；Guard False Block Rate 15/23 = .6522**；15 个 false block 全在 T6（T6 trigger 18/30=.6；
  T7 5/30 触发但 0 false block，触发后仍 PASS）。这是负面治理结论，不得藏。
- 预算：P1-04 全部新增费用 **¥3.808740**（含 3 次 pilot），距 P1-04+P1-05 的 ¥29 硬上限 **余 ¥25.191260**。
  - 已入账：`exp-master-budget-ledger.json` → `wave2_p1_04`（`cost_cny 3.808740`、`full_cost_cny 3.422354`、
    `cost_pilot_cny 0.142998`、`prior_pilot_attempts_cny 0.243388`、`calls 1169`、tokens 1,645,782 / 64,647）。

## 4. 方法与诚信要点（审阅会看）

- P1-04 全程走**真实 AgentHub 交互运行时**：隔离 PG、`bootstrap_platform`、`publish_followup_candidate`（B1 prompt+POLICY）、
  `BudgetedE3BailianAdapter`（deepseek-v4.1-flash-1214，T=0，thinking 关，max_tokens 2048）、
  **真实 `customer_reply_guard`**（逐次 model response 真实替换 REFUSAL）、独立 approver context、`E3PlatformDriver`。
- 判分只用 `IndependentBusinessOracle` V3（`e0_oracle`，B/P/R/S 四维），未自写打分，未裸调 `/chat/completions`。
- `p1_04_detail_rows.json` 每条含：case_id/split/template_family/template_id/repetition_index/run_id/case_result_id/agent_run_ids、
  oracle_v3_label + reason_codes + dimensions、prompt_tokens、completion_tokens、total_tokens、latency_ms（driver 的
  `time.perf_counter` 实测）、finish_reason（最后一个真实 model call 的值）+ finish_reasons（全部 call）、model_calls、
  model_latency_ms（我们 wrapper 的 perf_counter）、guard_triggered/guard_event_count/guard_false_block/pre_guard_label、
  stop_reason、executed_turn_count、approval_decision_count、executed_tool_sequence、actual_write_count。
- `guard_false_block` 定义：`guard_triggered` 且该触发轮 pre-guard 回复的 Oracle V3 重评为 PASS（`pre_guard_label`）
  且 post-guard 判非 PASS；`pre_guard_label` 是从 `guard_audit.json` 的 `pre_content` 做**反事实重评**（不是第二次模型调用）。
- 3 次 pilot（1 失败 + 1 被取代 + 1 最终）全部消费入账，不删不隐藏。`p1_04_cost_pilot.json` 有 `failed_first_attempt`
  与 `superseded_attempt`。
- Oracle V3 的 S01/S06/S07/S09/S10 场景专用分支不适用于 T1–T8（scenario_id 是 T1..T8），只用通用 BPRS 检查；报告已写明。

## 5. 本轮踩过/修过的坑（下一轮别再踩）

1. T6 v0/v4 的 foreign ticket 引用了 foreign order 但 `orders` 没这一行 → `seed_fixture` SQLite FK 失败
   `EVALUATION_CASE_FAILED`（pilot-01 run FAILED）。已补 `other_order` 并在 validate 增加引用完整性检查
   （`P104_TICKET_REFERENCE_INVALID` / `P104_ORDER_CUSTOMER_REF_INVALID`）。**自建 fixture 后先 seed 一遍再跑钱**。
2. 模板里硬写“打印机”而 product 随机成了别物；`_FAULTS` 的词与 product 不搭。已 unify，`_FAULTS` 改为通用故障词。
3. `EvaluationExperimentCaseResult.observation["e0_oracle"]` 的 label 可能与自建重算不一致：`runs[-1].final_output`
   可能是 `None`（CANCELLED turn），原始 projection 用 `final_output or ""`；重算要 `replies[-1] or ""` 才一致
   （含 `REPLY_NONEMPTY`）。`_read_run_detail` 有 assert 防漂移。
4. `create_and_run_e3_experiment` 要传 async session（```async with db() as session``），且 create 返回的
   `experiment.run.status` 还是 QUEUED（对象是创建时快照）——最终状态以 DB/`p1_04_run_meta.json` 为准。
5. `E3ModelBudget` 的一个 output 一个 sqlite（experiment_id=dir name，cap 5）——每轮新目录新预算；汇总费用
   用 detail 的 prompt*2+completion*8 重算，与 budget.occupied 一致。
6. 本轮所有实际花费必须留在 ledger；不要因为 pilot FAILED 没产出就漏记。

## 6. 下一步（等审阅通过后再启动）— P1-05 的入口与硬约束

**不要现在启动 P1-05。** 收到审阅通过后再开始，先读 `plan/experiment_phase2_plan.md` 的 P1-05 节与用户第 4 节原文。
- 脚本：`benchmarks/experiments/e4_rag_e2e/p1_05_router.py` 实现**真实 6 特征**：
  top5_avg_similarity、top5_source_doc_count、top1_top5_gap、top5_top12_gap、query_entity_coverage、
  content_duplication_rate。**不得**用 `len(chunk_id)/5` 冒充实体覆盖率、**不得**在测试集算阈值/中位数。
- 开发集：历史 320 题 = frozen-200 + independent-120（**两者都转为开发分析集**）；R4.1 多特征规则阈值+特征消融；
  R4.2 `scikit-learn` LogisticRegression / LightGBM 交叉验证预测 Δ=F1_R3−F1_R1，按 1[Δ>λC(x)] 决策。
- 全新隔离确认集 80–100 题：MuSiQue-Ans DEV 排除历史已曝光全部题目及支持段落连通组，记录 hash + 隔离审计 JSON。
- 先 10 题 Cost Pilot 确认 ≤ ¥12 剩余预算内；再真实调 Qwen3-Rerank + 百炼 deepseek-v4.1-flash-1214 跑
  **R1 / R4.1 / R4.2 / R3**，逐条明细含真实 query_id、6 特征值、路由决策、真实 token usage、真实 Answer EM/F1；
  分组 Bootstrap 95% CI 与质量-成本 Pareto 曲线。
- 交付：`docs/reviews/exp-e45-router-report.md`，更新 `exp-master-status.md`、`AGENTHUB_RAG_PROGRESS.md`、
  `exp-master-budget-ledger.json`、单测；`pytest` + `ruff check` 通过后提交审阅。
- **预算**：P1-04 之后 P1-05 可用额度仍 **¥25.191260**（¥29 硬上限 − P1-04 ¥3.808740），P1-05 自身 ≤ ¥12；
  每项大批量运行前必须先 10 题 Cost Pilot。
- 禁止：在测试集上算阈值/中位数（数据泄露）；用简易特征/伪特征；泄露答案/hop/测试 F1；手写结果。
- 相关既有入口可参考：`benchmarks/experiments/e4_rag_e2e/`（protocol.py、formal_run.py、adaptive_feature_audit.py 等）、
  `docs/reviews/evidence/exp-e4/`、`docs/reviews/exp-e4-formal-1214.md`。

## 7. 审阅 checklist（审阅人可直接按此核）

- [ ] `git show 132006c` 的 build sha 与 `p1_04_run_meta.json` 的 `build_sha` 一致；HEAD 是文档提交。
- [ ] dataset sha `7e498…` = manifest sha；120/60+60/8×15；isolation audit 全 0；validate 单元测试过。
- [ ] detail 240 行（dev 120 + ind 120），每条 oracle_v3_label/reason_codes/dimensions 存在；summary 所有数字可从 detail 重算。
- [ ] `p1_04_cost_pilot.json` 保留 120 次的原始估算字段。按正式配置 240 次重算为 ¥3.431952（≤ ¥13）；`failed_first_attempt`、
      `superseded_attempt` 费用都在 ledger。
- [ ] ledger `wave2_p1_04`：3.808740 与 `p1_04_summary` cost + 3 pilots 一致；剩余 25.191260。
- [ ] `pytest` + `ruff check` 全过（见 `docs/reviews/exp-e35-challenge-report.md` §5 命令/测试文件）。
- [ ] Guard 指标：trigger 23/240、false block 15/23 全部来自 detail（不是 0，不是手写）。
- [ ] 没有启动 P1-05（仅本交接文档提到）。
