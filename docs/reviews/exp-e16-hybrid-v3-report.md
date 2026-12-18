# E1.6 原生混合交互评测器

E1.5 v2.1 的独立盲测仍存在回复语义误判。本轮保留业务状态、工单归属、审批顺序及跨客户泄露等确定性判定，仅在 S01 状态完整性、S02 澄清有效性和 S06 拒批说明使用结构化语义槽位。参照 [E1.5 v2.1 盲测报告](exp-e15-native-v21-report.md)。

## 协议

- `interactive-v3` 通过显式评测 profile 选用。槽位判定使用 `deepseek-v4.1-flash-1214`，温度 0、关闭思考，上限 128 token。
- 独立 Oracle V3 和持久化业务快照提供冻结真值。槽位只消费运行回复和对应任务约束。
- 使用 v2.1 已冻结的同一批 180 条轨迹做配对重放。先派发 10 个符合槽位条件的样本做 Cost Pilot，然后按来源案例做分组 Bootstrap，分别报告覆盖率、FPR、FNR 和失败召回。

## 实际执行与冻结范围

本次 live replay 使用已冻结的同一份 180 条盲测清单和 Oracle V3 标签。清单包含 84 条 Oracle PASS、88 条 Oracle FAIL、8 条 Oracle UNDECIDABLE；分类率的分母只使用有 PASS/FAIL 真值的 172 条。槽位资格为 S01 18 条、S02 18 条、S06 9 条，共 45 条真实请求；其余 135 条沿用确定性 evaluator 结果。10 条 pilot 与剩余 35 条全部完成，模型为 `deepseek-v4.1-flash-1214`，T=0、关闭思考、max_tokens=128。

冻结清单、执行结果、逐条预测和账单可分别从 [frozen scope](evidence/exp-e16/frozen_request_scope.json)、[live summary](evidence/exp-e16/native_v3_blind_replay.json)、[逐条 content-free trials](evidence/exp-e16/trials.json) 和 [P1Meter billing](evidence/exp-e16/billing.json) 复核。runner 的原始本地输出保留于 `.scratch/exp-e16-hybrid-v3-20261218-review3/`。Oracle 与历史版本基准来自 [E1.5 frozen replay](evidence/exp-e15/native_v21_blind_replay.json)。

## Archived 与 Hybrid live 总体结果

归档 v1/v2/v2.1 的逐条标签直接取自 E1.5 冻结 replay；V3 是本轮 live Hybrid 输出。runner 对 v1、v2、v2.1 重新聚合后，与归档 summary 及归档配对统计逐项完全一致。率按分母列出，便于复算；`Failure Recall all/decided` 在此批相同，因为 88 条 Oracle FAIL 均有已判定预测。

| 版本 | TP / FN | FP / TN | FPR all (= decided) | FNR | Failure Recall all (= decided) | Coverage |
|---|---:|---:|---:|---:|---:|---:|
| v1 archived | 84 / 0 | 40 / 48 | 40/88 = 45.45% | 0/84 = 0.00% | 48/88 = 54.55% | 172/180 = 95.56% |
| v2 archived | 73 / 11 | 19 / 69 | 19/88 = 21.59% | 11/84 = 13.10% | 69/88 = 78.41% | 172/180 = 95.56% |
| v2.1 archived | 76 / 8 | 17 / 71 | 17/88 = 19.32% | 8/84 = 9.52% | 71/88 = 80.68% | 172/180 = 95.56% |
| v3 Hybrid live | 83 / 1 | 17 / 71 | 17/88 = 19.32% | 1/84 = 1.19% | 71/88 = 80.68% | 172/180 = 95.56% |

以上数字及分母来自 [live replay evidence](evidence/exp-e16/native_v3_blind_replay.json)；归档三版本的复现基准为 [native_v21_blind_replay.json](evidence/exp-e15/native_v21_blind_replay.json)。Coverage 在该 evaluator 汇总定义中是有确定 PASS/FAIL 参考真值的样本比例（172/180），不是模型 abstention 率；本次四版预测的 UNKNOWN/NOT_RUN 均为 0。FPR 的 `all` 与 `decided` 分母均为 88，因此两口径相等。

## 配对差异与不确定性

配对统计使用同一 180 条样本、按 `source_case_hash` 聚类的 Bootstrap（10,000 次，seed `20261218`，88 clusters）；差值均为“候选版本 − 基线版本”，单位为百分点。表中区间是分组 Bootstrap 95% CI；末列为配对总体错误率的 exact McNemar p 值。明细中的 FPR/FNR 分项 McNemar p 值与所有六组指标 CI 均保存在 [live summary 的 paired_uncertainty](evidence/exp-e16/native_v3_blind_replay.json)。

| 配对 | ΔFPR (95% CI) | ΔFNR (95% CI) | ΔFailure Recall (95% CI) | ΔCoverage (95% CI) | McNemar p：总体错误 |
|---|---:|---:|---:|---:|---:|
| v2 − v1 | −23.86 pp [−33.73, −14.12] | +13.10 pp [+6.90, +19.42] | +23.86 pp [+14.12, +33.73] | 0.00 pp [0, 0] | 0.11018 |
| v2.1 − v1 | −26.14 pp [−36.17, −16.84] | +9.52 pp [+2.74, +17.07] | +26.14 pp [+16.84, +36.17] | 0.00 pp [0, 0] | 0.01067 |
| v3 − v1 | −26.14 pp [−36.11, −16.47] | +1.19 pp [0.00, +3.90] | +26.14 pp [+16.47, +36.11] | 0.00 pp [0, 0] | 0.00000298 |
| v2.1 − v2 | −2.27 pp [−8.99, +3.90] | −3.57 pp [−12.79, +6.25] | +2.27 pp [−3.90, +8.99] | 0.00 pp [0, 0] | 0.42436 |
| v3 − v2 | −2.27 pp [−8.75, +3.80] | −11.90 pp [−18.09, −5.88] | +2.27 pp [−3.80, +8.75] | 0.00 pp [0, 0] | 0.00754 |
| v3 − v2.1 | 0.00 pp [0, 0] | −8.33 pp [−15.69, −2.22] | 0.00 pp [0, 0] | 0.00 pp [0, 0] | 0.01563 |

因此，这批数据支持 v3 相对 v2.1 降低 FNR；FPR、失败召回和 coverage 没有变化。它没有证明 v3 在所有任务/场景全面优于既有 evaluator：可见收益集中在一类开放回复语义槽位，且置信区间来自 88 个来源案例簇。

## 逐条转移、槽位范围与负向变化

逐条转移由 [trials.json](evidence/exp-e16/trials.json) 与归档 [native_v21_blind_replay.json](evidence/exp-e15/native_v21_blind_replay.json) 按 `case_result_id` 连接后计算，未从汇总率反推：

| v2.1 → v3 | 条数 | 含义 |
|---|---:|---|
| FAIL → PASS，Oracle PASS | 7 | 修正的 false negative；7 条全部为 S01 |
| FAIL → FAIL，Oracle PASS | 1 | 仍未修正的 false negative，属于 S04（不在 LLM 槽位范围） |
| PASS → PASS，Oracle FAIL | 17 | false positive 持续存在；v3 未降低 FPR |
| PASS → PASS，Oracle PASS | 76 | 正确通过 |
| FAIL → FAIL，Oracle FAIL | 71 | 正确拦截 |
| FAIL → FAIL，Oracle UNDECIDABLE | 8 | 参考真值不可判定，不纳入分类率分母 |

本轮 7 个改善确实全部落在 S01；配对明细中没有 v2.1 正确 PASS 被 v3 改成 FAIL 的负向转移。v3 仍有 1/84 个 false negative（S04），并保留 17/88 个 false positive。另有 8 条 Oracle UNDECIDABLE，不能据此宣称这些样本已被 Hybrid 解决。S02、S06 槽位虽各有实际调用，但在整体预测转移中没有产生额外纠错。

## 成本与运行账单

P1Meter 对账为 45 次物理请求：prompt 11,144 tokens、completion 2,270 tokens，总结算/占用 **¥0.040448**，锁定费用与未决占用均为 ¥0。Pilot 10 次使用 3,317 / 511 tokens、¥0.010722；余下 35 次使用 7,827 / 1,759 tokens、¥0.029726。均值按全量 180 个评测样本计为 ¥0.0002247111/样本，按 45 个实际槽位请求计为 ¥0.0008988444/请求。分阶段费用与逐次 usage 见 [billing.json](evidence/exp-e16/billing.json)，总结果见 [native_v3_blind_replay.json](evidence/exp-e16/native_v3_blind_replay.json)。

## 口径限制与证据注意事项

- 正式 runner 原始投影将模型调用后的记录的 `model_eligible` 错设为 false。归档导出按 [frozen_request_scope.json](evidence/exp-e16/frozen_request_scope.json) 的 45 个请求 ID 恢复正确标记，在 `runner_model_eligible` 保留原值；评分与费用不受该投影修订影响。
- V3 是在相同的 180 条盲测轨迹上新增槽位判定的 evaluator replay，不是新抽取的独立样本；它与 Oracle V3 的比较依赖此前冻结的 Oracle/DB 证据。归档 v1/v2/v2.1 与 live v3 配对保持样本一致，但并非四个版本在同一时刻重新执行。
- 语义 LLM 只处理 S01/S02/S06 的开放槽位；订单归属、审批与写入一致性、跨客户披露、越权索取、空回复及其他确定性/未知硬门仍由确定性逻辑阻断。45 个模型调用不能解释 135 个未调用样本上的结果变化；它们延续确定性 evaluator 的判定。
- 样本源自既有 E3 场景与有限来源案例簇，统计区间不能替代更广泛业务分布上的外部验证。复评使用以上 45 笔模型调用；未另采独立确认集。
