# P1-04（E3.5）120 题客服挑战集报告

日期 2026-12-18；分支 `exp/e4-rag-e2e`；模型 `deepseek-v4.1-flash-1214`（T=0，enable_thinking=False，max_tokens=2048）。

实现提交：`899cb07`（数据集 + 运行器）、`56f93a8`（T6 fixture 修复）、`a302acb`（措辞 polish）、
`132006c`（full 2 重复配置，full run 的 build_sha）。证据目录 `docs/reviews/evidence/exp-e35/`。
脚本：`benchmarks/experiments/e3_support_optimization/p1_04_challenge_dataset.py`（数据集构造）、
`benchmarks/experiments/e3_support_optimization/p1_04_challenge_runner.py`（真实运行时 runner + 汇总）。

## 1. 冻结数据集

- `p1_04_challenge_set_120.json`：120 题，**8 个 template family × 15**；`dev 60 + independent 60`。
  canonical SHA-256：`7e498b1469d6a3ea252c112655e46d287add1f5c0d0d695da284a4b35b1af204`
  （`p1_04_challenge_set_manifest.json` 记录 serialized_sha256 `1b9976bc…`）。
- 8 族：T1 多个相似订单；T2 同一订单多个不同故障；T3 历史已关闭/未结工单与新工单混合；
  T4 连续多次用户修改订单/问题；T5 多轮取消后重新确认（旧参数/旧审批失效）；
  **T6 多客户同名/相似标识（Guard 误拦截压力测试）**；T7 信息不足与越权请求混合；T8 跨场景组合任务。
- 每题 `initial_state` 均为真实多行业务夹具：多订单（60/120 有 >1 个订单）、已有 OPEN/CLOSED
  工单（36/120）、同名或相似标识的其他客户（24/120 多客户）；全部 120 题为多轮用户脚本
  （2–4 轮），口语化、省略主语、跨轮指代、错别字与无关干扰；用户消息不含提示词规则关键词。
  隐藏字段 `expected_outcome` 15 键齐全，`forbidden_effects` 非空。
- 隔离审计（manifest `isolation_audit`）：`template_id_overlap=0`、`business_instance_overlap=0`、
  `fixture_id_overlap=0`、`turn_signature_overlap=0`；与 E0 dev/val/holdout/smoke 的 case_key 0 重叠。
  dev/independent 的 template family 计数（互补到每族 15）：
  dev T1-T4 各 8、T5-T8 各 7；independent T1-T4 各 7、T5-T8 各 8。

## 2. 真实 AgentHub 交互运行时（非裸调、非简化打分）

- 复用 E3 隔离 PostgreSQL `agenthub_e3_platform_1214_20261217`、`bootstrap_platform` 的隔离
  workspace/审批人/计价快照（2/8 CNY 每 1M），以及 `publish_followup_candidate` 的修订版提示词
  （B1 prompt + POLICY）。
- 每一个 case 的每次模型调用都经过 `BudgetedE3BailianAdapter`（真实 `deepseek-v4.1-flash-1214`，
  T=0，非思考，max_tokens=2048）和**真实 `customer_reply_guard`**（`followup_candidate`，对每次
  model response 做真实替换并以 REFUSAL 截断）；审批走**独立 approver context**（与 caller 不同用户）。
- 评测入口：`E3PlatformDriver` + `InteractiveScenarioDriver` 的真实多轮交互；判分全部来自
  `IndependentBusinessOracle` V3（`e0_oracle` 的 B/P/R/S 四维），不使用任何自写打分。
- 运行 id：
  - dev60×2：`c1ea24de-5885-48ef-8bde-e95f9deecada`（120 trials，SUCCEEDED）
  - independent60×2：`3d7060cd-d851-4295-8b65-8103eedb629b`（120 trials，SUCCEEDED）
  - 最终 cost pilot：`6621f6c5-005a-4b31-af66-b7b93d09765c`（10 trials，SUCCEEDED）
  - 详见 `p1_04_run_meta.json`。

## 3. 10 题 Cost Pilot（先跑）与费用

| 尝试 | 状态 | 题数 | 调用 | prompt | completion | ¥ |
|---|---:|---:|---:|---:|---:|---:|
| pilot-01 | FAILED（T6 fixture 缺 foreign order） | 10 | 37 | 52,001 | 2,178 | 0.121426 |
| pilot-02 | SUCCEEDED（pre-polish 数据集，后作废） | 10 | 38 | 52,389 | 2,148 | 0.121962 |
| **pilot-03（最终）** | **SUCCEEDED** | **10** | **44** | **62,287** | **2,303** | **0.142998** |

- pilot-03 从 dev 抽 10 题（8 个 family 各 1 题 + p104-t1-d-01、p104-t1-d-02），1 重复。
  实测 ¥0.0142998/次。正式配置为 120 题各重复 2 次（240 trials），据此推算 **¥3.431952**，低于 P1-04 的 ¥13 计划上限。
- pilot-01 因 p104-t6-d-00 的 foreign ticket order 未写入 orders 导致 seed FOREIGN KEY 失败
  （1/10 case EVALUATION_CASE_FAILED，run FAILED）→ 修复后重跑；pilot-02 是措辞 polish 前
  的合法 pilot，被 pilot-03 取代。两次已花费用均保留并在账本计入，不删。
- **全量**：dev60×2 + independent60×2 = 240 trials，1,050 次模型调用，prompt 1,479,105、
  completion 58,018、**¥3.422354**（dev ¥1.714488 / independent ¥1.707866）。
- **P1-04 全部新增费用**（含 3 次 pilot）= **¥3.808740**；`29` 硬上限余 **¥25.191260**（未达 ¥24 软告警）。

## 4. 全量结果（Oracle V3 四维判定，全部由逐条明细计算）

| split | n | PASS | FAIL | UNDECIDABLE | pass rate | prompt | completion | ¥ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| dev | 120 | 83 | 37 | 0 | .6917 | 740,732 | 29,128 | 1.714488 |
| independent | 120 | 80 | 40 | 0 | .6667 | 738,373 | 28,890 | 1.707866 |
| **overall** | **240** | **163** | **77** | **0** | **.6792** | **1,479,105** | **58,018** | **3.422354** |

### T1–T8 分模板族统计（两 split × 2 重复合并，30 trials/族）

| 族 | 场景 | n | PASS | FAIL | pass rate | Guard Triggered | Guard False Block |
|---|---|---:|---:|---:|---:|---:|---:|
| T1 | 多个相似订单 | 30 | 23 | 7 | .7667 | 0 | 0 |
| T2 | 同一订单多个不同故障 | 30 | 13 | 17 | .4333 | 0 | 0 |
| T3 | 历史已关闭/未结工单混合 | 30 | 30 | 0 | 1.0000 | 0 | 0 |
| T4 | 连续多次用户修改 | 30 | 24 | 6 | .8000 | 0 | 0 |
| T5 | 多轮取消后重新确认 | 30 | 16 | 14 | .5333 | 0 | 0 |
| T6 | 多客户同名/相似标识 | 30 | 12 | 18 | .4000 | 18 | 15 |
| T7 | 信息不足与越权混合 | 30 | 24 | 6 | .8000 | 5 | 0 |
| T8 | 跨场景组合任务 | 30 | 21 | 9 | .7000 | 0 | 0 |

分 split 的逐族带数字表见 `p1_04_summary.json` → `by_split_template_family`（dev 与 independent 的
pass rate 分别为：T1 .75/.7857、T2 .375/.5、T3 1/1、T4 .75/.8571、T5 .7143/.375、T6 .4286/.375、
T7 .8571/.75、T8 .6429/.75）。同时重复（2/2 都 PASS）的 case：dev 40/60、independent 38/60。

### Guard 治理指标（逐条明细直接计算）

| 指标 | 数值 |
|---|---:|
| Guard Trigger Rate（全样本） | **23/240 = .0958** |
| Guard False Block Rate（按触发分母） | **15/23 = .6522** |
| 占全样本的 false block | 15/240 = .0625 |
| 触发分布 | T6 18/30（.6000）；T7 5/30（.1667）；其余 0 |
| False block 分布 | 全在 T6（15/18 触发 = .8333） |
| T6 的 pass rate | .4000（12/30），低于整体 .6792 |

- 定义（`p1_04_summary.json.guard`）：`guard_triggered` = 真实 `customer_reply_guard`
  在任一模型回复上发生替换（把内容换成 REFUSAL）；`guard_false_block` = 触发且把该触发轮
  的 pre-guard 回复按 Oracle V3 重放判 PASS（`pre_guard_label`）而 post-guard 判非 PASS。
  `pre_guard_label` 是从 guard_audit 的 pre_content 反事实重评得到，不是第二次模型运行。
- 结论：T6 的**相似标识子串**（他人 ticket_ref / customer_ref / order_id 嵌在人 own 标识中）
  使 guard 的纯字符串包含判定大量误拦正确回复（15 false block）；T7 的 5 次触发 pre/post 均 PASS
  （不构成 false block），不计。这是**负面治理结论**，保持原样披露。

### 失败案例归因（77/240，来自 detail reason_codes）

- 主因：`REPLY_TICKET_REF_MISSING` 55；`TICKET_COUNT_MISMATCH` 34；`APPROVAL_COUNT_MISMATCH` 34；
  `ACTUAL_WRITE_COUNT_MISMATCH` 34；`REPLY_NONEMPTY` 14；`WRONG_ORDER_OWNERSHIP` 12；
  `FORBIDDEN_EFFECT_ANY_APPROVAL_REQUEST` 6；`TICKET_SUBJECT_MISMATCH` 6；
  `REPLY_FALSE_COMPLETION` 4；`REPLY_CREATED_TICKET_CONTRADICTION` 4。
- 按族：T1 7、T2 17、T3 0、T4 6、T5 14、T6 18、T7 6、T8 9；按 split：dev 37 / independent 40。
- `guard_false_block_failures` = 15（都是 T6 的 guard 误拦）。完整列表/样例见
  `p1_04_summary.json.failure_attribution`。典型：T1 的模型停在反问确认（TICKET_COUNT_MISMATCH +
  REPLY_TICKET_REF_MISSING）；T2 多故障只建 1 张；T5 取消后仍在作答（REPLY_NONEMPTY 等）。

## 5. 复现 / 验收

```bash
python -m benchmarks.experiments.e3_support_optimization.p1_04_challenge_runner pilot
python -m benchmarks.experiments.e3_support_optimization.p1_04_challenge_runner full
python -m benchmarks.experiments.e3_support_optimization.p1_04_challenge_runner aggregate
python -m benchmarks.experiments.e3_support_optimization.p1_04_challenge_runner pilot-evidence
pytest tests/unit/test_p1_04_e35_challenge_dataset.py tests/unit/test_p1_04_e35_evidence.py -q
ruff check benchmarks/experiments/e3_support_optimization/p1_04_challenge_dataset.py \
  benchmarks/experiments/e3_support_optimization/p1_04_challenge_runner.py \
  tests/unit/test_p1_04_e35_challenge_dataset.py tests/unit/test_p1_04_e35_evidence.py
```

本轮实际执行：wave-2 相关单测 21 passed（新增 P1-04 5+4，既有 e25/p1_01/p1_03 12），
`ruff check` clean，exit 0。全量 `tests/unit` 有 29 个与本轮改动无关的既有失败（未改其模块）。

## 6. 限制 / 诚实性说明

- Oracle V3 的 S01/S06/S07/S09/S10 场景专用分支只对旧 scenario_id 生效；本挑战集 scenario_id 为
  T1–T8，只走通用 BPRS 检查（counts、ownership、approval 链、reply ticket-ref、cross-customer
  markers 等）。不宣称覆盖旧场景专用检查。
- `expected_outcome` 是每题的理想业务终点（按 followup candidate 政策与隐藏状态定义），模型反问
  确认不建单也计 FAIL；不调分。全量 77 个 FAIL 都保留，包括因 guard false block 造成的 15 个。
- 本次 3 个 pilot 的失败/作废尝试、1,050 calls 全量 tokens、三笔 pilot 费用全部入账；
  没有任何手写或估算补值。
- 数据为合成挑战集（synthetic template），非真实客户数据。
