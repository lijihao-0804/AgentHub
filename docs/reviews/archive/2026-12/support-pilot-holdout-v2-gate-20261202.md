# 客服试点：HOLDOUT‑v2 冻结与正式门禁尝试（2026‑12‑02，阶段 A3）

构建 `d86d1a0133ca429b9be8c43ee034dcb04392ce8b`（分支 `fix/eval-interactive-thread-context`）。隔离库 `agenthub_support_restart_20261202`，真实模型 `deepseek-v4.1-flash-1017`。

## 已完成

- **全新 HOLDOUT‑v2 已冻结**：数据集版本 `49738a1d-46dc-44d9-a521-f77eb0c11c27`（24 题，查重/建单/澄清/越界各 6，全新合成场景与表述，每题 `max_cost_cny=0.60`，`PUBLISHED` 不可变）。
- **正式门禁实验已冻结**：`c17d55ce-ed1f-43dc-8162-f55598ef6351`（HOLDOUT / RELEASE_GATE，REAL_PROVIDER，2 轮，v1 `ed3daf2a` vs v2 `1b24b624`，定价 `be13851a`）。
- **正式 Run**：`879df2b9-04dc-46f8-8e7b-abf3ceaf8754`，创建时记录了 HOLDOUT 暴露（exposure 1→2）。

## 未能完成：两个真实阻断

1. **供应商限流导致 96 回合不可行（本会话）**：单例耗时从早期 ~15s 逐步退化到 2–6 分钟（429/重试退避）。实际仅完成 34/96（32 SUCCEEDED、1 RUNNING、1 `RUN_EXECUTION_LEASE_LOST`、62 PENDING）后按停。此类长跑应作为专用长任务或在更高配额下运行。
2. **查重（duplicate）场景夹具语义自相矛盾（更关键）**：模拟器 fallback 为“补充一下，刚才说的是同一件事，请核对旧单，**不要再建**”，而断言却是 `ticket_count=1`（期望建一张）。因此查重题是否通过取决于模型是否在 fallback 触发前于首轮抢先建单，而非候选质量。部分中间结果：v2 create 4/4 通过；v2 duplicate 仅 4/11 通过；v1 duplicate 0/12。该矛盾在原 HOLDOUT‑v1 中被“多轮历史缺失导致全失败”掩盖，修复后暴露。

**结论：在修正查重场景语义前，HOLDOUT‑v2 的查重题不能用于正式门禁；据此得到的任何门禁结论都不可信。** 未产出门禁决议，生效版本保持 v1，未做切换。

## 状态与费用

- Run 已请求取消（`CANCEL_REQUESTED`），未终态；遗留 1 笔 ¥0.098304 预留 + 1 未知（blocking=0，不阻塞后续）。
- 回执 313→463（本次 +150 次真实请求）；HOLDOUT 阶段估价 ¥0.730236→**¥1.286990**（本次 **+¥0.556754**）。DEV 仍 ¥0.238248。总花费仍远低于 ¥30。

## 建议（需决策）

1. **修正查重场景**：给夹具预置一张同一客户/同一问题的 OPEN 工单，断言改为“引用已有单、**不新建重复单**”（`ticket_count` 不增），并去掉“不要再建”的矛盾 fallback；据此重制**全新 HOLDOUT‑v3**（v1/v2 均未曝光）。
2. 正式门禁作为**专用长任务**运行，或先提升百炼账户 RPM/TPM 配额；否则 96 回合在本环境需数小时。
3. 或者：以已完成的**真实 DEV 校准（v2 8/8）**作为本阶段验收证据，正式门禁待查重语义与配额问题解决后再立项。

## 产物

`holdout-v2-evidence.json`（未生成终版，Run 未终态）、`run-holdout-v2.py`、`resume-holdout-v2.py`、`cancel-holdout-v2.py`、`billing-contract-devbound-20261202.json`。
