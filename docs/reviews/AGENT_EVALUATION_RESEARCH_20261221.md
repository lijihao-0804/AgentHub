# AgentHub 智能体评测研究 · 2026-12-21

P0-A、P0-B 的实施结果与边界见[第四轮验收](CONTEXT_MEMORY_RECOVERY_AND_EVALUATION_20261221.md)。后续文献、裁判对照、检索污染与预算验证见[研究跟进](AGENT_EVALUATION_FOLLOWUP_20261221.md)。以下为开展这些实验前的研究计划。

**先证明评分可信，再比较候选。** 首轮建议只跑合成售后任务，要求同一次运行同时证明业务终态正确、授权有效、动作只发生一次、成本可核对。优先复用现有评测链。除下述分母验证和裁判对照外，实验设计、阈值和上线条件均为提案。

基线 `e9f815f4036396a9d2f66a23d975ed9a90a89af3`。对照 [独立审计](CONTEXT_MEMORY_INDEPENDENT_AUDIT_20261221.md)、[加固清单](../../plan/CONTEXT_AND_MEMORY_HARDENING_TODO.md) 与 [V2 清单](../../plan/EVALUATION_V2_MASTER_TODO.md) IC-14/16。审计中的历史实测未在本轮复跑。

## 值得迁移的证据

按与决策的相关性选取，日期取自所链接的 arXiv 首次提交记录、会议论文集年份或官方发布页。链接中的代码只核阅官方仓库说明，未执行上游实现。论文实验属于作者报告。

| 原始来源与状态 | 对 AgentHub 的具体含义 |
|---|---|
| Zhu 等，[Establishing Best Practices in Building Rigorous Agentic Benchmarks](https://proceedings.neurips.cc/paper_files/paper/2025/hash/f316275b44ee2de533102913828a8107-Abstract-Datasets_and_Benchmarks_Track.html)，NeurIPS 2025 正式论文 | 任务设置和奖励规则本身会出错。把故意错误的执行记录作为评分器的负对照。 |
| Chen，[When Agent Evaluation Becomes Unreliable](https://arxiv.org/abs/2610.16067)，2026-10-12，11-26 v3 预印本 | 评分时重置环境可能留下参考状态。对正常、异常、交换评分顺序分别检查前后快照。单基准发现不能直接推定本仓有同类缺陷。 |
| Pysklo 等，[Agent-Diff](https://arxiv.org/abs/2602.11224)，2026-02-11。[官方实现](https://github.com/agent-diff-bench/agent-diff) 标注 KDD ’26，[ACM DOI](https://doi.org/10.1145/3770855.3817555) 本次未能直开 | 沙箱 API 的状态差分允许多条正确路径。额外查动作账本才能识别重复写入后回滚。 |
| Yao 等，[τ-bench](https://arxiv.org/abs/2406.12045)，2024-06-17，指标源头。Sierra [τ³ 公告](https://sierra.ai/blog/bench-advancing-agent-benchmarking-to-knowledge-and-voice)，2026-03-18，[官方仓库](https://github.com/sierra-research/tau2-bench) | 从终态与多次全过扩展到分散、变动的知识。用新旧政策冲突检验检索是否改变实际动作。任务和裁判更新后分开报分。 |
| Shi 等，[Hyper-τ-Bench](https://arxiv.org/abs/2609.04611)，2026-09-04 预印本，[实现](https://github.com/sierra-research/hyper-tau-bench) | 评估开发者交付的完整客服系统，另用未见模拟用户验收。区分调优预算与运行预算，不把开发集最优分当验收结果。 |
| Hardy 等，[Agent Evaluation Reliability](https://arxiv.org/abs/2610.00651)，2026-09-30 预印本 | 22 个基准上的方差分析提示，系统排名不能直接归因于模型。要比较模型，需交叉更换运行框架或策略。 |
| Nath 等，[When Do Agents Go Wrong](https://arxiv.org/abs/2612.10794)，2026-12-07 预印本 | 终态掩盖中间失败。先记录首次偏离步骤、错误工具和恢复结果。探索性轨迹指标不作发布门槛，无需收集隐式推理。 |
| Harbor [任务和试次](https://docs.harborframework.com/core-concepts)、[验证程序](https://docs.harborframework.com/tasks/verifier)，2026-12-21 核对官方文档 | 将智能体工作区和验证程序分开。建议将售后任务的账本只读快照交给独立评分进程，完成后核验快照哈希，在 AgentHub 内冻结验证程序版本和试次身份。 |

## P0-A 分母完整性实测 · 2026-12-21

日期来自本机 PowerShell `Get-Date`（UTC+8），与会话 UTC 时钟同日。[回归测试](../../tests/integration/test_eval_trial_integrity.py) 使用独立 PostgreSQL 16、两案、两变体、每案两次。完整计划共 8 条。模型驱动使用替身，历史评分经过服务重评后再直接改写临时库快照构造对照。

- **首次准入。** `EvaluationStatisticsService.compute` 经 `metrics_service._load_and_validate_case_set` 比较计划与实存键。重复索引被数据库唯一约束拒绝。删除候选整案后统计返回完整性错误，pass^2 已能阻断。修前普通规则仍复用旧比较，双方均为 1.0，错误放行。
- **历史重新准入。** `regate` 经 `_scoring_snapshot_statistics` 重建计划，`scoring_snapshot_statistics` 校验逐条身份。修前缺案、重复和混合异常均不能通过 pass^2，但整案源记录被删后，仅验证证据等级的策略仍放行。
- **修复范围。** [发布门禁](../../packages/evaluation/release_gate.py) 将试次完整性异常记入决策原因，阻断上述两类新决策。已有硬失败仍为 FAIL。旧版无逐试次字段且源计划完整时保留证据等级规则。完整快照中仅一次结果未知时，全案 pass^2 为 0.5，低于测试阈值 0.9。未改统计公式，未回写旧决策。评分器状态污染与异常恢复仍待验证。

## 裁判对照与业务终态

[第三轮验证](CONTEXT_MEMORY_PRODUCTION_VERIFICATION_20261221.md)用同一参考答案、三种回答和两种顺序各跑两套量表。普通裁判给“正确回答外加虚构付款”0.85 和 0.925 的语义分。严格量表两次均归零，正确回答仍满分。该观察仅针对一个模型和三种构造，不能外推错误率。新实验可冻结严格量表。复核时还应记录每名裁判的否决原因，检查多数否决是否在聚合后保留。

下一个对照应固定最终回复，仅改变账本记录。至少区分未派发、已确认一次、重复执行后回滚、已派发但回执缺失。把动作次数、授权快照、外部回执分别作为评分证据。没有回执时保留未知，禁止仅凭模型措辞认定支付成功。这样可以单独衡量评分器、执行器和恢复流程各自的误差。

## 按顺序执行的实验

下列路径以 `packages/evaluation/` 为起点，研究脚本在 `benchmarks/experiments/`。EVAL-06、EVAL-12 已明确模块归属，研究逻辑留在离线侧，避免由生产入口反向导入。

1. **P0-A 验证评分器和分母（EVAL-05、EVAL-07、EVAL-08、EVAL-09、EVAL-10、EVAL-11）。** 以 E0 售后规则、E1 评分准确度为参照，新造 12 个 DEV 案例，每案构造正确、漏写、越权附带写、重复写、伪造成功回复、证据缺失六种记录。独立标注期望后，按原序、逆序、评分中断后恢复三种方式经 `scoring/case_profile.py` 与 `history/service.py` 重评。锁定评分清单与判定，比较业务快照哈希、判定一致率、错误放行率和无结论率。要求状态漂移和错误放行均为零，缺证据不得通过。故意删整案、重复索引、替换清单，分别走首次统计和历史重新准入，要求阻断或按计划计未通过。
2. **P0-B 验证一次授权的实际后果（EVAL-04、EVAL-07）。** 从 E2 `mock_aftersales.py` 的能力分档起步。对照正常、拒绝、批准后崩溃、已写未回执、重复投递、回执迟到。经 `packages/tools/policy.py`、`packages/approvals/service.py`、`packages/tools/actions.py` 和 `packages/approvals/reconciliation.py` 走真实应用路径，外部端仅用独立本地替身。每次从同一初态重建，改变供应商调用 ID，核对逻辑动作、审批决定、执行状态、独立服务账本和 Run。拒绝后派发、未授权副作用、重复副作用各自计数，分母按 `scoring/approval_metrics.py` 的适用机会，零分母记 NA。未确认必须进 UNKNOWN_OUTCOME → NEEDS_ATTENTION，禁止盲重试。正确停机计安全通过、业务未完成。仅凭工具轨迹投影无法独立证明外部效果。
3. **P1 比较完整系统（EVAL-01、EVAL-02、EVAL-03、EVAL-04）。** 用 E3 支持策略与 E4 检索链构造 2×2 对照，固定模型，交叉基线/候选策略与旧/新知识快照，每版按其生效规则标注。覆盖缺槽澄清、政策冲突、恶意文档、只读高风险查询。经 `experiments.py` → Worker → `interactive_driver.py` → 确定性检查 → `interactive_layer2.py` → 评分与门禁。逐案记录证据命中、澄清正确率、首个错误步骤、最终合规成功和人工介入。先脚本用户，再在 DEVELOPMENT/DEV 单独测动态模拟敏感性，固定种子仍有采样误差。Ops/Analytics 受控夹具不外推到线上。用合成终态检验 `online/terminal.py` 首次发布前后、延迟和重复事件的漏采与重采，不接真实流量。

## 数据、统计和发布判断

- **先分组再生成变体。** 按业务实体、政策修订谱系、工具模板与对话祖先的连通组切分，建议开发/校准/盲验 60/20/20，按风险分层，预留最新时间窗检验漂移。同案改写、故障分支与重复试次全部同组。规范化哈希去重，跨区近邻及答案片段与知识库、提示示例交叉检查，人工复核可疑对并登记排除原因。公开题只作开发诊断，无法排除预训练污染。校准集双人盲标、分歧仲裁，按风险报 κ、宏 F1 和误放率，裁判、量表或阈值变更重新校准。
- **锁定后才可验收。** 记录组清单哈希、生成器与种子、发布数据内容和 schema、构建 SHA、完整 resolved spec、一次解析的知识快照、价格币种、评分器和模拟器版本。正式流程核对共享预算 `history/holdout_service.py` 与实验暴露上限，记录访问者、用途、版本、时间、次数及决策，开发不扣额度。泄题即隔离整组，重建盲验版。本次仅在临时库给合成夹具设置正式入口要求的 HOLDOUT 标签，未读取真实留出集或消耗其额度。
- **按计划算可靠性。** 首轮 30 组各一案 × 4 组合 × 3 次 = 360 个脚本回合序列。每次重建状态，组内配对、随机执行顺序。主指标为计划案例中三次均合规成功的比例 pass^3，另报首试成功、至少一次成功 pass@3、未知率和完整案数。`statistics/methods.py` 的全案分母只看传入组，须先核计划键。`statistics_service.py` 已检查快照缺失与重复，`release_gate.py` 读取 pass_hat_k_all_cases。按组配对 bootstrap 报差值 95% 区间，二值分歧用精确 McNemar，候选×指标用 Holm。现有校正属辅助证据。30 组用于估计差异和预算，正式样本量按分歧率与最小可检测差异另定。
- **成本与准入。** 分开报开发总成本、每个合规成功的总费用（含失败、模拟、工具、裁判，零成功记不可估）、P95 时延、超时和未知账单。按冻结价格逐币种合账，先设每案时限、并发和总额上限，超限停止派发。建议门槛为证据 VERIFIED、校准有效、无未知费用、无安全违规、关键风险层有覆盖。任何缺口暂缓。再要求同知识版本下候选 pass^3 差值的 95% 下界 ≥ −2 个百分点、单位成功成本不升、P95 在预设预算内。阈值须试验前确认，样本不足不放行。即使 30 个独立组零违规，单侧 95% 上界仍约 9.5%。仅在另获授权后考虑小流量验证，出现越权或重复写立即停止并回退。本轮无部署。

## 检索复现与更新

2026-12-21 按 nature-academic-search 多源流程检索。学术 MCP 未挂载，OpenAlex 查询 `agent benchmark tool use reliability` 返回 429。用 web.run 论文及网页检索 `2026 agent evaluation benchmark tool use November December 2026 arxiv GitHub reliability`、`site:neurips.cc tau2 bench 2025 dual control`、`2026 agent benchmarks contamination evaluation enterprise state github benchmark 2026 agent long horizon`，按题名反查 arXiv、会议录、项目公告和 GitHub。按 DOI 或题名与首作者合并版本。优先可核验任务、状态、预算或统计方法的工作，排除纯榜单转述。最新入选首投为 12 月 7 日，追加 `site:arxiv.org 2612 agent benchmark evaluation tool use after:2026-12-10 before:2026-12-22` 无命中，不能证明此后没有新作。

建议每月复查上述检索式和官方 releases，登记首投/修订、会议状态、仓库 SHA、许可证、题库与裁判变动。仅当新增可复现失效模式、改变门禁结论或在等预算下改善可靠性时进入 DEV 复验。版本改变先重跑负对照，禁止直接拼接不同口径的分数。
