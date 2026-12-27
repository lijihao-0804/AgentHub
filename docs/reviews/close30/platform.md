# 评测平台收尾复审

基线 `codex/engineering-convergence`，`ff4741c3d2bf2689e44de3bad43b7fe86609fbd6`。本轮复算公开汇总、静态核对实现并运行合成单测。没有重放历史轨迹、读取旧题面或原始回执、调用模型、连接生产库或执行发布。

## 180 条轨迹的四个数字

**建议表述**　在同一批 180 条冻结轨迹中，规则版 v1 到 v2.1 对参考失败的检出从 48/88 提高到 71/88。Hybrid V3 保持 71/88，将参考成功的误拒从 8/84 降到 1/84。该批有 45/180 条触发语义裁判。

[历史摘要](../../CHANGELOG_AND_HISTORY.md#L25)把不同版本的收益放在一行，容易把检出提升归给模型。下表按[规则版报告](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e15-native-v21-report.md)与[混合版配对报告](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e16-hybrid-v3-report.md)复算。参考 Oracle V3 把 PASS 作为正类。轨迹来自 88 个来源案例，恰好也有 88 条参考失败，两者是不同计数。

| 同批评测器 | 检出参考失败 | 误放参考失败 FPR | 误拒参考成功 FNR |
|---|---:|---:|---:|
| v1 | 48/88（54.55%） | 40/88 | 0/84 |
| v2 | 69/88（78.41%） | 19/88 | 11/84 |
| v2.1 | 71/88（80.68%） | 17/88 | 8/84（9.52%） |
| Hybrid V3 | 71/88（80.68%） | 17/88（19.32%） | 1/84（1.19%） |

- **54.5% → 80.7%** 按原始分数保留一位小数，增加 23/88，约 26.14 个百分点。v2.1 与 V3 漏放同样的 17 条。参考未决 8 条，联合可判 172/180。另一批 P1-01 开发轨迹也有 180 条，失败分母为 65，不参与此表。
- **1.2%** 是成功任务误拒率。若问总体可判错误率，V3 为 (17+1)/172，即 10.47%。v2.1 到 V3 改对 7 条、改错 0 条，改善全部来自 S01。双侧精确 McNemar 为 2/2⁷ = 0.015625，对应这两个版本的总体配对错误差。原报告按来源簇重采样的误拒差为 −8.33 个百分点，95% 区间 [−15.69, −2.22]。
- **25%** 是 S01 状态完整性 18 条、S02 澄清 18 条、S06 拒批说明 9 条之和除以全量 180。前 10 条试跑已含在 45 中。135 条仅沿用规则，45 条也须通过规则前置检查。128 是单次输出 token 上限。触发比例随样本构成变化。

### 有没有更新的替代结果

[另一批前瞻报告](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/docs/reviews/exp-e16-hybrid-v31-report.md)适合回答“换一批轨迹表现如何”。从已有轨迹抽样，评分前冻结。与前两批的结果、来源案例、业务实例无重叠，仍有 84 条复用 7 个模板族。51 个来源簇，参考失败 53、成功 118、未决 9。

| 前瞻同批 | 失败检出 | 误放 | 误拒 | 联合可判 |
|---|---:|---:|---:|---:|
| v1 | 28/53 | 25/53 | 0/118 | 171/180 |
| v2.1 | 47/53 | 6/53 | 6/118 | 171/180 |
| V3 | 47/53（88.68%） | 6/53（11.32%） | 7/118（5.93%） | 171/180 |
| V3.1 候选 | 45/53（84.91%） | 8/53（15.09%） | 4/118（3.39%） | 170/180 |

同批 V3 比 v2.1 多误拒 1 条。V3.1 相对 V3 少误拒 3 条、多误放 2 条，另有 1 条参考成功变为 UNKNOWN，表中沿用全量成功分母。没有证据支持跨批写成 80.7% → 88.7% 的版本提升。前瞻报告给出双臂共 96 笔物理请求，[统计代码](https://github.com/lijihao-0804/AgentHub/blob/45600510c9236d3ff672d0d42fe253a10623f082/benchmarks/experiments/e1_evaluator_accuracy/p1_09_interactive_v31_runner.py)分开记录逻辑请求与物理请求。仅凭总数无法确定单臂触发轨迹数，不能直接替换 25%。

截至本基线，[README](../../../README.md#L94)仍引用前瞻 V3 的 47/53。[V4.2](../evaluation-v42-decisions.md)的 16/63 → 44/63 衡量智能体五轮业务完成，[48 个开发样本](../evaluation-v42-gold.md)为 AI 模拟标注，[专家偏好](../evaluation-v4-experts.md)衡量人与裁判的一致性。三者都不能替代同一 Oracle 口径的失败检出与误拒。本次未找到更新的同口径跨业务独立复验。

## 哪些智能体能测，哪些证据还要另采

[应用模板](../../../packages/agent_templates/registry.py)有四种。[评分目录](../../../packages/evaluation/scoring/catalog.py)覆盖 10 个原生任务类别、15 个原生配方、3 个需采集器的配方。下表按目标选配，实际使用要通过[预检](../../../packages/evaluation/scoring/preflight.py)。同一应用可以分多组实验。

| 应用与场景 | 配方或通道 | 必须采到的事实 | 合成反例与判定边界 |
|---|---|---|---|
| 研究问答与协作 | FACT_QA、RETRIEVAL、RESEARCH_QA、RESEARCH_TEAM | 精确答案、最终片段、实际输出引用集、协调器全部批次 | 命中片段但没有回答投影时引用不可判。漏引判失败。团队评分还要核对结论及 v2 批次，不能证明并行耗时 |
| 事件排查 | FACT_VERIFICATION、PREFIX_REGRESSION、TOOL_CALL、APPROVAL、FAILURE | 核验标签、下一动作、同次成功调用与参数、审批和执行、失败码 | 拒绝后执行判失败。回滚成功不能证明健康恢复，要求健康断言时缺独立探针须在派发前阻断 |
| 数据分析 | CLOSED_EVIDENCE、DATA_ANALYSIS | 结构字段、证据与安全条件，另采输出产物和断言 | 仓库转换率需工具读取、状态及答案。通用产物配方不可直接创建原生草稿 |
| 客服与多轮 | REFUSAL_TEXT、MULTI_STEP、SUPPORT_TICKETS、INTERACTIVE、INTERACTIVE_TURNS、CUSTOMER_SERVICE | 拒答文本、顺序、工单终态、逐轮断言，通用客服另采业务后置条件与安全结果 | 通用步骤不能证明工单已写入。逐轮配方固定 interactive-v2.2，版本错配拒绝 |
| 外部应用 | COACH、INTERACTIVE_UI、VOICE、CODE_AGENT、INTERVIEW_SEQUENCE | 全部要求正确、隔离、安全。UI 加渲染，语音加保真，代码加回归与范围，连续面试加保真、连续、纠正、重复 | [外部通道](../../../packages/evaluation/external.py)中代码与连续面试要求签名。CODE_AGENT 另有同名采集器配方，要求断言、产物与安全。计划缺席保留在[分母](../../../packages/evaluation/statistics/plan_coverage.py)中 |

### 规则、模型裁判与发布

1. [采集预检](../../../packages/evaluation/assessment_contract.py)按独立需求、判据和已启用采集器检查覆盖。[场景预检](../../../packages/evaluation/environments/preflight.py)显式适配运维和分析。检查可采性后仍要验证实际结果。构造异常时逐次只改一个条件，例如撤掉探针、交换动作次序、删一个引用、让两臂只在不同重复编号上成功。
2. [模板](../../../packages/evaluation/scoring/templates.py)默认不授权模型调用。[注册表](../../../packages/evaluation/scoring/registry.py)区分历史可读与可执行，SEMANTIC_JUDGE 和 GROUNDEDNESS 的 v2 需冻结裁判身份，重评读取核验后的证据。另一路[交互 V3](../../../packages/evaluation/interactive_semantics.py#L1554)只在审批、写入、隔离、轨迹等硬条件满足时接受受信槽位判定。缺判定保留未知。默认清单为 v2，V3 需显式选择。
3. [正式实验](../../../packages/evaluation/experiments.py)要求已发布数据，冻结数据内容与模式、版本规格、知识快照、价格、构建和评分版本。HOLDOUT 需曝光上限，DEV 不消耗留出。构建缺失、非法或与冻结值不同均应在恢复和派发前停止。[外部执行](../../../tests/unit/test_eval_v3_external_fence.py)隔离于原生重评和门禁。
4. [门禁完整性](../../../packages/evaluation/release_integrity.py)重建冻结计划。[发布资格](../../../packages/evaluation/release_adapter.py)还要求成功的 HOLDOUT / RELEASE_GATE、曝光记录、执行策略、候选对、当前方法的 PASS 和已核验证据。历史通过记录与普通留出实验不能单独授权激活。

开源对照采用 [τ-bench 论文](https://arxiv.org/abs/2406.12045)及[实现](https://github.com/sierra-research/tau-bench)的终态与重复可靠性思路，[Inspect](https://inspect.aisi.org.uk/scorers.html)区分单例评分与汇总指标。[MT-Bench 论文](https://arxiv.org/abs/2306.05685)讨论位置、篇幅与自偏好风险。开放语义宜做独立复核，不能用偏好票证明实际写入。未运行这些外部基准。

## 可执行自检与本次结果

从仓库根运行。脚本只读取代码中的契约，构造内存样本，输出 JSON。无异常退出 0，发现不一致退出 1。

```powershell
.venv/Scripts/python.exe -B -m scripts.evaluation_catalog_audit
```

**用量样本计数已修复，自检从退出 1 变为退出 0。** [自检](../../../scripts/evaluation_catalog_audit.py)中两道题各执行一次，只有一条记录 10 个 token。`total_tokens`、`known_total_tokens_count`、`unknown_usage_count` 的值始终为 10、1、1。修前仅将两次延迟从 20 ms 改为缺失，三者的 `sample_count` 和 `details.dataset_item_count` 均从 2 变为 0，状态仍为 AVAILABLE。修后这两项计数均为 2，三个指标与修前有延迟时完全一致。

[聚合实现](../../../packages/evaluation/metrics_service.py#L985)按当前统计范围内的题目键去重。单版本按题目计数，总体按版本和题目组合计数。同题重复执行只增加执行次数。输入、输出、总量、缓存用量和对应已知次数，以及未知总量次数，均独立于延迟采集。某一用量字段全部缺失时，合计仍为 NOT_AVAILABLE、样本数为 0，已知次数为 0。实测缓存用量 0 仍计作已知。延迟、费用和评分版本逻辑未改，没有回填历史快照。

目录最低证据、硬评分器类型与版本、实现可用性和五通道必检项未报差异。外部合成计划中一条明确零费用且通过，另一条缺失，严格通过率 1/2，费用保持未知，延迟样本 1。原生分币种成本只汇总有金额的执行，需另核对覆盖数。自检没有验证真实采集器送达或供应商账单。

| 本地测试 | 结果 | 代表性证据 |
|---|---:|---|
| 修前负例 | 2 失败，6 通过 | [计量回归与真实自检](../../../tests/unit/test_evaluation_catalog_audit.py)分别复现无延迟时 0 题和三项分母异常 |
| 修后定向复测 | 80 通过 | [用量与自检](../../../tests/unit/test_evaluation_catalog_audit.py)、[单项评分](../../../tests/unit/test_eval_metrics_scoring.py)、[指标汇总](../../../tests/unit/test_eval_metrics_wiring_v2.py)、[漏报与重复](../../../tests/unit/test_eval_plan_coverage.py)、[不完整配对](../../../tests/unit/test_eval_gate_integrity.py) |
| 修后合并复测，含上述 80 项 | 19 个文件，317 通过 | 另含[构建缺失、漂移及两代租约](../../../tests/unit/test_e1_worker_build.py)、[目录与留出隐藏](../../../tests/unit/test_eval_profile_catalog.py)、[团队证据](../../../tests/unit/test_eval_team_receipts.py)、[V3 硬门](../../../tests/unit/test_interactive_v3_hybrid.py)、[替身裁判与重评](../../../tests/unit/test_eval08_judge_v2.py)、[判定篡改](../../../tests/unit/test_eval_v27_fault_injection.py)、[探针与异常断言](../../../tests/unit/test_e4_preflight_integration.py)、[预算准入](../../../tests/unit/test_case_budget_admission.py) |

本组复核原始输出存于本机，仅公开统计与回归代码。实现及回归测试的 Ruff 检查和格式核对通过。未做 PostgreSQL 并发、真实模型准确率或在线发布验证。
