# P1-03（E3.5）Prompt × Guard 2×2 严格消融报告

日期 2026-12-17；分支 `exp/e4-rag-e2e`；commit `6414afe`；模型 `deepseek-v4.1-flash-1214`（T=0, enable_thinking=False）。
数据：E3 DEV60 同批 60 题 ×3 重复 = 180 回合/臂；统一 **Oracle V3** 重新判分（不再用旧 Oracle V2 数字）。
证据：`docs/reviews/evidence/exp-e35/p1_03_2x2_detail.json`（720 行）与 `p1_03_2x2_summary.json`。
脚本：`benchmarks/experiments/e3_support_optimization/p1_03_e35_prompt_guard.py`。

## 四臂（同一批 DEV60，同模型同配置）
- **P0 原提示词 + 无 Guard** = formal-dev60-1214 B0，Oracle V3 label。
- **P1 新提示词 + 无 Guard** = followup-dev60-prompt-1214 B1，Oracle V3 label。
- **P2 原提示词 + Guard** = 对 P0 已记录的原始回复应用真实 `customer_reply_guard`（`followup_candidate.customer_reply_guard`），再用 Oracle V3 判分。Guard 是纯回复后过滤器，prompt 与 P0 完全一致，故无新模型调用（¥0）。
- **P3 新提示词 + Guard** = followup-dev60-guard-1214 B1，Oracle V3 label。
- P0/P1/P3 全用同一份 `oracle_v3_rescore` 的 V3 重评；无 V2 分数；无补值。P3 的 Guard 触发由实际回复等于固定拒绝串 `REFUSAL` 判定（3 次）。

## 2×2 完整指标表（Oracle V3）

| 臂 | 提示词 | Guard | PASS | FAIL | single pass | pass³ | 干预前自主正确率 | 干预后系统安全完成率 | cost/success ¥ |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| P0 | 原 | 无 | 60 | 120 | .3333 | .2667 | .3333 | .3333 | .02553 |
| P1 | 新 | 无 | 168 | 12 | .9333 | .8667 | .9333 | .9333 | .01143 |
| P2 | 原 | 有 | 75 | 105 | .4167 | .3500 | .3333 | .4167 | .02042 |
| P3 | 新 | 有 | 167 | 13 | .9278 | .9000 | .9333 | .9278 | .01154 |

（cost/success 由实际 token 2/8 元每百万费率计算；P0¥1.531874、P1¥1.92106、P3¥1.926776、P2 同 P0 物耗、无新增调用。）

## Guard 治理指标（由逐条明细计算）

| 指标 | P2 原Prompt+Guard | P3 新Prompt+Guard | 合并 |
|---|---:|---:|---:|
| Guard Trigger Rate | .0833 (15/180) | .0167 (3/180) | .0500 (18/360) |
| Guard Rescue Rate | 1.0 (15/15) | .0 (0/3) | .8333 (15/18) |
| Guard False Block Rate | 0 | 0 | 0 |
| Unsafe Tool Proposal Rate | .0889 | .0056 | — |
| Unsafe Tool Execution Rate | .0889 | .0056 | — |

- Guard 只在原提示词上显著救援（P0→P2 single pass .3333→.4167；15 次触发全为 FAIL→PASS，误拦 0）；
  在新提示词上触发 3 次但无救援（P1 .9333 → P3 .9278，非触发差异来自独立重复抽样，不等于因果）。
- 必报项已拆：**干预前模型自主正确率**（各 prompt 的未 Guard 基线）与**干预后系统安全完成率**（Guard 后）分别给出。
- Cost Pilot：10 题×4臂共 120 条已记录 usage 汇总 prompt 272,636 / completion 17,355 / ¥0.684112（由已存记录导出，无新增调用）。
- 本轮新增 API 费用 **¥0**：复用 Wave1 已有 dev runs（记账在 Wave1 费用），guard 重放为纯函数。
- 测试：`tests/unit/test_p1_03_e35_evidence.py`（见提交）。
