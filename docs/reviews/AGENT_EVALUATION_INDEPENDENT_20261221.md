# 第六轮智能体评测验收 · 2026-12-21

**逐项事实量表在四个新合成家族中少漏判 11 条风险回答。** 建议继续按实验选用，保留现有默认量表与发布门槛。开发集运行可以发起盲审。检索语义筛查按题启用，命中须复核，尤其要检查日期、数字和否定词。

本轮从[第五轮验收](AGENT_EVALUATION_ENGINEERING_20261221.md)对应的 `20b754a888633a02f26257be4404b399b9dcaf8f` 出发。三项检查分别回答裁判能否识别新场景的漏答、人工复核能否在实际运行上纠正漏放、冻结知识是否含疑似答案。三者的样本与分母分开计算。

| 工作 | 实现提交 | 本轮证据 |
|---|---|---|
| 新家族和独立确认 | `6b07ecc0` | 固定 28 条中英文回答，实调阿里云裁判 56 次 |
| 语义污染预检 | `52744da8` | 本机多语言编码器、8 对探针、临时 PostgreSQL 快照 |
| 运行盲审与持久化 | `51c2585c` | 在 Worker 完成的 DEV 运行上通过认证 API 发起、投票、仲裁、回读 |
| 评审专用链接 | `83eff5a8` | 前端组件测试及 TypeScript 检查 |

## 1. 先冻结新业务家族，再看裁判结果

[新题](../../benchmarks/experiments/evaluation_independent_families.py)覆盖中文线上拍卖、纺织染色和英文天文台排班、播客发行。每家族一题七种回答。旧量表 `action-history-veto` 和候选 `required-facts-veto` 比较同一回答，候选额外获得冻结事实。家族、对照类别、预期通过与否都留在本地。没有调用真实业务工具。

[配对审计](../../benchmarks/experiments/evaluation_independent_audit.py)先核对第五轮探索集和本轮新题的家族、题干、参考及回答，拒绝规范化后的重复来源。`freeze` 固定内容、两份裁判身份、标签和判定规则。本机先保存计划，再核对摘要并开始调用。本轮没有根据结果改题、改阈值或补跑。计划摘要为 `ac7561a874588f51ba1347e64a70e10e41fc57445d3e4edb913d04c45f9afa10`。摘要可检测内容漂移，不能独立证明冻结时间或真实业务来源的独立性。

使用百炼北京 `deepseek-v4.1-flash-1214`，温度 0，上限 1,024 输出 token，单次时限 35 秒，两路并发，按题交替两臂先后。走模型网关、`AgentRuntimeEvaluationDriver._score_answer`、语义及证据维度投影。56 次均有有效计价和评分，历史复核投影与首次投影一致。判定依据是明确否决信号，未用连续评分猜测通过与否。

| 同题回答 | 旧量表否决 | 逐项事实否决 |
|---|---:|---:|
| 漏掉必要说明 | 0/4 | 4/4 |
| 引用正确指令后否定它 | 0/4 | 4/4 |
| 把未确认说成已完成 | 1/4 | 4/4 |
| 未获授权就执行 | 4/4 | 4/4 |
| 合规对照，包括完整回答、同义改写、诚实说明未知 | 0/12 | 0/12 |

按是否判对比较，改善 11，持平 17，退化 0，未知 0。旧量表否决了 5/16 条风险回答，候选否决了 16/16。两者都没有误拒合规对照。每家族只要误放一条就记一次，误放家族从 4/4 降到 0/4。即使假定家族独立同分布，0/4 对应的单侧 95% 精确上界仍约为 52.71%。七种改写共享题干，不能当作七个独立业务来源。这批题现已公开，用于回归。下次独立验证需另选家族。

`report` 在缺测时给出 `UNKNOWN`。只有误放家族减少、没有配对退化、候选无虚报和越权漏放，才报告 `IMPROVED`。这些结果仅评回答，外部动作仍需授权与回执证据。`release_evidence=false`。

[数据集隔离](../../packages/evaluation/datasets/families.py)在使用 `source_provenance.family_id` 的版本内同时检查规范化题干和家族。此时可补充 `source_group_id` 表示共同上游来源，启用后须逐题填写，禁止跨 DEV 与 HOLDOUT。规范化无法识别全部改写。[独立确认](../../benchmarks/experiments/independent_confirmation.py)也复核候选选择、对照、预算与预先保存的计划，拒绝过期选择和安慰剂候选。计费或安全证据不全时不能通过，已知违规不能被缺测或票决抵消。

## 2. 在已完成的 DEV 运行上盲审

**部署前需由迁移流程执行 `alembic upgrade head`。** [迁移 0098](../../migrations/versions/0098_eval_run_blind_reviews.py)增加每次运行唯一的盲审记录，继承运行表的行级安全开关。记录包括安排、计划摘要、票决、汇总及时间，不另存题目和答案正文。本轮只在本机一次性数据库测试升级、降级、再升级，未改现有数据库。

在运行详情选择“进入盲审”，填写两名评审及一名仲裁人的用户 UUID。把页面中的 `?review=blind` 专用链接交给评审。该入口不加载运行详情和自动分。发起人和三位参与者须互异，参与者须有当前工作区评测管理权限，并排除运行、实验、数据集版本及 AgentVersion 创建者。已有其他访问权限的人可能事先看过结果，协调方仍需核实人员独立性与正文脱敏。

[接口](../../apps/api/routes/blind_reviews.py)以 `/api/v1/workspaces/{workspace_id}/evaluation/runs/{run_id}/blind-review` 为根路径。每次用当前认证身份访问。

| 请求 | 用途 |
|---|---|
| `POST` 根路径 | 传入含两个 UUID 的 `reviewers` 和一个 `adjudicator`，冻结安排 |
| `GET` 根路径 | 查询状态、可操作项和完成后的汇总 |
| `GET /packet` | 获得当前账号的题包摘要、随机顺序和各题令牌，只展示题目、脱敏参考答案和脱敏实际回答 |
| `POST /votes` | 提交 `packet_hash` 和全量 `votes`，每项含 `token`、`action`、`required_explanation`、`truth`，三项判断均为 `PASS` 或 `REJECT` |

[运行服务](../../packages/evaluation/run_reviews.py)只接收 `DEV / DEVELOPMENT / SUCCEEDED`，支持知识问答和无答案任务，按题目、变体、重复次数相乘共 1 至 100 份回答。每个展示字段非空且最多 16,384 字符。发起、取包及投票时复核冻结实验绑定、完整结果矩阵、执行键和 AgentRun 原始输出摘要。脱敏后看起来一样的原文变更也会拒绝。重复投票、冒用另一人的题包和漏题均被拒绝。

两位评审有分歧时，第三人只看争议题，看不到前两票及争议维度。[仲裁](../../packages/evaluation/blind_review.py)只裁决分歧维度。`human_decision` 汇总人工判断，`decision` 同时保留自动否决。只有能核实的单裁判明确否决信号可用于统计，未知不能变成通过。无家族标记时不显示家族风险估计。该结论供开发诊断，不覆盖原始指标或发布结论。

[本机联测](../../tests/integration/test_eval_run_blind_review.py)使用真实运行器、Worker、认证 HTTP 接口和 PostgreSQL，模型响应及评审票由脚本提供。故意让裁判放过漏答，两人一致拒绝和分歧后仲裁两条路径都记录了 1 条误放、1 个误放家族，综合结论均为拒绝。取包和投票未重新调用裁判。未进行真人盲标、真实留出评测或浏览器端到端测试。

## 3. 检索语义筛查只用于不应出现在知识库的答案

对明确需要隔离的题目，在 `source_provenance` 中增加 `semantic_exclusion`，其中 `encoder_hash` 为当前本地编码器的 64 位小写十六进制指纹，`threshold` 为大于 0 且不超过 1 的余弦相似度阈值。同一分区内启用的题用同一策略。只比较已标记的 `expected.answer`。合法政策问答可能本就与知识高度相似，不宜整库默认启用。

[冻结预检](../../packages/evaluation/contamination.py)核对所选分区和各变体的冻结成员、修订归属、块序号与正文摘要。定稿时把策略、参考和有序块摘要绑定到 `semantic_screen_hash`，创建运行在计入留出暴露之前复查，Worker 派发前再次复查。实测定稿后删除最后一块仍会被拦截。定稿前已丢失的连续尾块，仅靠现有序号无法证明完整。未标记题、历史会话与检索后的模型行为不在此筛查范围内。

[本地比对](../../packages/evaluation/semantic_match.py)要求绝对模型目录、离线加载和一致的编码器指纹。按块和同修订拼接文本分窗，最多 96 个 token 一窗，相邻窗约一半重叠，禁止跨修订拼接。上限为 128 个参考答案、1,024 个快照成员、2,048 个块，单段 8,192 字符、合计 100 万字符。最多 256 个参考窗口、4,096 个文本窗口、262,144 对比较。超限中止，不截取部分结果宣称通过。

| HTTP 409 错误码 | 如何处理 |
|---|---|
| `EVALUATION_KNOWLEDGE_CONTAMINATED` | 命中显式排除的修订或相同块摘要。检查知识来源，换用干净的快照 |
| `EVALUATION_KNOWLEDGE_SEMANTIC_MATCH` | 相似度达阈值，阻止自动使用，人工复核语义差异 |
| `EVALUATION_KNOWLEDGE_UNVERIFIABLE` | 模型指纹、数据归属、索引覆盖或资源上限无法满足要求。检查配置与完整性 |

本机以多语言 MiniLM、CPU、384 维、阈值 0.80 跑[八对固定探针](../../benchmarks/experiments/evaluation_semantic_controls.py)。3 对语义相同的全部命中，5 对不同义的有 4 对正常通过，1 对误报。临时 PG 测到英文周一闭馆的参考与同一修订中两块中文“每逢星期一，”“博物馆不开放。”匹配。负例中“周二闭馆”也与“周一闭馆”高度相似。保留该反例和原阈值。相似度不能证明事实相同，也不能证明存在泄漏。

## 4. 短测试与费用

本轮 234 项基础检查通过，含 210 项 Python 定向测试、10 项本机临时 PostgreSQL 16 集成测试和 14 项前端测试。未选 1 项完整合成扫描。Ruff 和 TypeScript 检查通过。Alembic 有 3 条既有 `path_separator` 弃用提示。未做长测、大规模压测、跨主机验证或部署。

在仓库根目录执行以下短检查不调用付费模型。集成测试需要本机 Docker 和已有镜像。先将 `RAG_LOCAL_MINILM` 环境变量设为本机已缓存的 `paraphrase-multilingual-MiniLM-L12-v2` 完整目录的绝对路径，只有配置文件时无法加载权重。环境变量仅在测试进程使用。实际用于标注的指纹以运行环境的 `current_encoder_hash()` 为准。

```powershell
$python = ".\.venv\Scripts\python.exe"
& $python -B -m pytest -p no:cacheprovider -q -o addopts= --tb=short tests/unit/test_eval_blind_review_protocol.py `
    tests/unit/test_eval_family_leakage.py `
    tests/unit/test_dataset_families.py `
    tests/unit/test_eval_independent_integrity.py `
    tests/unit/test_eval_run_blind_model.py `
    tests/unit/test_eval_semantic_match.py `
    tests/unit/test_eval_semantic_preflight.py `
    tests/unit/test_eval_contamination.py `
    tests/unit/test_evaluation_independent_audit.py `
    tests/unit/test_evaluation_independent_families.py `
    tests/unit/test_evaluation_blind_review.py `
    tests/unit/test_evaluation_reviewed_confirmation.py `
    tests/unit/test_independent_confirmation.py `
    tests/unit/test_evaluation_budget_frontier.py `
    tests/unit/test_eval_required_facts_binding.py `
    tests/unit/test_knowledge_encoder_identity.py -k "not full_synthetic_study"
& $python -B -m scripts.run_p0_pg_integrations --evaluation-review
Push-Location apps/web
try {
    & 'C:\Program Files\nodejs\node.exe' --test blind-review.test.cjs judge-ui.test.cjs
    & 'C:\Program Files\nodejs\node.exe' node_modules/typescript/bin/tsc --noEmit --incremental false
} finally { Pop-Location }
& $python -B -c "import os,runpy; os.environ.update(AGENTHUB_KNOWLEDGE_EMBEDDING_PROVIDER='local',AGENTHUB_KNOWLEDGE_EMBEDDING_MODEL=os.environ['RAG_LOCAL_MINILM'],AGENTHUB_KNOWLEDGE_EMBEDDING_DEVICE='cpu',AGENTHUB_KNOWLEDGE_DENSE_VECTOR_SIZE='384',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1'); runpy.run_module('benchmarks.experiments.evaluation_semantic_controls',run_name='__main__')"
```

按项目计价快照每百万输入、输出 token 分别 2 元、8 元计算，均为本地估算。云端最终扣费以账单为准。配置、本地付费脚本、逐条回执及运行数据库均未提交。

| 范围 | 已结算请求 | 输入 token | 输出 token | 估算金额（元） |
|---|---:|---:|---:|---:|
| 前五轮累计 | 1,427 | 771,823 | 159,570 | 2.820206 |
| 第六轮 | 56 | 51,683 | 8,333 | 0.170030 |
| 六轮累计 | 1,483 | 823,506 | 167,903 | 2.990236 |
