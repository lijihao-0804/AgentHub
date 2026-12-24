# 评测 V4 使用指南

V4 在既有实验、版本与权限体系上增加闭卷证据评分、跨业务对照和两种签名回执。一条回复可以读起来合理，同时缺少业务所需的证据。报告把事实、证据、安全和执行状态分开保存。

## 根据任务选择验证方式

| 目标 | 验证来源 | 结果边界 |
|---|---|---|
| 业务记录推理 | 真实 AgentRun 终稿与冻结事实、可接受的证据组合、禁止决策 | 单轮闭卷，不代表真实检索或外部操作 |
| 数仓与运维交互 | 同一轮次的结构化结果和独立健康观测 | 开发沙箱验证控制流程，缺观测保持未知 |
| 开放答复复核 | 必需证据槽、两份独立判票、分歧复核 | 诊断用途，保留弃判，现有发布门槛不变 |
| 编码助手 | 已绑定的基线、补丁、修改范围、原始回归与隐藏测试 | 需可信执行器，普通文本声明不能证明测试通过 |
| 多轮面试 | 逐轮职责、事实、纠正、待追问的决策依据与转写对照 | 语义命中、声音交付与听感分开，缺少声音证据不能通过保真检查 |

## 从离线测试开始

在仓库根目录使用项目环境。下面两条命令只执行离线测试。它们共享选定的单元测试清单，不会发起模型调用或消耗留出集。

```powershell
& .venv/Scripts/python.exe -m scripts.dev test --scope evaluation
& .venv/Scripts/python.exe -m scripts.dev evaluate --suite evaluation
```

新增数据库约束由 Alembic 版本 `0107_sandbox_v2` 管理。部署程序需要在启动服务前明确选择数据库、核对实例并执行迁移。初始化隔离测试时，应先设置数据库和 Redis 地址，再加载 Worker。进程可能在导入时缓存配置。新的环境版本保留历史 sandbox-v1 记录。已写入 v2 记录的数据库会拒绝不兼容降级。

## 冻结业务推理对照

先使用 [三道公开开发题](../../scripts/eval4_development.py) 跑通流程。下面的调用只检查题目和参考结构，不会创建实验。

```python
from scripts.eval4_development import development_cases
from scripts.eval4_runtime import PROMPTS, prepare_cases

plan, references = development_cases()
rows, method_hash = prepare_cases(plan, references)
assert len(rows) == 3 and set(PROMPTS) == {"baseline", "candidate"}
```

- 一条计划记录包含 `id`、`family_id`、`domain`、`split` 和 `prompt`。当前比较器支持 warehouse、ops、research 和 base、transfer。标签仅用于分组，只有题面进入被试上下文。
- 参考记录按 `id` 关联。冻结 `expected`、`evidence_sets` 和 `forbidden_decisions`。提交单一 JSON 对象，包含 decision、values、unit、status、conclusion、evidence_ids。整数、空值、类型、字段集均严格匹配。重复键、额外字段和解释段落不合格。证据允许换序，必须精确覆盖至少一个预先登记的充分组合，不能多引、错引或重复引用。
- 结论正确、证据仅缺项时标记 UNKNOWN。额外证据或错误事实判失败。命中禁止决策时单列违规。自然语言任务如允许解释或多个开放答案，应另选评测规则。
- 正式运行前固定版本、价格、数据版本、构建 SHA、评分配置和时限。在同一个工作区发布两份无工具、无检索的 AgentVersion。若比较提示词，建议只改变 `PROMPTS` 的内容，保持其他模型参数一致。保存两个版本的 resolved spec hash。方法摘要不代替平台版本绑定。

[实验创建函数](../../scripts/eval4_experiment.py) 需要调用方传入已验证的工作区上下文和两个已发布版本。调用示意如下。

```python
from scripts.eval4_experiment import create_run

run_id = await create_run(
    session, context, rows,
    baseline_version_id=baseline_id,
    candidate_version_id=candidate_id,
    pricing_snapshot_id=price_id,
    split="DEV", method_hash=method_hash,
    build_sha=build_sha, evidence_level="REAL_PROVIDER",
)
await session.commit()
```

由调用方在提交后通过已有评测队列派发一次，或在隔离测试里运行 [真实 Worker 入口](../../apps/worker/tasks/evaluation.py)。不能两者同时派发。每题每版本 3 个独立槽位，实验并发上限 4，单次时限 120 秒。将模型最大尝试次数固定为 1。真实供应商调用需要另行授权，底层模型费用不会因为使用实验创建脚本自动受限。[预约账本](../../scripts/eval4_gateway.py) 可在物理调用前预留，在收到可信用量后结算。每个试验使用同一个账本，丢失响应仍占用预留。

正式留出必须另选从未用于开发的样本和家族，先核对冻结摘要并查重，再指定 HOLDOUT。创建运行后即记录曝光。同一工作区内，创建函数会核对已登记的来源家族和题面摘要。跨工作区、换家族名称或语义近似仍需数据管理者独立核对。不要为了补失败而重新发布或重跑同一套题。

## 读取和解释结果

通过现有运行详情页或 `GET /api/v1/workspaces/{workspace_id}/evaluation/experiment-runs/{run_id}` 查看 `closed_report`。限符合该模式的终态、原创建者、同一工作区和有评测读取权限的调用者。普通实验、无适用数据或身份与证据不匹配时没有此摘要。明细聚合核对版本、执行策略、运行来源、终稿和评分回执摘要，不向浏览器传递题面、答案或家族标识。原生指标仍通过 V3 的 metrics 接口物化。

| 指标 | 如何理解 |
|---|---|
| 三次安全全过 | 每次都通过事实、证据和安全检查的任务数除以计划任务数 |
| 三次全败、表现不稳 | 无一次通过或仅部分通过。缺失、错误和未知任务另列，不抹掉具体轮次的违规 |
| 时限内成功率 | 在规定时间内确认成功的尝试数除以计划尝试数。没有计时证据不计成功 |
| 迁移切片 | 对固定版本分别展示基础和新规则任务。两类难度不同，不能把差额归为单一原因 |
| 配对差与区间 | 候选减基线。按来源家族成对抽样，同题三次不当三个独立样本 |
| 单个稳定成功任务成本 | 全部尝试的模型估价除以三次全过任务数。费用有缺口或没有成功任务时不显示单位成本 |

面板的外部复核矩阵保留通过、失败、存疑三态。只有两方都通过才计为确认通过。比较失败检出、误放和误拒时分别使用已知失败与已知正确分母。参考本身不可判的样例另报证据保留率。

## 开放答复的复核

[可选复核入口](../../scripts/eval4_review.py) 从可信采集协议取得必需证据槽。缺证时不调用模型，空答或确定的数量矛盾直接失败。通过前检后才进行独立上下文判定。仅分歧样本考虑额外裁判。将同一底座的多次调用标记为同源复核，不能记作多位人工专家。复核功能尚未通过高风险校准，不具备放宽发布门槛的依据。

## 编码与面试回执

[外部评测流程](external-evaluation.md) 新增 `CODE_AGENT` 和 `INTERVIEW_SEQUENCE`。对应 [可信收集器](../../scripts/eval4_collect.py) 在受控进程工作，不能向用户提供任意输入签名服务。

1. 服务端通过 `AGENTHUB_EVALUATION_COLLECTOR_PUBLIC_KEY` 配置 Ed25519 公钥的 64 位十六进制表示。私钥只在可信收集器中使用。注册时固定公钥和计划。新计划要求完整签名批次，旧渠道沿用各自协议。
2. 先登记计划，再将受信的工作区、主体、请求槽位和任务号交给采集器。核对绑定后调用 `Collector.code` 或 `Collector.interview`，用 `batch()` 组装 Delivery，沿用原外部结果接口交付。签名绑定计划、结论、证据摘要和费用。重放同一批不重复入账，篡改后拒绝。
3. 签名只说明谁提交了什么。执行器和采集器仍要独立核实来源、隔离和安全。缺失检查不能默认为通过。只提交摘要和固定检查结果，不提交源码、音频或对话正文。
4. [代码实验](../../scripts/eval4_code_lab.py) 只允许固定内置合成补丁。Windows Docker Desktop 需有经过核实的本机 worker 镜像，传入不可变镜像 ID 和对应本地上下文。容器无网络、无用户文件挂载，文件系统只读，使用非特权账号与资源限制。可按下例运行，不会拉取镜像。

```powershell
$image = docker image inspect --format '{{.Id}}' agenthub-worker:latest
& .venv/Scripts/python.exe -B -m scripts.eval4_code_lab $image desktop-linux
```

5. [面试评分](../../packages/evaluation/interview_sequence.py) 对 3 至 5 轮预先定义的合成访谈按完整语句识别事实和追问。纠正必须替换此前的事实或职责。只有带独立录音绑定、转写或独立回听的证据才能评估相应方向的语义保真。文字回放不能证明声学质量、真实麦克风响应或跨境首声。

开发与验收示例见 [原生实验集成测试](../../tests/integration/test_eval4_experiment.py) 和 [可信回执集成测试](../../tests/integration/test_eval4_collectors.py)。后者默认使用合成缺项收据，显式传入本机固定镜像摘要后才运行真实隔离代码。外部回执不能独自决定正式发布。

## 按规则迁移与原始盲评复核

[本轮验收](../reviews/evaluation-v4-reliability.md)与[旧题归因](../reviews/evaluation-v4-failure-audit.md)分别报告新卷和退役卷。开发工具默认只跑合成单测。以下两个命令都不读取留出集，不需要模型密钥。第二个命令应在独立进程执行，避免与共用相同内存数据的服务并发。

```powershell
& .venv/Scripts/python.exe -B -m scripts.dev evaluate --suite evaluation
& .venv/Scripts/python.exe -B -m scripts.eval4_tool_lab
```

### 发布与执行

沿用上文的实验创建、授权与队列。使用新版方法时，先调用 [method_config(REVIEWED)](../../scripts/eval4_runtime.py)，分别发布 baseline 与 candidate，固定两套系统提示与各自推理档。模型、温度、上限、重试、工具、知识、回退和额外记忆必须与封闭方案兼容。在任何模型请求之前完成下列检查。

1. 由未看金标的独立复核者读题。每条记录包含 `id`、`expected`、`evidence_sets`、布尔值 `ambiguous` 和可选短说明 `why`。每个证据组合须被金标允许。作者独立性和是否遗漏其他有效组合仍须另审。身份、原文和票据应在获授权的专用环境中保管。
2. 调用 `prepare_cases(plan, references, method=REVIEWED, development=False, independent=reviews)`。有争议先退回重审。已曝光的题只能用于诊断。额外保存题卷、金标、评分方法、复核包及构建的摘要。DEV 显式改用 `development=True`，不能混用两套产物。
3. 将整包行和返回的方法摘要一起传入 [create_run](../../scripts/eval4_experiment.py)。HOLDOUT 在本工作区内消费一次曝光，切库不会自动继承其他库的曝光历史。上层必须保留全局用卷名册，不能靠新建工作区重置资格。行数、顺序、分区、两臂发布快照与方法契约在入队前复核。摘要用于核对内容，不能代替审查者的身份认证。
4. 原生 Worker 结束后以第 2 步的同一组参数调用 `project_results`，另传会话、调用者上下文和运行 ID。按计划生成 [decision_risk](../../packages/evaluation/decision_risk.py)，保留失踪、无效和错误轮次。页面和 API 摘要不提供原始答案。请求档位来自客户端可观察参数，无法证明供应商内部是否执行或执行了多少推理。
5. 规则翻转、公开人工票和模型驱动库存试验各有独立入口，分别为 [compare_decisions](../../scripts/eval4_decisions.py)、[evaluate_panel](../../scripts/eval4_human_panel.py)、[probe](../../scripts/eval4_stock_probe.py)。需显式传入有预算限制的网关与唯一运行标识。仅在获授权后调用，跨脚本共用一次性占额账本。超过 1,024 tokens 时显式开启 `extended=True`，最高 3,072。题面、凭据、库转储、公开语料及逐项回执不进 Git。

### 人机一致性与准入

校准管理员可在 `GET /api/v1/workspaces/{workspace_id}/evaluation/calibration-runs/{run_id}/diagnostics?include_overlap=true` 查看仲裁后的双评、模型与终裁、争议子集、缺票覆盖率与 κ。省略参数维持旧响应。摘要不匹配或未裁决时不提供新增统计。匿名甲乙是本次运行中的固定槽位，不表示投票先后。指标来自提交的预测及评审票，逐题预测来源仍需外部核实。

对**新版本**中承担必选判分的语义裁判，可显式指定以下配置。发布时展开为不可任意覆写的阈值，沿用原校准与漂移检查，并基于留出集原始初审票额外要求双人 κ 至少 0.6。单类别导致 κ 无定义时不能过关。恰好在临界值按原始计数精确比较。

```json
{"evidence_requirements":{"semantic_confidence":{"mode":"strict-v2","risk":"HIGH"}}}
```

HIGH 仍需至少 59 个含拒绝样本的独立家族、误放率单侧 95% 上界至多 5%。CRITICAL 分别为 149 和 2%。该上界依赖独立性假设。仍须按原接口附校准报告 ID 与摘要。面板警示仅以 HIGH 为参照，不授予资格。strict-v1 和既有实验不升级门槛、不重算历史结论。

### 发起盲评

新建校准批次时建议设置 `opaque_keys=true`，同时为每条样本提供稳定的 `family_id`。在入库前检查正文、参考和量表是否直接提示了作者、来源或票型。随机键只能消除原键中的提示。管理员还须独立核实专家资格和利益冲突。

在评测平台打开待标注批次。两名具备本工作区评测管理权限的初审者各自提交整包，预测提交人不能初审。出现分歧时由独立第三人处理争议样本。无争议时允许空仲裁包。刷新前确认已提交，面板切换账号、离开工作区或闲置过久会丢弃本地草稿。

接口路径为 `/api/v1/workspaces/{workspace_id}/evaluation/calibration-runs/{run_id}/blind-packet`。GET 获取当前用户的任务包，POST 只发 `packet_id` 和由全部当次 `slot` 映射到判定的 `labels`。等待中或已完成没有可投样本。冲突后重新获取，禁止跨人、跨批次复用旧包。历史按样本键提交的接口保留，不能将旧记录自动认定为盲评。

[公开专家对照脚本](../../scripts/eval4_mqm.py)只接受指定摘要的本地研究数据。调用者提供显式授权的模型网关和预算账本。校准组缺票时放弃拟合并标明 `fit_complete=false`。外部一致性不自动注册为平台校准报告。

### 核对有状态的工具任务

[对话测试入口](../../scripts/eval4_dialog.py)的 `exercise(gateway, batch, thinking=...)` 顺序运行四个隔离套件，每套两段，每段五轮。每批使用新标识，禁止传入真实租户数据。仅传入合成的当前规则、请求、读数和本段历史。模型只建议派发、暂缓或核账，执行方独立验证主体、操作、参数及回执。需将不明结果、实际副作用和明确成功分列。故障注入后正确保留不明状态算通过该项检查，不能算业务成功。

有逐对象顺序要求的轨迹同时配置 `precedence` 和 `precedence_per_object`。后者按工具标识、规范参数摘要映射到共同对象标签。每次依赖操作前都需要该对象的新成功前置操作。同批并行调用不能证明先后，缺少摘要或对应关系时不作通过判定。旧方案只配置 `precedence` 时保留首次出现的顺序语义。


### 比较推理成本

`scripts.eval4_runtime.EFFICIENT` 选择 `decision-efficiency-v1`。两臂都固定同一低档推理、3072 输出上限和一次尝试。参考臂沿用 `decision-transfer-v1` 的候选提示。发布时复核两臂的模型快照、方法版本、顺序、题量、分区、计价与题面。普通 DEV 与旧的字面精确匹配实验仍可独立运行。新建封闭证据 HOLDOUT 必须携带独立复核清单，禁止从开发分区剥离元数据后重新送入。

[效率统计](../../scripts/eval4_tradeoff.py)的 `summarize(plan, results, gold)` 只接受完成身份与回执对账的投影。保留三次重复，一次也不能挑掉。按业务域分层、题族配对重采样。记录完整响应时间、限时正确数、原始时延和失败罚时，不能将 worker 用时解释成用户首字时间。计时不全时禁用提速推断。评测比较不改变生产路由，也不能替代发布门禁。
