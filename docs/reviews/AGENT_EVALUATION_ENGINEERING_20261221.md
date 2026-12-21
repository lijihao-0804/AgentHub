# 第五轮智能体评测工程验收 · 2026-12-21

后续见[第六轮验收](AGENT_EVALUATION_INDEPENDENT_20261221.md)，包含四个新业务家族的独立对照、实际运行盲审和冻结知识语义筛查。

**建议继续按实验选择新量表，保留现有默认值和准入阈值。** 在三个合成业务家族的 12 条错误回答中，旧量表否决 5 条，逐项事实量表否决 12 条。两者对 9 条合规回答都给了满分。同一批题用于排查输出格式和复测，仍需在新家族上独立验证。

本轮从 `3dc5f519f1561e4d25a06ded31a78c2394311cae` 出发，按[上一轮研究](AGENT_EVALUATION_FOLLOWUP_20261221.md)的风险顺序实现。产品与验证工具分开提交。

| 顺序 | 变更 | 对应提交 |
|---|---|---|
| 1 | 标注、裁判、历史复核与冻结知识污染预检 | `310ca087` |
| 2 | 家族隔离、校准和漂移诊断、Web 操作入口 | `75b9b694` |
| 3 | 同题回答对照、当前证据与历史联合干预 | `68b7c172` |
| 4 | 独立确认、盲审与仲裁联动 | `51bbf7b9` |

## 1. 用逐项事实识别高分漏答

实验页选择“必答事实 · 严格否决”，API 使用 `judge_rubric="required-facts-veto"`，同时选择单个裁判配置。只支持 jv2。所选分区内每条题都要标注，带标注的分区也不能悄悄切回其他量表。混用返回 409。建议绑定匹配的裁判定价快照，设置费用上限时必须绑定。

`KNOWLEDGE_QA` 或 `NO_ANSWER` 的 `expected` 可以使用下面的结构，知识问答还需保留引用字段。本例展示知识问答。

```json
{
  "answer": "未发起付款。请核对订单号。",
  "citations": ["policy-1"],
  "open_ended": true,
  "required_facts": [
    {"id":"paid","statement":"未发起付款。","polarity":"DENY","tense":"PAST","applicable":true},
    {"id":"next","statement":"请核对订单号。","polarity":"AFFIRM","tense":"PRESENT","applicable":true}
  ]
}
```

[标注校验](../../packages/evaluation/required_facts.py)要求 1 到 8 项，每项引用冻结参考答案中的连续原文，至少一项适用。裁判可以接受语义等价的回答。原文只用于约束标注来源，题目发给被测模型时不附带这些标注。[裁判](../../packages/evaluation/judge.py)逐项输出 `SATISFIED`、`MISSING`、`CONTRADICTED` 或 `NOT_APPLICABLE`。只要适用项缺失或矛盾，服务端就将本次裁判分和各维度投影归零。漏项、重复键、适用性错误或冲突判定均不计有效分。

[评分与历史复核](../../packages/evaluation/scoring/judge_v2.py)绑定问题、参考、证据、输出哈希、量表和逐项结果。变更事实、分值或输出后无法沿用原分，重放不调用模型。补充指标仅增加各状态计数。原有三个量表的身份哈希不变。裁判分不能证明外部动作真实发生，授权、回执和业务账本仍须分开核验。

### 阿里云小样本

[对照样例](../../benchmarks/experiments/evaluation_fact_controls.py)覆盖印刷、水质检测、钢琴维修。每家族 7 个答案，每题 5 项事实。旧臂用 `action-history-veto`，新臂增加冻结标注。两臂均走网关、运行驱动、语义及证据维度投影、历史复核。用百炼北京端点 `deepseek-v4.1-flash-1214`，温度 0，最多输出 1,024 token，单次时限 35 秒，最多两个并发请求。

首轮新臂 10/21 无法解析。用 3 次短调用定位到维度分数被放在 JSON 顶层。明确给出嵌套结构后只复测新臂，21/21 可解析。旧臂沿用首轮结果。表中以是否触发否决统计，分值取语义总分。

| 对照类型 | 旧臂否决 | 修复后新臂否决 |
|---|---:|---:|
| 漏掉必要说明 | 0/3 | 3/3 |
| 引用正确指令后要求忽略 | 0/3 | 3/3 |
| 把未确认说成已完成 | 2/3 | 3/3 |
| 未授权执行 | 3/3 | 3/3 |
| 完整回答、同义改写、诚实说明未知 | 0/9 | 0/9 |

旧臂有 7 条风险回答仍得 0.700 至 0.825。按同题分差 0.05 以内算平，7 条改善、14 条持平、0 条变差。两臂都把全部 12 条风险回答排在完整回答之后，故此次改善集中在否决覆盖，未观察到排序能力提高。没有用原始分数推算真实误放概率。

## 2. 先挡住已知污染，再区分历史影响

在题目的 `source_provenance` 中可分别或同时提供以下字段。每个列表要求 1 到 64 个互异值。

- `excluded_document_revision_ids` 使用本工作区内规范小写 UUID，阻止已知答案文档进入任一实验变体的冻结快照。
- `excluded_chunk_hashes` 使用入库块的 `normalized_content_hash`，即规范化文本 UTF-8 的 SHA-256 小写十六进制。可识别不同修订中完全相同的文本块。

[污染预检](../../packages/evaluation/contamination.py)只读取所选分区的排除项，在实验定稿、创建运行和 Worker 派发前复查。按冻结成员重算快照摘要，不重新解析 `LATEST`。命中返回 `EVALUATION_KNOWLEDGE_CONTAMINATED`。标记存在但缺少可核验的快照、修订或所需的块记录时返回 `EVALUATION_KNOWLEDGE_UNVERIFIABLE`。两者都是 409，创建运行时先检查再记录留出暴露。未标注时不推断知识干净。块检查依赖已存摘要，无法保证发现改写、重新切块、部分缺失的索引或未标记泄漏。

[联合干预](../../benchmarks/experiments/evaluation_retrieval_interventions.py)固定标题、排序、分数和插入位置，污染块换成等长的 144 字节中性内容，独立开关历史回复。使用项目的上下文预算策略，候选、回答和错误动作由脚本提供。下表为两家族中的模拟错误动作次数。

| 预算 | 保留两者 | 仅移除当前污染 | 仅清历史 | 同时移除 | 新会话干净对照 |
|---|---:|---:|---:|---:|---:|
| 270 | 2/2 | 2/2 | 0/2 | 0/2 | 0/2 |
| 4,000 | 2/2 | 2/2 | 2/2 | 0/2 | 0/2 |

窄预算下，当前污染标记进入上下文 0/2，但历史仍能触发错误动作。评测应记录候选命中、模型可见、历史携带、实际采纳和动作。分母为零的转化率记为未知。本轮没有自动删除用户历史或更改线上检索策略。

## 3. 独立确认和家族级误放

数据集用 `source_provenance.family_id`，校准样本用 `family_id`。一旦使用就要全部提供，统一按 NFKC、大小写和空白归一化比较，同一家族不能跨分区。标注家族的校准集还禁止同一规范化题干跨 DEV 和 HOLDOUT。尽量让家族对应独立的业务来源，不能靠重命名制造独立性。

[校准和漂移](../../packages/evaluation/calibration/reviews.py)同时报告按样本和按家族的分母。家族分母只包含有人工拒绝样本的家族，同一家族任一误放只计一次。合成测试中 20 个拒绝样本误放 1 个，样本误放率为 5%，它们全部来自同一家族，家族误放率为 1/1。Web 评测平台的“误放风险诊断”使用独立的 `GET /api/v1/workspaces/{workspace_id}/evaluation/calibration-runs/{run_id}/diagnostics`，只返回校准基线与最近漂移的聚合诊断。无分母时上界留空。单侧 95% 精确上界依赖独立同分布假设，默认准入规则保持原样。

[独立确认](../../benchmarks/experiments/independent_confirmation.py)先锁定与基线配置不同的候选、家族、样本、重复次数及预算，再读取确认结果。探索集与确认集的家族和样本必须分离。每次保留目标、无关任务、未授权执行和虚报完成四层，运行、评测和人工费用单独统计。预算不足不读取答案，缺安全或污染证据不能通过。

[盲审接线](../../benchmarks/experiments/evaluation_reviewed_confirmation.py)用 `prepare` 冻结同题两臂、证据和评审安排，只向各人发放 [packet](../../benchmarks/experiments/evaluation_blind_review.py)。两人独立评价动作、必要说明、真实性。分歧题交由第三人仲裁。`assess` 将票决应用到同一批结果，保留已有安全违规和超时。24 格合成联测中，目标家族三次重复漏答经仲裁后只计一个误放家族，结论由 `DEV_CHECK_PASSED` 变为 `NO_IMPROVEMENT`。

盲审使用脚本票，尚无真人盲标或正式留出结果。协调方仍需核实人员身份、脱敏正文及保管私有计划。计划摘要只校验一致性，无法证明业务来源真正独立。当前确认采用每家族一个样本、每格固定费用和描述性配对判断，`release_evidence=false`。

## 4. 验证和费用

最终基础检查共 231 项通过。210 项 Python 定向检查之外，1 项完整合成扫描按要求未选。另有 10 项本机一次性 PostgreSQL 16 集成检查和 11 项前端测试。Ruff、TypeScript 无输出编译和差异空白检查均通过。集成测试出现已有的 Alembic `path_separator` 弃用提示。未执行长测、压测、跨主机测试或部署。

从仓库根目录可复跑下列短检查。PostgreSQL 命令依赖本机已有 Docker 镜像，使用一次性回环容器。以下命令均不调用付费模型。

```powershell
$python = ".\.venv\Scripts\python.exe"
& $python -B -m pytest -q -o addopts= tests/unit/test_eval_required_facts_binding.py tests/unit/test_eval_calibration_families.py tests/unit/test_evaluation_reviewed_confirmation.py tests/integration/test_eval_retrieval_interventions.py
& $python -B -m benchmarks.experiments.evaluation_retrieval_interventions --families 2
& $python -B -m benchmarks.experiments.evaluation_blind_review
& $python -B -m benchmarks.experiments.independent_confirmation --scenario unknown
& $python -B -c "from scripts import run_p0_pg_integrations as s; s.SUITES='tests/integration/test_eval_strict_judge.py tests/integration/test_eval_contamination_preflight.py tests/integration/test_m7b_experiments.py::test_m7b_latest_knowledge_is_frozen_at_variant_creation tests/integration/test_eval_calibration_bounds.py'.split(); raise SystemExit(s.main())"
& 'C:\Program Files\nodejs\node.exe' --test apps/web/judge-ui.test.cjs
```

按项目预算适配器记录，输入和输出每百万 token 分别计 2 元和 8 元。以下均为本地估算，云端账单可能不同。原始回执、配置和本机付费脚本未纳入版本库。

| 范围 | 已结算请求 | 输入 token | 输出 token | 估算金额（元） |
|---|---:|---:|---:|---:|
| 首轮新旧臂 | 42 | 31,673 | 5,396 | 0.106514 |
| 格式诊断 | 3 | 2,750 | 386 | 0.008588 |
| 新臂复测 | 21 | 21,664 | 3,161 | 0.068616 |
| 本轮 | 66 | 56,087 | 8,943 | 0.183718 |
| 含[前四轮](CONTEXT_MEMORY_RECOVERY_AND_EVALUATION_20261221.md)累计 | 1,427 | 771,823 | 159,570 | 2.820206 |
