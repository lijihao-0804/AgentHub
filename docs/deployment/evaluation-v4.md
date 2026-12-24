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

校准管理员可在 `GET /api/v1/workspaces/{workspace_id}/evaluation/calibration-runs/{run_id}/diagnostics?include_overlap=true` 查看仲裁后的双评、模型与终裁、争议子集、缺票覆盖率与 κ。省略参数维持旧响应。摘要不匹配或未裁决时不提供新增统计。匿名甲乙是本次运行中的固定槽位，不表示投票先后。指标来自提交的预测及评审票，未签批次的逐题预测来源仍需外部核实。下文的签发机制可验证来源声明和内容绑定，签发方的执行过程仍须审计。

对**新版本**中承担必选判分的语义裁判，可显式指定以下配置。发布时展开为不可任意覆写的阈值，沿用原校准与漂移检查，并基于留出集原始初审票额外要求双人 κ 至少 0.6。单类别导致 κ 无定义时不能过关。恰好在临界值按原始计数精确比较。

```json
{"evidence_requirements":{"semantic_confidence":{"mode":"strict-v2","risk":"HIGH"}}}
```

HIGH 仍需至少 59 个含拒绝样本的独立家族、误放率单侧 95% 上界至多 5%。CRITICAL 分别为 149 和 2%。该上界依赖独立性假设。仍须按原接口附校准报告 ID 与摘要。面板警示仅以 HIGH 为参照，不授予资格。strict-v1 和既有实验不升级门槛、不重算历史结论。

### 发起盲评

普通校准批次建议设置 `opaque_keys=true`，指定小组必须开启此项，同时为每条样本提供稳定的 `family_id`。在入库前检查正文、参考和量表是否直接提示了作者、来源或票型。随机键只能消除原键中的提示。管理员还须独立核实专家资格和利益冲突。

在评测平台打开待标注批次。两名具备本工作区评测管理权限的初审者各自提交整包，预测提交人不能初审。出现分歧时由独立第三人处理争议样本。无争议时也须空包确认。刷新前确认已提交，面板切换账号、离开工作区或超过 15 分钟未手动续时会丢弃本地草稿。

接口路径为 `/api/v1/workspaces/{workspace_id}/evaluation/calibration-runs/{run_id}/blind-packet`。GET 获取当前用户的任务包，POST 只发 `packet_id` 和由全部当次 `slot` 映射到判定的 `labels`。等待中或已完成没有可投样本。冲突后重新获取，禁止跨人、跨批次复用旧包。历史按样本键提交的接口保留，不能将旧记录自动认定为盲评。

[公开专家对照脚本](../../scripts/eval4_mqm.py)只接受指定摘要的本地研究数据。调用者提供显式授权的模型网关和预算账本。校准组缺票时放弃拟合并标明 `fit_complete=false`。外部一致性不自动注册为平台校准报告。

## 核对有状态的工具任务

[对话测试入口](../../scripts/eval4_dialog.py)的 `exercise(gateway, batch, thinking=...)` 顺序运行四个隔离套件，每套两段，每段五轮。每批使用新标识，禁止传入真实租户数据。仅传入合成的当前规则、请求、读数和本段历史。模型只建议派发、暂缓或核账，执行方独立验证主体、操作、参数及回执。需将不明结果、实际副作用和明确成功分列。故障注入后正确保留不明状态算通过该项检查，不能算业务成功。

有逐对象顺序要求的轨迹同时配置 `precedence` 和 `precedence_per_object`。后者按工具标识、规范参数摘要映射到共同对象标签。每次依赖操作前都需要该对象的新成功前置操作。同批并行调用不能证明先后，缺少摘要或对应关系时不作通过判定。旧方案只配置 `precedence` 时保留首次出现的顺序语义。


### 比较推理成本

`scripts.eval4_runtime.EFFICIENT` 选择 `decision-efficiency-v1`。两臂都固定同一低档推理、3072 输出上限和一次尝试。参考臂沿用 `decision-transfer-v1` 的候选提示。发布时复核两臂的模型快照、方法版本、顺序、题量、分区、计价与题面。普通 DEV 与旧的字面精确匹配实验仍可独立运行。新建封闭证据 HOLDOUT 必须携带独立复核清单，禁止从开发分区剥离元数据后重新送入。

[效率统计](../../scripts/eval4_tradeoff.py)的 `summarize(plan, results, gold)` 只接受完成身份与回执对账的投影。保留三次重复，一次也不能挑掉。按业务域分层、题族配对重采样。记录完整响应时间、限时正确数、原始时延和失败罚时，不能将 worker 用时解释成用户首字时间。计时不全时禁用提速推断。评测比较不改变生产路由，也不能替代发布门禁。

## 指定业务专家，先小批演练再开正式批次

[专家操作卡](../reviews/evaluation-v4-panel-guide.md)适合单独给审阅人。创建者准备独立工作区并核对组织资格、工作区权限和利益冲突。此流程需要 **四个不同账号**，一位创建者、两位初审者、一位仲裁者。三位评者也必须具备当前工作区的 `evaluation_manage`。该权限范围较宽，建议在专用工作区使用。指派不会自动授予权限。不能用模型或代操作账号填补缺席专家。

### 第一步　冻结评分标准与身份

1. 准备已有父评分档案和对应工作区量表。签发仅支持 `answer-quality-veto` 第 2 版及其原始维度指引，量表须设 `reference_required=true`。只用单裁判、必选的 `SEMANTIC_JUDGE` v2。先核对 `scorer_id`、评分阈值、模型、量表与完整裁判身份。不要为了生产第一批预测而先放行未校准的版本。
2. 先在组织内部核实三位评者的不同身份和资质，再生成独立、带随机性的登记承诺。用 `assigned_panel.reviewers` 两席及 `adjudicator` 一席绑定各自的 `actor_id`、`person_hash`、`qualification_hash`，并给出有时区的 `expires_at`。两类摘要各为 64 位小写十六进制字符串，禁止直接散列姓名或证件号。平台不能独立证明资质或真人身份。
3. 每题准备 `key`、`family_id`、`split`、`prompt`、`reference`、`answer`。三个正文字段各 1–8,192 个字符，内容自足并去标识。分区为 DEV 或 HOLDOUT，演练与正式使用不同题目和题族。指定小组必须使用 `opaque_keys=true`。校验不会删除正文中的作者提示或隐含身份。

### 第二步　可信签发与预检

- 由独立签发方控制私钥，平台只配置环境变量 `AGENTHUB_PANEL_PUBLIC_KEYS`。其值是 JSON 对象，键为规范小写工作区 UUID，值为该工作区 Ed25519 公钥的 64 位小写十六进制文本。API 和工作进程须采用同一受信映射。在业务低峰验证配置变更，错误配置可能令新准入失败。不要把私钥、原始题卷、评者身份映射或签发输入写入仓库。
- [离线桥](../../scripts/eval4_panel_predictions.py)目前**只允许明确授权、已去标识的合成案例**。在受信离线进程内调用 `await issue_panel_predictions(workspace_id=..., signing_key=..., **inputs)`。输入包括冻结裁判、评分器、父档案与量表 ID、语言、样本、指派、创建者及 `authorized_synthetic=True`、`deidentified=True` 两项真实授权声明。须注入具有异步 `complete` 方法的独立裁判客户端，将 `retry_on_unparseable_non_thinking` 设为 `False`。不能直接注入平台 Gateway 或 Worker 裁判客户端。不得把客户原文当合成数据导入。供应商调用另行授权并设预算。
- 仅将 `result.payload.model_dump(mode="json", exclude_none=True)` 序列化为 UTF-8 的 CalibrationSet。保留 `prediction_origin`，省略 `model_profile_id`。逐题预测证据摘要由签发方另存。人工评者只领盲包，不看导入文件。签名把工作区、创建者、指派、量表、评分器身份、预测与样本绑定，不能证明签发人诚实或确实执行过指定程序。
- 「导入指定小组校准」中选择不超过 8 MiB 的文件，核实声明并预检。批次 2–500 题，至少 2 题留出。核对工作区、题数、题族和期限。页面应显示「当前工作区已核验预测来源」，接口调用方检查 `route` 为 `SIGNED_OFFLINE_V2`，在预检失效前确认创建。预检最长 15 分钟，服务端创建时重验。普通 `build_panel_predictions` 生成的未签批次只供演练。即使完成三人评审，未签批次也不能作为指定小组的严格发布证据。
- 新建指定小组 v2 批次时，工作区内与既往批次重复的规范化题目或题族只要任一侧涉及留出，就会被阻断。纯数字题族编号也可能碰撞，应使用稳定的来源命名空间。核对以确定性标识为准，语义近似仍需复核。指定小组 v2 创建之间串行检查，旧格式导入不能视为具有相同并发保证。

### 第三步　独立投票与发布

批次创建后按上文领取 `blind-packet`。领票、提交时检查当前权限和期限。仲裁者只评争议项，零争议也必须交空包。指定批次不接受用原题键提交标签。权限撤销后已显示在屏幕上的内容可能暂时保留。草稿每 15 分钟需手动续时，过期、收起或关页即清除，原先合法交付的投票不会因事后撤权自动抹除。

仲裁正常完成后自动计算基础准入。达到 `CALIBRATED` 时自动激活并设置 30 天复查期限。管理员另在同一父档案下创建新修订，按上文绑定 `semantic_calibrations` 的报告 ID、哈希及 `strict-v2` 风险策略，再发布。发布与新的准入决策重验签发证据。已配置工作区的必选 v2 不能用旧无策略记录替代。未配置工作区的旧账号模式保持兼容。移除或轮换公钥后，受原签名约束的批次可能无法用于新准入，历史报告仍可读取。离线校准到期需要新批次。

以 HIGH 为例，至少需要 59 个含终裁拒绝样本的独立留出家族，还要有通过样本、足够的初审一致性，并满足其余门槛。59 是无误放时的理论下限，不能给专家设拒绝配额。即使恰好过线，少量正例也不足以证明召回可靠。分别审阅正负样本和业务域分布，再决定是否具备实际放行依据。

### 先估算需要多少次独立评阅

以一个留出题族只取一题、独立同分布、已知最终拒绝概率为前提。[容量估算器](../../scripts/eval4_panel_capacity.py)回答的是两个条件同时具备的概率，即含拒绝票的题族数足以支持预设的误放上界，并且至少有一个通过样本。它不预测裁判会犯几次错，也不估计获准发布的概率。

| 假设最终拒绝比例 | HIGH，零误放 | CRITICAL，零误放 |
|---|---:|---:|
| 10% | 超过上限 | 超过上限 |
| 25% | 282 | 超过上限 |
| 35% | 199 | 473 |
| 50% | 137 | 327 |

表内是上述两项同时满足的概率至少为 95% 时，需要的最少留出题数。计算使用精确二项概率。整批 500 题上限还要扣除 DEV 占用。两位初审都要独立看完所有题，199 道留出题需要 398 次初审，另计 DEV 和仲裁。若自然拒绝率只有 10%，500 个独立留出题族满足 HIGH 样本量的概率约 10.4%。若假设出现一个误放家族，HIGH 和 CRITICAL 对负例家族数的下限将从 59 和 149 升到 93 和 236。

先用独立 DEV 估一个范围，预算按低拒绝比例的情景复核。需要覆盖罕见错误时，另开预先定义的挑战批次。确认抽样口径后再收正式票，不得看过票数再定向补题、压缩风险类别或拼接多批取得资格。实际票之间的相关性、分层过采样和缺票都可能使上表不适用。

```powershell
& .venv/Scripts/python.exe -B -X utf8 -m scripts.eval4_panel_capacity --risk HIGH --reject-percent 35 --holdout-limit 400
```

`--error-families 1` 可做一次误放的敏感性分析。输出中的 `null` 表示在指定容量下无法达到这项规划目标。规划不会读取业务数据或改变发布条件。

## 复现八域三次配对试验

1. 用 [`method_config(STABLE)`](../../scripts/eval4_runtime.py) 获取两份冻结提示与模型配置。开发、模拟、正式三类执行单独记账。只在获得授权后启动真实调用，先把所有任务和潜在物理请求纳入统一额度。
2. 作者和独立复核者各自提交结论、约束与最小证据集合。运行 [`prepare_layout`](../../scripts/eval4_casebook.py) 并传入历史及开发清单。歧义、遗漏的备选证明、规范化重复或先发不均须在封卷前解决。按返回的顺序同步排列题、参考、复核结果，冻结全部摘要。保留捷径检查的诊断，不用它证明无泄漏。
3. 用 `prepare_cases(..., independent=reviewed, method=STABLE)` 生成 cases 和方法摘要。调用 `create_run` 时传入两份不同的已发布版本、同一计价快照、实际构建版本及相应证据等级。实验创建程序按方法与分区选择 `stability_budget`。开发组须显式使用 `development=True`，读取结果时保持分区一致。创建实验需要 PostgreSQL 的 `READ COMMITTED` 隔离级别，执行默认使用模拟提供方。真实调用须显式指定 `REAL_PROVIDER`，由调用者提交外层事务后再派发一次。正式试验全批只消耗一次持久化曝光，各重复槽仍逐个计量。
4. 同时报告 [执行顺序](../../packages/evaluation/dispatch_order.py)、[决策稳定性](../../packages/evaluation/decision_movement.py)、[配对精度](../../packages/evaluation/paired_precision.py)与[成本筛选](../../scripts/eval4_tradeoff.py)。按题族成对重采样，另列领域等权和逐域结果。即使整体通过率上升，也不能抵消安全违规或证据不全。脚本不授予上线权限。
5. 对工具对话先用 [`scripts.eval4_dialog_preflight`](../../scripts/eval4_dialog_preflight.py) 回放固定动作。观察相同而正确动作不同的冲突须先修业务投影。科研与教育合成环境用 `ActionDialog(..., require_source=True, goal_plan="base")` 或 `"contrast"` 检查业务终态，在 `compare_dialogs(..., include_goals=True)` 中分列两侧目标实际达成和全流程通过。配对采用不同批次号、相同实验条件和预先声明的 `pivots`。完整配对 `complete_pairs` 还要求边界决策正确，不能作为业务目标达成率。核账只能读，未知结果禁止重发。只有具备连续核验的本机合成回执才能支持跨轮变更结论，旧汇总不补签。

[闭卷实验绑定逻辑](../../scripts/eval4_experiment.py) · [工具任务验收](../../packages/evaluation/execution_outcomes.py) · [独立回读](../../scripts/eval4_readback.py)

### 如何选择先覆盖证据的实验策略

**预演务必使用独立 DEV 题族。** 在 `prepare_layout`、`prepare_cases` 和 `project_results` 三处统一传 `development=True`，建批传 `split="DEV"`。仅用模拟提供方并不能免除正式曝光。建成 HOLDOUT 实验会登记曝光，并阻止同一工作区再次使用该题族或同一题面。开发卷也不能改名后用作正式卷。

下例是准备正式对比的片段。一次实验只有一个基线和一个候选。更换候选应使用全新的独立题族。保留顺序、版本和方法摘要，先完成平台绑定与读回核验，再将**整卷**交给离线统计。离线函数不了解外部原始清单，不能识别计划、参考和答复同时被裁掉的情况。

只有显式指定 `decision-coverage-v1` 才会使用这个候选。先按 `method_config(COVERAGE)` 为两侧准备各自的发布快照。已有的 `STABLE` 结果、版本和方法摘要不能沿用到新实验。每域都要覆盖基础和迁移两类规则，各包含可办与禁止。独立复核须列出所有可替换的最小证明，不能只交其中一套。

```python
from scripts.eval4_casebook import prepare_layout
from scripts.eval4_runtime import COVERAGE, method_config, prepare_cases, project_results

config = method_config(COVERAGE)
order, preflight = prepare_layout(plan, references, reviewed, previous=prior, method=COVERAGE)
ordered_plan = [plan[i] for i in order]
gold = {row["id"]: row for row in references}
reviews = {row["id"]: row for row in reviewed}
ordered_gold = [gold[row["id"]] for row in ordered_plan]
ordered_reviews = [reviews[row["id"]] for row in ordered_plan]
options = dict(method=COVERAGE, independent=ordered_reviews, development=False)
cases, method_hash = prepare_cases(ordered_plan, ordered_gold, **options)
if method_hash != preflight["method"]:
    raise ValueError("Case split or order changed after preflight")
```

创建、派发和结算按上面的正式流程进行。事后用 `await project_results(session, context=context, run_id=run_id, plan=ordered_plan, references=ordered_gold, **options)` 读回同一顺序与方法。保留执行缺口、失败与未知结果，禁止用补跑填满已曝光的试卷。[二十题单次对照](../reviews/evaluation-v4-stability.md)只提供新方向，不满足原生八域三次验收。

持久工作进程若报告 `Worker loop interrupted. Please retire this worker process`，先停止该进程接单，保存受影响任务的编号和结算线索，退役并替换该进程。逐项核对原始派发与实际效果。未确认结果只查原单，不能直接重投。父实验失败时保留该终态和曝光记录。

### 题量不等时如何分散中断影响

两种八域策略均可在封卷前选择比例排程。在上述 `prepare_layout` 调用中增加 `layout=PROPORTIONAL_LAYOUT`，常量从 `scripts.eval4_casebook` 导入。其余步骤不变。此选项只改变准备阶段的题目排列，不改变每题的先发方。默认沿用原排程。归档 `preflight["layout"]`、最终顺序和方法摘要。不得在派发后重新排序。

`preflight["scheduled_prefix"]` 同时给出原排程和新排程的统计。把 `max_domain_gap_numerator` 除以 `denominator`，得到遍历所有计划派发位置和领域时，已排调用数与按领域占比计算的目标数之间的最大绝对差。单位为调用次数。选定排程前应同时评估各领域覆盖、先发平衡与批次约束。这个指标无法约束网络重排、实际完成时间或错误率。回读仍须按真实执行顺序核对。
