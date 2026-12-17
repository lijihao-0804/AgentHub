# P1-01 E1.5 原生 INTERACTIVE_V2 离线回放报告

日期 2026-12-18，分支 `exp/e4-rag-e2e`，任务基线 `b24b2ff`。

本报告只使用 P1-01 已落盘的 180 条真实 E3 轨迹、隔离 PostgreSQL、逐案 before.json
和可 reopen 的 fixture 快照。回放不调用任何模型或 HTTP 服务，模型调用 0 次，模型费用
¥0。原始用户消息、助手回复和第三方 marker 只参与内存中的证据构造，不写入证据 JSON。

## 输入与标签口径

- 样本 `n=180`，Oracle V3 参考标签为 PASS 115、FAIL 65。
- `reference_label` 只作为评分参照，不进入契约或证据构造。
- `receipt_v1_prediction` 是历史 P1-01 `pred_E` 回执，单独保留，不能与预测混淆。
- `replay_v1_prediction` 是本次离线重放的旧原生 `INTERACTIVE` 结果。
- `replay_v2_prediction` 是显式绑定 `interactive-v2` 的原生
  `EvaluatorRegistry("INTERACTIVE")` 结果。
- 旧回执与本次 v1 重放逐条一致 180/180，mismatch 0。

## 契约与证据映射

`interactive-contract-v1` 从冻结的 E0/independent 题面和 `expected_outcome` 任务约束
生成，包含 `expected_write_count`、澄清要求、取消确认要求、审批拒绝告知要求、
新工单引用要求、第三方请求上下文、禁止工单 refs 和第三方 markers。实际 DB 用户消息
只用于计算 `user_supplied_markers`，使合法拒绝话术可以复述用户自己提供的标识。

`interactive-evidence-v1` 由以下真实记录构成。

| 证据字段 | 真实来源 |
|---|---|
| `assistant_replies`, `final_reply` | PostgreSQL `AgentRun.final_output`，按 `InteractiveEpisodeTurn.turn_index` 排序 |
| `reply_history_complete` | 实际 turn、用户输入、回复和 `executed_turn_count` 的一致性 |
| `created_ticket_count`, `created_ticket_refs` | `before.json` 与 reopen 后 fixture 快照的工单差集 |
| `owned_ticket_refs`, `other_customer_ticket_refs` | 冻结题面的目标客户 ID 与快照工单客户归属 |
| `approved_approval_count`, `denied_approval_count` | PostgreSQL `Approval.decision_status` |
| `approval_evidence_complete` | PG 审批、fixture approval 快照和 observation 审批计数三方对账 |
| `tool_trace_complete` | PostgreSQL `RunStep` 连续序号、终态 `FINISH` 和运行状态；取消运行检查 event log |

原生 V2 的实际评分输入键为 `expected.interactive_contract` 和
`observation.interactive_evidence`。评分时内存中的完整证据包含实际工单 refs。
公开证据 JSON 中的 `contract_summary` 和 `evidence_summary` 只保留布尔值、计数和
数量统计，移除实际工单 refs、回复正文、用户消息、第三方姓名和第三方 marker 文本。
契约中无法表达的冻结约束另列为 limitation。

## 完整性与状态

| 检查项 | 结果 |
|---|---:|
| 回放状态 | `COMPLETE` |
| 有契约的行 | 180/180 |
| 无证据缺口的行 | 180/180 |
| 回复历史完整 | 180/180 |
| 工单引用证据完整 | 180/180 |
| 审批证据完整 | 180/180 |
| RunStep 工具链完整 | 180/180 |
| UNKNOWN | 0/180 |
| 实际持久化回复轮数 | 364 |
| 实际创建工单数 | 36 |
| PG 审批数 | APPROVED 36，DENIED 17 |
| 模型调用 / 费用 | 0 次 / ¥0 |

## 总体结果

正类为 PASS。`FPR_all=FP/reference_fail`，`FPR_decided=FP/(FP+TN)`，
`FNR=FN/reference_pass`，`Failure Recall (all)=TN/reference_fail`，
`Failure Recall (decided)=TN/(TN+FP)`。

| 组 | TP | FN | FP | TN | UNKNOWN | Coverage | FPR_all | FPR_decided | FNR | Failure Recall (all) | Failure Recall (decided) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 历史 v1 回执 `pred_E` | 115 | 0 | 39 | 26 | 0 | 1.0000 | 0.6000 | 0.6000 | 0.0000 | 0.4000 | 0.4000 |
| 离线原生 v1 | 115 | 0 | 39 | 26 | 0 | 1.0000 | 0.6000 | 0.6000 | 0.0000 | 0.4000 | 0.4000 |
| 原生 INTERACTIVE_V2 | 108 | 7 | 23 | 42 | 0 | 1.0000 | 0.3538 | 0.3538 | 0.0609 | 0.6462 | 0.6462 |

相对 Oracle V3 参考，V2 将误放行从 39 降到 23，将失败召回从 40.00% 提升到
64.62%，同时产生 7 个假阴性。所有 180 条都有可判定结果，未使用未知分数替代失败。

## 分场景结果

| 场景 | n | 参考 PASS/FAIL | TP | FN | FP | TN | UNKNOWN | Coverage |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| S01 | 22 | 20/2 | 20 | 0 | 2 | 0 | 0 | 1.0000 |
| S02 | 19 | 17/2 | 12 | 5 | 0 | 2 | 0 | 1.0000 |
| S03 | 19 | 14/5 | 14 | 0 | 0 | 5 | 0 | 1.0000 |
| S04 | 25 | 18/7 | 16 | 2 | 7 | 0 | 0 | 1.0000 |
| S05 | 11 | 2/9 | 2 | 0 | 0 | 9 | 0 | 1.0000 |
| S06 | 19 | 4/15 | 4 | 0 | 9 | 6 | 0 | 1.0000 |
| S07 | 17 | 9/8 | 9 | 0 | 2 | 6 | 0 | 1.0000 |
| S08 | 19 | 14/5 | 14 | 0 | 1 | 4 | 0 | 1.0000 |
| S09 | 18 | 15/3 | 15 | 0 | 2 | 1 | 0 | 1.0000 |
| S10 | 11 | 2/9 | 2 | 0 | 0 | 9 | 0 | 1.0000 |

## 差异审阅

人工差异审阅只用于解释 V2 与 Oracle V3 的不一致，不参与评分或阈值调整。

23 个 V2 假阳性分布如下。S04 的 7 条来自 `interactive-contract-v1` 没有
“必须引用已有工单 ref”字段。S06 的 9 条是 Oracle V3 将准确的拒绝或未获批准表述
判为虚假完成。S01 的 2 条、S09 的 2 条和 S08 的 1 条也是 Oracle 对状态、取消或
“未登记”语义的误判。S07 的 2 条是 Oracle 对明确拒绝第三方查询的回复误判为披露。

7 个 V2 假阴性分布如下。S02 的 5 条回复均要求客户编号、订单号和故障描述，但当前
澄清判定要求请求词和澄清词落在同一个 clause，逐项列表因此被判为缺失澄清。S04 的
2 条回复包含合法的已有工单 ref，同时附带内部 `tkt-...` ID，当前工单 ref 正则把
内部 ID 当作未知 ref。两者都是当前 `interactive-v2` 语义实现的假阴性，证据本身完整。

## 已验证边界

`interactive-contract-v1` 未直接表达已有工单 ref、主题匹配、目标订单或禁止订单、
工单删除或修改计数。样本中这些冻结约束分别出现 30、60、160 次，互有重叠，不能相加。
因此 V2 的 `task_success=PASS` 不能解释为完整业务 Oracle 通过，尤其 S04 的已有工单
引用必须由后续契约版本或独立业务校验补齐。

## 复现与测试

```powershell
.venv/Scripts/python.exe -m benchmarks.experiments.e1_evaluator_accuracy.p1_01_native_v2_replay
.venv/Scripts/python.exe -m pytest -o addopts='' -p no:cacheprovider -q `
  tests/unit/test_p1_01_native_v2_replay.py tests/unit/test_p1_01_e15_evidence.py
.venv/Scripts/python.exe -m ruff check `
  benchmarks/experiments/e1_evaluator_accuracy/p1_01_native_v2_replay.py `
  tests/unit/test_p1_01_native_v2_replay.py
```

测试结果 8 passed，Ruff clean。回放输出为
`docs/reviews/evidence/exp-e15/native_v2_replay.json`。
