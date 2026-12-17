# P1-05（E4.5）多特征规则与轻量 ML 路由器正式报告

- 日期 2026-12-18（Asia/Shanghai）
- 分支 `exp/e4-rag-e2e`，运行构建 `aaf551d`
- 模型 `deepseek-v4.1-flash-1214`，`temperature=0`，`enable_thinking=false`，答案与证据选择 `max_tokens=1024`

## 1. 结论摘要

在 100 道全新隔离的 MuSiQue 确认题（88 个支持段落组）上，两个冻结浅层路由器均高于无额外选择的
R1 基线，但轻量逻辑回归 R4.2 未超过多特征规则 R4.1：

- **R4.1 − R1**：配对 F1 差 **+0.0776**，支持段落组 bootstrap 95% CI
  **[+0.0311, +0.1315]**，Win/Loss/Tie **12/3/85**。
- **R4.2 − R1**：配对 F1 差 **+0.0699**，95% CI **[+0.0107, +0.1293]**，
  Win/Loss/Tie **11/5/84**。
- **R4.2 − R4.1**：配对 F1 差 **−0.0077**，95% CI **[−0.0498, +0.0310]**，
  Win/Loss/Tie **5/5/90**；点估计上 R4.2 的 F1 更低且单题成本更高，位于 R4.1 的 Pareto 支配下。
- **R3 − R1**：配对 F1 差 **+0.1018**，95% CI **[+0.0319, +0.1768]**；
  但 R3 每题成本比 R4.1 高 **¥0.00038740**，且 R3 − R4.1 的置信区间跨零。

100 题正式确认共完成 **610 次**物理请求（400 次答案 + 210 次证据选择），零重试、零锁定、零缺失
答案、零截断。按百炼北京输入 ¥2 / 百万 token、输出 ¥8 / 百万 token 计价，共占用 **¥1.691394**，
处于本次运行硬上限 **¥15** 内；10 题 Cost Pilot 费用已包含在正式总费用中，只计一次。

## 2. 冻结数据与防泄露隔离

- 原始语料：`musique_ans_v1.0_dev.jsonl`，SHA-256
  `15fa63794d18a94ce12411aca6e2327e65b6e83b0b1490efab3f1962e48abf3b`。
- 隔离处理：从 2,417 道 DEV 题中，排除历史已曝光 300 + 200 题以及原独立确认 120 题，并按查询 ID、
  子问题 ID 与支持段落连通组再排除同组泄漏。隔离审计记录 `exposed_query_ids_count=620`、
  `support_components_total=528`、`exposed_support_components=299`、
  `excluded_question_count=2037`，剩余候选 **380** 题。
- 确认集抽样：确定性 hop 分层抽样，种子 `agenthub-e45-confirmation-20261218-v1`，冻结
  **100** 题、**100** 个唯一 query ID、**88** 个支持段落组。可用候选仅含 377 道 2-hop 与 3 道
  3-hop，因此确认集实际为 **99 道 2-hop + 1 道 3-hop**，没有 4-hop 题。
- 历史 320 题（`frozen-200` + `independent-120`）只作为开发分析集拟合路由器。策略文件记录
  `confirmation_used=false`；其中 319 题具备完整 R1/R3 F1 配对，1 题因缺失 F1 被排除。
- 冻结输入与哈希见
  [p1_05_confirmation_scope.json](evidence/exp-e45/p1_05_confirmation_scope.json)、
  [p1_05_confirmation_rerank_provenance.json](evidence/exp-e45/p1_05_confirmation_rerank_provenance.json)、
  [p1_05_router_policy.json](evidence/exp-e45/p1_05_router_policy.json)。

确认集的 Qwen3-Reranker 排名只读取问题、候选片段正文与重排分；冻结路由决策在交付给 runner 时已固定。
确认题的金标答案、hop 标注与测试 F1 均未进入路由特征、阈值或模型拟合。

## 3. 方法与实现

### 3.1 四臂实验

四臂共享同一问题、同一 Qwen3-Reranker-0.6B Top-20 候选重排结果以及同一生成模型配置：

- **R1**：取重排 Top-5 直接作答，不额外调用证据选择器。
- **R4.1**：按冻结多特征规则打分，达到阈值时调用同一模型从重排候选中补充证据，再作答；否则与 R1 相同。
- **R4.2**：按冻结逻辑回归预测的期望收益 `Δ̂(x)` 判断是否触发证据选择，再作答。
- **R3**：每题都调用证据选择器，作为“全量额外选择”上限参照。

### 3.2 六个检索可见特征

特征只使用查询文本、Top-12 重排分、片段 `document_id` 与片段正文：

1. `top5_avg_similarity`：Top-5 重排分均值。
2. `top5_source_doc_count`：Top-5 去重来源文档数。
3. `top1_top5_gap`：`score[0] − score[4]`。
4. `top5_top12_gap`：`score[4] − score[11]`。
5. `query_entity_coverage`：查询去停用词后的内容词在 Top-5 正文中的覆盖率。
6. `content_duplication_rate`：Top-5 片段正文两两词 bigram Jaccard 重叠率的均值。

实现见 [p1_05_router.py](../../benchmarks/experiments/e4_rag_e2e/p1_05_router.py)。为控制存储与泄露面，
公开的前瞻路由证据只保存六特征、路由分、预测值与决策，不保存确认集答案或支持事实。

### 3.3 历史 320 题开发拟合与冻结策略

- **R4.1 多特征规则**：每个特征按一个冻结方向与阈值贡献非负权重；六项条件权重和为规则分，
  规则分达到 `0.08518172086811142` 时触发，成本惩罚项为 0。条件、权重与阈值全部先由历史 320 题
  分组交叉验证冻结，确认集未再拟合。
- 历史分组 5 折交叉验证（319 个有效配对、201 个支持段落组）中，R4.1 触发 122/319（38.24%），
  mean ΔF1 lift 为 **+0.0321**。消融结果不一致：仅去掉 `top5_top12_gap` 使 CV mean ΔF1 下降
  −0.0298；去掉其余五个特征中的任意一个，CV mean ΔF1 反而上升。该弱点被如实保留，未在确认集调参。
- **R4.2 轻量路由器**：对历史 319 个配对样本拟合 `StandardScaler + LogisticRegression(C=1.0,
  solver="lbfgs")`，目标是 `F1_R3 − F1_R1` 的三分类符号（负/零/正）。预测时用类别概率加权类内
  平均 ΔF1 得到 `Δ̂(x)`。冻结 λ 为 `28.39134774019987`，使用预先固定的历史选择器成本中位数
  `C=0.002625`，阈值 `λC=0.0745272878`；实际每题成本只用于事后质量—成本 Pareto 曲线。
- 历史分组 CV 中，R4.2 的 OOF 表现偏弱：预测均值 0.0735，Pearson r **−0.1078**，
  positive-delta AUC **0.4194**；在 47.65% 触发率下 mean ΔF1 lift 为 +0.0272，按选择时 λ 计
  net value 为 −0.0078。路由策略按预注册规则冻结，没有依据确认集重训或改 λ。

### 3.4 指标、配对区间与费用

- 答案评分取 MuSiQue 标准 exact match 与 token-level F1；可见证据召回与完整证据覆盖按送入模型
  片段所属支持段落集合计算。
- 配对差定义为 `treatment − baseline`；按支持段落组 `group_id` 做有放回 cluster bootstrap，
  2,000 次重采样，固定种子 `20261218`，取 percentile 95% CI；Win/Loss/Tie 以差值相对
  `1e-12` 容差的正/负/零计数。
- 延迟为每题答案与证据选择物理请求的总耗时（不含线下重排）；P95 使用 nearest-rank。
- 费用严格按实际 usage 与百炼北京费率计算：输入 ¥2/百万 token + 输出 ¥8/百万 token。
  每次物理请求在发出前预占费用上界，账本与摘要逐项对账。

## 4. 10 题 Cost Pilot 与费用对账

先运行确认集前 10 题的 `confirmation_prefix` Pilot，实际消耗 58 次请求（40 次答案 + 18 次选择）：
75,004 prompt tokens、1,489 completion tokens、**¥0.161920**。按单题成本线性外推 100 题为
**¥1.619200**，低于 ¥15 硬上限；正式阶段复用这 10 题的账本键，因此 Pilot 费用只计一次。

正式 100 题四臂共 610 次物理请求、610 次结算，无重试、无锁定：

| 项目 | Prompt tokens | Completion tokens | 请求数 | 费用（CNY） |
|---|---:|---:|---:|---:|
| 10 题 Pilot 前缀 | 75,004 | 1,489 | 58 | 0.161920 |
| 100 题四臂（含上述 Pilot 前缀） | 772,781 | 18,229 | 610 | 1.691394 |
| 距本次 ¥15 上限剩余 | — | — | — | 13.308606 |

分臂请求：R1 100 次答案；R4.1 100 次答案 + 55 次选择；R4.2 100 次答案 + 55 次选择；
R3 100 次答案 + 100 次选择。没有 `HTTP 400`、失败重试或缺失 usage。

## 5. 100 题独立确认结果

### 5.1 各臂总体指标

| 臂 | 可评分/题数 | EM | F1 [分组 bootstrap 95% CI] | 可见证据召回 | 完整证据覆盖 | 额外调用率 | P50 ms | P95 ms | Prompt / Completion | 元/题 | 总费用（元） |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| R1 | 100/100 | 0.2800 | 0.3912 [0.2927, 0.4879] | 0.7367 | 0.5000 | 0.0% | 582.94 | 746.00 | 180,822 / 3,866 | 0.00392572 | 0.392572 |
| R4.1 | 100/100 | 0.3600 | 0.4688 [0.3646, 0.5711] | 0.7467 | 0.5300 | 55.0% | 891.41 | 1223.14 | 191,728 / 4,546 | 0.00419824 | 0.419824 |
| R4.2 | 100/100 | 0.3600 | 0.4611 [0.3589, 0.5575] | 0.7617 | 0.5500 | 55.0% | 896.23 | 1179.85 | 192,057 / 4,540 | 0.00420434 | 0.420434 |
| R3 | 100/100 | 0.3700 | 0.4930 [0.3954, 0.5859] | 0.7600 | 0.5800 | 100.0% | 1022.97 | 1301.30 | 208,174 / 5,277 | 0.00458564 | 0.458564 |

四臂均达到 100% 可评分、100% `valid_json_rate`、0 截断、0 选择器回退。

### 5.2 配对 F1 差与纯选择权显现

| 比较 | 配对题数 | ΔF1 | 支持段落组 bootstrap 95% CI | Win/Loss/Tie | ΔEM |
|---|---:|---:|---:|---:|---:|
| **R4.1 − R1** | 100 | **+0.0776** | [+0.0311, +0.1315] | 12/3/85 | +0.0800 |
| **R4.2 − R1** | 100 | **+0.0699** | [+0.0107, +0.1293] | 11/5/84 | +0.0800 |
| R3 − R1 | 100 | +0.1018 | [+0.0319, +0.1768] | 20/7/73 | +0.0900 |
| R4.2 − R4.1 | 100 | −0.0077 | [−0.0498, +0.0310] | 5/5/90 | +0.0000 |
| R3 − R4.1 | 100 | +0.0242 | [−0.0299, +0.0806] | 13/6/81 | +0.0100 |
| R4.2 − R3 | 100 | −0.0319 | [−0.0823, +0.0095] | 5/11/84 | −0.0100 |

R4.1 与 R4.2 相对 R1 的配对 F1 95% CI 均高于 0；但两者彼此差异的 CI 跨 0，且 R4.2 并未在总体
F1 上超过 R4.1。所有比较均为预先列出的四臂组合，不对确认集做选择性挑拣。

### 5.3 冻结路由触发情况

在 100 道确认题上，R4.1 与 R4.2 各有 55 题触发额外证据选择，但两套决策仅部分重合：

- 两者同时触发 **43** 题；仅 R4.1 触发 **12** 题；仅 R4.2 触发 **12** 题；两者均不触发 **33** 题。
- 路由预测与特征分布详见
  [p1_05_confirmation_route_evidence.json](evidence/exp-e45/p1_05_confirmation_route_evidence.json)，
  冻结决策见 [p1_05_confirmation_routes.json](evidence/exp-e45/p1_05_confirmation_routes.json)。

### 5.4 质量—成本 Pareto

| 臂 | 平均 F1 | 元/题 | P95 ms | Pareto 最优 | 被支配于 |
|---|---:|---:|---:|---:|---|
| R1 | 0.3912 | 0.00392572 | 746.00 | 是 | — |
| R4.1 | 0.4688 | 0.00419824 | 1223.14 | 是 | — |
| R4.2 | 0.4611 | 0.00420434 | 1179.85 | 否 | R4.1 |
| R3 | 0.4930 | 0.00458564 | 1301.30 | 是 | — |

按测量点估计，前沿由 **R1、R4.1、R3** 构成。R4.1 相比 R1 将 F1 提高 0.0776、单题成本仅提高
¥0.00027252；R4.2 相比 R1 提高 0.0699、单题成本提高 ¥0.00027862，却被 R4.1 以更低成本和更高
平均 F1 支配。图表见 [p1_05_pareto.svg](evidence/exp-e45/p1_05_pareto.svg)。

## 6. 局限与负结果

- **本确认集只覆盖 2-hop/3-hop**：99 道 2-hop、1 道 3-hop，没有 4-hop；不能外推到 4-hop 长链题。
- **R4.2 相对 R4.1 为负结果**：虽然 R4.2 的证据覆盖率略高（0.5500 对 0.5300），但平均 F1 更低、
  单题成本更高，Pareto 上被 R4.1 支配；配对差 CI 跨零，也不能反向宣称 R4.1 显著优于 R4.2。
- **开发阶段已显示 R4.2 较弱**：历史 320 题分组 CV 的 Pearson r 为 −0.1078、AUC 0.4194，
  表明该浅层逻辑回归对收益方向判别有限。本轮不在确认集调参或换模型，保留冻结策略结果。
- **规则消融并非六特征均有效**：除 `top5_top12_gap` 外，其余特征的开发 CV 增量不稳定；完整
  规则在确认集相对 R1 有正收益，但不等于每个特征都有独立因果贡献。
- **证据闭环与回答质量并非同义**：R4.2 可见证据覆盖高于 R4.1，但未转化为更高答案 F1；证据更多
  不自动等于回答更准确。
- **样本量边界**：100 题、88 个支持段落组，CI 反映组间不确定性；不能支持微小成本/效果差异的强结论。

## 7. 证据、清洁发布与复现

### 7.1 公开证据

- [p1_05_formal_100.json](evidence/exp-e45/p1_05_formal_100.json)：正式 100 题汇总指标、配对比较、
  Pareto、manifest 摘要与从逐调用账本重算的聚合审计（不包含模型输出文本、查询 ID 或四臂逐题结果）。
- [p1_05_pilot_10.json](evidence/exp-e45/p1_05_pilot_10.json)：10 题 Pilot 估算、预算判断和上界审计。
- [p1_05_pareto.svg](evidence/exp-e45/p1_05_pareto.svg)：由正式汇总的聚合点确定性生成的 Pareto 图。
- [p1_05_confirmation_scope.json](evidence/exp-e45/p1_05_confirmation_scope.json)、
  [p1_05_confirmation_rerank_provenance.json](evidence/exp-e45/p1_05_confirmation_rerank_provenance.json)、
  [p1_05_confirmation_route_evidence.json](evidence/exp-e45/p1_05_confirmation_route_evidence.json)、
  [p1_05_confirmation_routes.json](evidence/exp-e45/p1_05_confirmation_routes.json)、
  [p1_05_router_policy.json](evidence/exp-e45/p1_05_router_policy.json)：隔离、重排溯源、冻结特征/
  决策与训练策略。

原始运行目录 `.scratch/overnight-20261218/p1-05-provider/` 中的 `scores.jsonl`、
`pilot_scores.jsonl`、partial scores 与 `ledger.jsonl` 的 `content` 字段不进入 Git；公开证据只保留
聚合值与对账结果。原始账本、逐题结果仅留在本地供复核。

证据发布 helper 为 [p1_05_evidence.py](../../benchmarks/experiments/e4_rag_e2e/p1_05_evidence.py)。
它只读 `manifest.json`、`pilot.json`、`summary.json` 与 `ledger.jsonl`，拒绝非 `SUCCEEDED` 的
超前发布；逐条剥离 `content`、提示词/回答与查询键，重算事件数、token、费用、重试与按臂/阶段
聚合，并与 summary、pilot 及路由计数严格对账；从不读取 `scores.jsonl` 或原始语料。

### 7.2 复现命令

离线复核（¥0，不调用 provider）：

```powershell
.venv\Scripts\python.exe -m benchmarks.experiments.e4_rag_e2e.p1_05_evidence `
  --run-dir .scratch\overnight-20261218\p1-05-provider `
  --evidence-dir docs\reviews\evidence\exp-e45

.venv\Scripts\python.exe -m pytest -o addopts='' -p no:cacheprovider -q `
  tests\unit\test_p1_05_evidence.py tests\unit\test_p1_05_router.py `
  tests\unit\test_e4_p1_05_scope.py tests\unit\test_p1_05_run.py

.venv\Scripts\ruff.exe check `
  benchmarks\experiments\e4_rag_e2e\p1_05_scope.py `
  benchmarks\experiments\e4_rag_e2e\p1_05_router.py `
  benchmarks\experiments\e4_rag_e2e\p1_05_run.py `
  benchmarks\experiments\e4_rag_e2e\p1_05_evidence.py `
  tests\unit\test_p1_05_evidence.py
```

正式实验入口（会产生真实 API 费用）：

```powershell
.venv\Scripts\python.exe -m benchmarks.experiments.e4_rag_e2e.p1_05_run `
  --phase pilot `
  --candidates .scratch\e45-confirmation-rankings-20261218\p1_05_confirmation_rankings.json `
  --rankings-provenance docs\reviews\evidence\exp-e45\p1_05_confirmation_rerank_provenance.json `
  --routes docs\reviews\evidence\exp-e45\p1_05_confirmation_routes.json `
  --raw-data .scratch\e4-musique-source-20261217\musique_ans_v1.0_dev.jsonl `
  --output-dir .scratch\overnight-20261218\p1-05-provider `
  --max-cny 15 --concurrency 4

.venv\Scripts\python.exe -m benchmarks.experiments.e4_rag_e2e.p1_05_run `
  --phase formal `
  --candidates .scratch\e45-confirmation-rankings-20261218\p1_05_confirmation_rankings.json `
  --rankings-provenance docs\reviews\evidence\exp-e45\p1_05_confirmation_rerank_provenance.json `
  --routes docs\reviews\evidence\exp-e45\p1_05_confirmation_routes.json `
  --raw-data .scratch\e4-musique-source-20261217\musique_ans_v1.0_dev.jsonl `
  --output-dir .scratch\overnight-20261218\p1-05-provider `
  --max-cny 15 --concurrency 4
```

### 7.3 验证记录

- P1-05 相关定向单测：**34 passed**（含安全发布 helper 3 项：冻结摘要发布与账本对账、非
  `SUCCEEDED` 拒绝发布、账本篡改拒绝发布且不写半成品）；Ruff clean。
- 正式运行对账：`summary.json` 的 610 次请求、772,781/18,229 token、¥1.691394 与
  `ledger.jsonl` 逐类聚合一致；Pilot 58 次请求、¥0.161920 与 `pilot.json` 一致。
- 公开证据中不含 `scores.jsonl`、`pilot_scores.jsonl`、模型输出文本或逐题四臂结果；发布 helper
  不读取这些文件。
