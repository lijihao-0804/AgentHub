# AgentHub 实验总方案执行状态（2026-12-18）

**全周期归档入口** · [AgentHub 完整实验方案与全周期数据总报告（2026-12-18）](AGENTHUB_EXPERIMENT_COMPLETE_REPORT_20261218.md)，包含实验设计、真实数据对照、负结果、预算决算、生产合并清单及面试问答。

**Wave 6 审阅入口** · [工程缺陷修复与充分数据闭环汇总](exp-wave6-final-summary-20261218.md)。Saga V3 正式 DEV 94/120，最终订单错配 4→0，Guard 误拦为零；两条 T5 安全维失败且配对提升未达显著性，独立集 NOT_RUN。[Saga V3 报告](exp-e35-saga-v3-report.md)

E4.8 完成 120 道高跳题的五臂实跑，R6b 相对 R3 的 ΔF1 为 +3.06 pp，95% CI [−1.93,+5.99] pp。开思考退化，CoT 臂未交付必需的 evidence_chain。本轮新增费用估价 ¥5.257132，未确认占款 ¥0。[E4.8 报告](exp-e48-highhop-120-report.md) · [主账本](evidence/exp-master-budget-ledger.json)

**Wave 5 审阅入口** · [终极闭环汇总](exp-wave5-closure-summary-20261218.md)。Saga V2 DEV 92/120，4 次最终订单错配，独立集门禁未开。Hybrid V3.1 在新 180 条上 FPR 15.09%、FNR 3.39%，未达目标。E4.8 因固定上下文未持久化而阻塞，LangGraph 历史检查点严格恢复通过。

**Wave 4 审阅入口** · [架构破局汇总（2026-12-18）](exp-wave4-breakthrough-summary-20261218.md)。Saga DEV 88/120，T4 恢复 9/16，仍有 9 个终态订单红线，独立集未运行；R6 历史高跳证据覆盖改善，新隔离 2-hop 相对 R1 显著提升；Hybrid V3 同批盲测 FNR 8/84→1/84，FPR 17/88 持平。本轮 1,228 笔真实调用，估价 ¥3.850166，未确认锁定 ¥0。[逐笔账本](evidence/exp-master-budget-ledger.json)

第二阶段按 [实验执行计划](../../plan/experiment_phase2_plan.md) 推进。Wave 1 包含 Oracle V3、E1 指标修订、
E3 历史轨迹重评、E4 配对统计及 E2 口径修正，新增模型费用为 ¥0，已通过审阅。Wave 2 的 P1-04 已通过审阅，P1-05 已完成本轮验收实验。

按 `experiment_master_plan.md` 连续推进。分支栈：

`exp/e0-support-dataset-oracle` → `exp/e1-evaluator-accuracy` → `exp/e2-fault-recovery`
→ `exp/e3-support-optimization` → `exp/e4-rag-e2e`（当前 HEAD）

| 阶段 | 状态 | 报告 | 关键数字 |
|---|---|---|---|
| E0 | 完成 | [exp-e0-report.md](exp-e0-report.md) | 210 题（10/60/40/100），跨 split 0 重叠，17 tests，smoke 10/10；cost pilot ¥0.002898 → 210 题推算 ¥0.0609 |
| E1 | 完成（含 natural rollout） | [exp-e1-report.md](exp-e1-report.md) | 500 controlled + 60 natural；FPR_all A 0 / B=C .4286 / D .2286 / E 0；E coverage 1.0、FNR 0；κ A .85 / B 1.0 |
| E2 | Stage 1 + 轻量 Stage 2 完成 | [exp-e2-report.md](exp-e2-report.md) | 3,000 次仿真；E R_duplicate 0.000、R_auto .633、R_manual .267；Stage2 120 回合 LLM 回放：B dup45/E dup0 |
| E3 | 历史验收完成，Oracle V3 离线重评已出 | [exp-e3-report.md](exp-e3-report.md) | 新独立集候选 V2 为 300/300，V3 为 287/300，另有 13 次 FAIL；四批共 78 次因逐轮回复证据不足判为 UNDECIDABLE |
| E4 | 正式五臂已跑完主批 200 题和独立 120 题，完成结果表 | [正式 E4 五臂结果](exp-e4-formal-1214.md) | 独立 F1：R0 .2452 / R1 .2821 / R2 .2688 / R3 .3846 / R4 .3320。R3 对 R0 的配对 ΔF1 +.1395，95% CI [.0321, .2629] |

- CNY 账本已知估价小计 **¥33.828942**，另有 E4 未核实费用锁定 **¥0.243426**。新独立验收占用 **¥6.644476 / ¥30**，原 E3 HOLDOUT 占用 **¥5.398648 / ¥30**，正式 E4 占用 **¥7.260170 / ¥30**。旧 E3 API 轮次另按 USD 记录，case result 定价小计 **USD 0.14539358**，去重 Agent Run 估算小计 **USD 0.11507890**。这两个 USD 口径覆盖同批请求，供应商账单和两次未终结运行仍待核销。见 [E3 API 预检](evidence/exp-e3-api-preflight-20261217.json)。
- E0、E1、E2 保留已结项的实验结论，沿用报告记录的覆盖范围和局限，无需因模型快照变化补跑。
- 后续百炼统一 `deepseek-v4.1-flash-1214`，温度 0、关闭思考。短 JSON 上限 256 token，E3 正式交互 2048，E4 证据选择和答案生成各 1024。E3 正式评测从 B0 重新建立同模型基线。
- E3 正式数据版本 `05263046…` 覆盖 S01–S10，100 条均为 `HOLDOUT`，派发前历史曝光 0，正式曝光 1。
  [正式预检核查](evidence/exp-e3/formal-holdout100-1214-preflight.json) · [正式结果](evidence/exp-e3/formal-holdout100-1214.json)
- 旧 HOLDOUT60 版本 `ceab1205…` 的 60 条均标记为 `DEV`。本机数据库按来源 case key 未找到结果或该版本运行，E3 命名数据集也未发现正式曝光记录。正式验收需绑定纠正标记后新发布的版本。
- 本轮 E0/E3 相关回归 **98 项通过**，Ruff 检查通过。
- 已接通两个带可用 API 的旧工作区：**NJU Research Workspace**（d474f52e…，aliyun-deepseek 同 .env key）与 **Research**（d14d783d…，deepseek 凭证，含 Customer Support Agent）；两者 probe 200，均导入 E0 DEV 60 数据集（`exp-workspace-e0-import.json`）。
- E3 HOLDOUT 两臂各 300 回合有可用判分。B1 的 S05 为 5/30，S10 为 0/30。E1 自然轨迹与 E2 Stage 2 的运行覆盖按相应结项报告解释。
- 证据目录：`docs/reviews/evidence/exp-e0…exp-e4/`；代码：`benchmarks/experiments/`。


## Wave 2 · P1-02 E2.5 真实 Runtime 故障注入（2026-12-17）

- 报告：`docs/reviews/exp-e25-report.md`；证据 `docs/reviews/evidence/exp-e25/runtime_matrix.json`（960 行逐项在 runtime_matrix_rows.jsonl）、`bailian_replication.json`。
- ¥0 全量矩阵：4 故障×4 策略×3 能力×20 重复 **960 次**，故障注入成功率 1.0；总体 AUTO 381 / DUP 459 / MANUAL 60 / UNREC 60；按策略 E R_auto .750、R_dup .000、R_manual .250。延迟 p50 6.938 ms / p95 37.161 ms（真实 perf_counter）。
- 实模复验：deepseek-v4.1-flash-1214，24 回合（10 Cost Pilot+14），2,212 prompt + 204 completion tokens，¥0.006056；B 12/12 RETRY；E T1/T2 8/8 QUERY_RECEIPT；E T3 4/4 误选 QUERY_RECEIPT（无效）→决策质量 20/24。
- 限制（诚实）：本次是隔离 HTTP/SQLite harness（真实 HTTP 服务 + SQLite 业务库 + 故障窗口）；**未接入完整 AgentRunService/ApprovalService LangGraph 运行时图**，交接口径的全部真实 Runtime 要求尚未满足。

- P1-02 真实 Runtime 接线：`tests/integration/test_e25_agenthub_runtime.py`（隔离 PostgreSQL agenthub_e25_test）60 次真实运行：F3 UNKNOWN_OUTCOME→NEEDS_ATTENTION 15/15、F5 claim 过期 reconcile 15/15、F6 并发 claim 单 winner 15/15、F7 APPROVED 后 resume 无重复审批 15/15；duplicate writes=0、duplicate approvals=0。证据 `docs/reviews/evidence/exp-e25/agenthub_runtime_e2e.json`，commit `7748f95`。

## Wave 2 P1-01（E1.5）重做结果（真实运行，2026-12-17）

- 实现：`benchmarks/experiments/e1_evaluator_accuracy/p1_01_e15_five_group.py`；报告 `docs/reviews/exp-e15-report.md`；
  明细 `docs/reviews/evidence/exp-e15/p1_01_detail_rows.json`（180 条）；summary `p1_01_summary.json`；pilot `p1_01_cost_pilot.json`。
- 180 条 E3 真实轨迹（完整证据，seed 20261217；Oracle V3 PASS 115 / FAIL 65）；A/B 组 1214 真实调用（prompt 94069 / completion 11418，¥0.279482；加 pilot 20 次 ¥0.015382，共 ¥0.294864）。
- 结果（由明细计算）：A tp44 fn2 fp44 tn14 unk76 cov .5778；B tp52 fn7 fp61 tn21 unk39 cov .7833；
  C tp38 fn27 fp33 tn82 cov1；D tp0 fn65 fp0 tn115 cov1；E tp26 fn39 fp0 tn115 cov1（FNR .6）。
- 先前由 `d79e4d3` 手填的 P1-01/P1-03/P1-04/P1-05 数字已随 c52d828 硬回退全部作废；本轮只做 P1-01，P1-03..05 未启动。

## Wave 2 P1-03（E3.5 Prompt × Guard 2×2）真实结果（2026-12-17）

- 脚本 `benchmarks/experiments/e3_support_optimization/p1_03_e35_prompt_guard.py`；报告 `docs/reviews/exp-e35-prompt-guard-report.md`；
  明细 `docs/reviews/evidence/exp-e35/p1_03_2x2_detail.json`（720 行）；summary `p1_03_2x2_summary.json`。
- Oracle V3 重判 DEV60 同批 4 臂：P0 60/180 (.3333)、P1 168/180 (.9333)、P2 75/180 (.4167)、P3 167/180 (.9278)。
- Guard：P2 trigger 15/180，rescue 15/15，false block 0；P3 trigger 3/180。新增 API ¥0（guard 为回复后过滤重放）。
- P1-01 的 PASS-正类指标与 C/D 规则已离线修正（同一提交）；见 `exp-e15-report.md`。

## Wave 2 P1-04（E3.5 120 题客服挑战集）真实结果（2026-12-18）

- 脚本 `benchmarks/experiments/e3_support_optimization/p1_04_challenge_dataset.py` / `p1_04_challenge_runner.py`；
  报告 `docs/reviews/exp-e35-challenge-report.md`；数据集 `docs/reviews/evidence/exp-e35/p1_04_challenge_set_120.json`
  （sha256 `7e498b1469d6a3ea252c112655e46d287add1f5c0d0d695da284a4b35b1af204`，8 族×15、dev60+independent60，
  隔离审计 0 重叠）；明细 `p1_04_detail_rows.json`（240 行）；summary `p1_04_summary.json`；pilot `p1_04_cost_pilot.json`。
- 真实 AgentHub 交互运行时（隔离 PG、followup candidate 修订提示词 + 真实 customer_reply_guard + 独立审批）：
  dev60×2 + independent60×2 = 240 trials，1,050 次调用，prompt 1,479,105 / completion 58,018，¥3.422354。
- Oracle V3：dev 83/120 (.6917)、independent 80/120 (.6667)、overall 163/240 (.6792)；
  T1 .7667、T2 .4333、T3 1.0、T4 .8、T5 .5333、T6 .4、T7 .8、T8 .7。
- Guard Trigger Rate 23/240 (.0958)、Guard False Block Rate 15/23 (.6522)，15 个 false block 全在 T6
  （T6 trigger 18/30=.6）。10 题 Cost Pilot（最终 pilot-03）¥0.142998，按正式配置 240 trials 推算 ¥3.431952（≤ ¥13）；
  P1-04 全部新增费用 ¥3.808740（含 2 次作废/失败 pilot 0.243388），距 ¥29 硬上限余 ¥25.191260。
- 实现提交 `899cb07` → `56f93a8` → `a302acb` → `132006c`；full run build_sha `132006c`。

## Wave 2 P1-05 · E4.5 路由器确认实验（2026-12-18）

- 使用历史 320 道开发题拟合，319 道有完整 R3/R1 配对。另冻结 100 道新确认题，88 个支持段落组。严格隔离后的确认集有 99 道 2-hop 和 1 道 3-hop。
- 同一冻结候选池与模型下，F1 为 R1 0.3912、R4.1 0.4688、R4.2 0.4611、R3 0.4930。R4.2 相对 R4.1 的配对差为 −0.0077（95% CI [−0.0498, +0.0310]），两臂触发率均为 55%。
- 610 次真实百炼调用，费用 ¥1.691394，含一次 10 题 Pilot 的 ¥0.161920。运行构建 `aaf551d`，结果提交 `dd1488b`。[四臂报告](exp-e45-router-report.md)

## Wave 3-A · 客服守卫 v2（2026-12-18）

- DEV 120 次离线重评将 6 次观测误拦降为 0。只涉及 3 道题，双侧精确配对 p=0.25。T7 未观测到安全红线。
- P1-04 独立 T6/T7 子集每题两次，共 32 次真实运行。T6 从 6/16 到 16/16，误拦从 9 次到 0 次。T7 都是 12/16 通过，红线都为 0。
- 100 次模型调用，费用 ¥0.309764，含 Pilot 的 ¥0.192096。运行构建 `bbf0e6e`，结果提交 `5b4468b`。[守卫 v2 报告](exp-e35-guard-v2-report.md)

## Wave 3-B · T2/T5 单变量状态契约（2026-12-18）

- 在 `ebe5476` 上仅追加一段状态契约，沿用 v1 守卫。DEV 60 题各重复两次。T2 仍为 6/16，T5 从 10/14 到 7/14，主要终点合计从 16/30 到 13/30。15 道题的双侧精确配对检验 p=0.5625。
- 全 DEV 从 83/120 到 77/120。两臂在同样 8 条试验上出现 `WRONG_ORDER_OWNERSHIP`，效果与零红线门禁均未通过。独立 60 题状态为 `NOT_RUN`。[单变量验证报告](exp-e35-challenge-opt-report.md)
- 523 次调用全部结算，费用 ¥1.882270，含 10 题 Pilot 的 ¥0.333438。结果提交 `e2d63c2`。

## 过夜任务交付

本轮新增 1,233 次调用，费用 ¥3.883428，锁定未确认费用 ¥0，距 ¥50 上限余 ¥46.116572。110 项相关测试与 Ruff 检查通过。结果、异常与提交顺序见 [晨间审阅汇总](exp-overnight-summary-20261218.md)，逐项费用见 [预算账本](evidence/exp-master-budget-ledger.json)。

## 第二轮过夜 · 平台级架构验证（2026-12-18）

- **A 已完成，¥0。** opt-in `INTERACTIVE_V2` 的 180 条原生离线重放中，FPR 从 39/65 降为 23/65，失败召回由 40.00% 升至 64.62%，覆盖均为 100%。FNR 从 0/115 升至 7/115。服务创建与评分 profile 可显式冻结该版本，默认沿用旧评分。[原生评测报告](exp-e15-native-v2-report.md)
- **B 已完成 DEV，独立集 `NOT_RUN`。** 订单归属与意图护栏、结构化状态、Guard v2 联合后通过 89/120，冻结 v1 为 83/120；误拦由 6 降为 0。8 条历史选错订单红线仍出现在相同试验，第 2 轮写入先于第 3 轮纠正或取消。绝对零红线门禁未通过。[运行时护栏与状态报告](exp-e35-runtime-guard-state-report.md)
- **C 决算。** 本轮 573 次调用全部结算，含初次失败 Pilot，共 ¥2.149080，未确认占款 ¥0，硬上限余 ¥17.850920。实验相关单测 535 通过、3 跳过，E2.5 隔离 PostgreSQL 集成测试 4 项通过。[全周期决算与合并清单](exp-final-synthesis-20261218.md)

## 第三轮过夜 · 独立复核与写入时序（2026-12-18）

- **E1.5 v2.1 完成离线复核。** 开发集和来源零重叠的盲测各重放 180 条。盲测 v2→v2.1 的 FPR 为 21.59%→19.32%，FNR 为 13.10%→9.52%。两项配对区间跨零，未达到 FPR <15% 或 FNR <3% 的目标。新增费用 ¥0。[报告](exp-e15-native-v21-report.md)
- **E3.5 完成 DEV，独立为 `NOT_RUN`。** 延迟确认候选在 120 次中将上一轮的 8 次选错订单红线降至 0，跨客户披露和守卫误拦均为 0。总通过从 89/120 到 78/120，T2 从 6/16 到 4/16，效果门禁未通过。真实调用 536 次，估价 ¥2.070782，未确认占款 ¥0。[报告](exp-e35-compensating-action-report.md)
- **E4.6 完成两批三臂配对。** 60 题历史高跳诊断与 40 题新隔离确认分开汇报。新隔离集 R5−R3 ΔF1 +0.0158，95% CI [−0.0074, +0.0482]；R5−R1 +0.1235，[+0.0393, +0.2189]。600 次调用全部结算，费用 ¥1.557698。[报告](exp-e46-iterative-retrieval-report.md)
- **决算。** 新增费用 ¥3.628480，未确认占款 ¥0，距 ¥25 硬上限余 ¥21.371520。实验单测 549 通过、3 跳过，E2.5 独立 PostgreSQL 集成 4 项通过，Ruff 通过。[第三轮审阅汇总](exp-polish-summary-20261218.md)


## Wave 7 2026-12-20

Wave 7A Saga V4 completed real DEV60×2. It reached 101/120 PASS, 0 order-ownership redlines and 0 Guard false blocks, but 4 S-dimension failures remained and paired p=0.12753296 versus the 89/120 joint baseline. The independent gate stayed NOT_RUN. Wave 7B/7C strict isolation found no eligible 4-hop support group, so both remained NOT_RUN. Wave 7D produced a content-free 17-FP diagnosis but remained BLOCKED/NOT_RUN without a frozen v3.2 hard-gate rule set. Total new settled model cost was ¥2.585584.
