# InterviewForge 接入边界

[返回总览](README.md) · [六组开发样例与验收方案](validation.md) · [平台接入等级](production.md)

**可以作为正式应用接入，授权与执行边界仍要分别验收。** 建议把“根据用户授权的某次提交，提出一条可以举证的项目追问”作为第一条业务闭环。对照站点 `4c4352fd` 和集成提交 `4fa9e1d8` 的受管代码，未启动站点、未读取真实仓库和简历、未联调或上线。下文 IF 表示站点，AH 表示平台。

## 应用范围

| 边界 | 现状与建议 | 必须拒绝的情况 |
|---|---|---|
| 身份与材料 | IF 维护登录、用户库、GitHub App、安装授权、默认分支和固定提交。每次重新核验，再向用户展示实际交付范围 | 跨用户引用、过期授权、仓库被移除、提交漂移、未确认简历或材料 |
| 推荐与准备 | 站点发送匿名候选与有限特征。AH 按确定性规则选仓或澄清，IF 用自己持有的引用回查 | 用推荐代号作为访问凭证，候选不唯一时擅自选仓，把排序算成生成 Run |
| 文字面试 | IF 筛选和签发本轮材料，AH 校验后绑定 AgentVersion 与 Run。来源及本人、团队、待确认三种归属须保留 | 让模型读取原始令牌、拿过期摘要生成、把评审提案说成实际结果 |
| 语音面试 | 沿现有语音通道校验，后续对齐短引用、授权时效和打断。保留独立的播放和识别证据 | 用文字成功掩盖音频缺失，把面板时效当作证据永久有效，撤销后继续播报 |
| 评分与复盘 | 先接入脱敏事件和独立样本分母。站点保存个人复盘、薄弱点及用户主动确认的学习动作 | 将未作答计成答错、将跳过计成无风险、从模型建议自动写学习库 |

**平台化先统一运行标识与证据约束，保留站点的授权决定权。** 当前推荐接口本身没有 Run，项目轮不回传旧聊天。若建立应用级轨迹，应通过站点生成的匿名任务号关联选仓、文本轮、语音轮与复盘，按各自有效期复查，不借合并轨迹扩大材料留存。默认只存可核对的摘要、时间、状态和计量，正文另行取得同意。

同一项业务事实在输入、选证、模型请求、可见问题、语音播放和评分六处分别断言。优先用本地替身验证确定性边界，再申请受控双端试点。模型网关迁移只覆盖能证明请求、权限、取消与费用语义等价的出口，站点原有直连先盘点使用频率。

## GitHub 授权仓库与面试材料的访问边界

本节按 InterviewForge（IF）`4c4352fd` 和 AgentHub（AH）`4fa9e1d8` 静态核对。下文 S、C、T 分别指 IF 的 `interview_forge/services/`、`interview_forge/ai/chat/`、`tests/`。源码有真实 GitHub 读取路径。未查站点部署配置、未运行站点测试，不能据此确认线上已授权或成功访问私库。

**站点登录与授权。** IF `interview_forge/api/app.py:348` 注册 `interview_forge/api/routers/connected_repositories.py:39–50,105–136,168–201`。操作入口 projects 要求已登录、精确同源、无查询串，开始授权须明确同意。`C/project_context.py:24–58` 的 Login.current 用登录凭据和用户编号校验作用域，回查账号启用状态与会话期限。`S/github_app.py:52–69,177–205,287–317` 的 begin、complete 要求 App 配置齐备，使用固定回调、五分钟单次 state 和 PKCE，服务端换取用户令牌。GitHub 授权并不替代站点登录。`T/test_github_app.py:154,239,255` 覆盖跨登录、并发回调及断开后迟到响应。

**安装范围与选仓。** `S/github_app.py:388–412,458–518` 的 _allowed 用用户令牌分页查安装及仓库，只认本 App 未暂停的安装，权限须恰为内容和元数据只读，可另含 PR 只读。默认仅 selected，显式 include_all 才接受 all。排除禁用仓库，返回用户权限时要求 pull 为真，缺失时依赖 GitHub 清单。复查仓库编号、全名和公开或私有属性。`T/test_github_connections.py:193,412` 检查范围及推荐结果。公开入口另经 `S/project_github.py:190–196` 拒绝私库。

**分支、文件与缓存。** `S/github_app.py:535–566` 的 _snapshot 在读取前后比对安装、仓库、默认分支提交和树，不提供任意分支选择。`S/project_github.py:20–22,221–241,293–343` 限手选一至四个文件，每个至多 96 KiB、摘取至多 80 行，核对 Git 对象摘要并排除敏感内容。`assets/coach-materials.js:315–354,771–793` 在页面内保留至多十六份引用快照，更新时重读变更文件，同路径同对象可复用，但仍须重新绑定新提交。`T/test_github_app.py:324,353` 检查版本漂移和仓库替换。

**撤销与保留。** `S/repository_access.py:43–103` 的 issue 将十五分钟随机引用绑定登录、仓库与提交，validate 再查远端。`S/github_runtime.py:118–140` 允许同一启动器的工作进程共享临时授权内存。选择记住且另配 IF_GITHUB_GRANT_KEY 时，`S/github_connections.py:21–31,93–126,154–158` 加密保存令牌并串行轮换。站点路由 connected_repositories.py:27–36 区分释放单个引用和断开连接。断开删除本站账号关联及当前登录引用，`S/github_app.py:155–159` 不卸载远端 App。此操作也不等于向 GitHub 撤销用户令牌。不能据此保证其他独立临时登录同时退出。`T/test_github_connections.py:167,236` 覆盖持久关联跨设备断开和轮换竞态。

**MCP 实际用途。** `S/github_history.py:85–121,170–189` 的 history 仅用 MCP 列提交和 PR，提交按当前 SHA，PR 按仓库更新时间，详情走 REST。`S/github_mcp.py:24–68,128–154` 每次核对二进制路径与摘要，以只读单工具 stdio 子进程接收用户令牌。子进程属于凭据接收方，须信任所部署的程序。未配置时目录和文件仍可通过 REST 读取，历史入口不展示。`S/github_prepare.py:316–346,373–375` 自动关联变更虽检查 MCP 可用性，实际调用 REST。`T/test_github_mcp.py:219–244` 用本机模拟接口，未证明公网可用。

**跨服务身份与待验证项。** `C/repository_choice.py:43–89,109–151` 经 `C/coach_client.py:60–72` 向回环 AH 传站点映射的主体标识、独立会话及最多二十个打乱顺序的候选代号和语言、规模、活跃度特征，可附推送次序。AH `apps/api/routes/coach.py:140–160` 校验绑定，`packages/core/repository_choice.py:54–73` 本地评分，未获 GitHub 令牌或库名。每次推荐结束尝试撤销临时会话，同一主体仍可关联。`C/project_context.py:79–120` 与 `C/voice_relay.py:88–109,155–159` 将仓库引用留在 IF，确认的事实摘要会进入 AH。文字追问由 `C/coach_turns.py:243,273` 签发并复核，AH `apps/api/routes/coach.py:252` 将选出的证据投影送入生成流程。AH `tests/integration/test_coach_repository_choice.py:138` 检查拒收私密字段，`T/test_coach_voice.py:823,844` 覆盖过期引用、错登录及语音中途撤销。摘要可编辑，授权复核不能证明事实归属或排除间接识别，仍需人工核对。未核实真实组织安装策略、令牌续期及多进程重启后的撤销时效。

## 仓库推荐与项目材料的跨端契约

本节对照 InterviewForge（IF，`4c4352fd`）与 AgentHub（AH，`4fa9e1d8`）。IF 源码路径从 `interview_forge/` 起算，测试路径从各仓根目录起算。两端契约仍需联调。

### 仓库推荐仅用 HTTP

IF `api/routers/connected_repositories.py:65` 的 _apply 要求 recommend 显式同意，第 105、119 行为 POST /api/chat/github 校验登录范围和同源。`ai/chat/coach_client.py:60` 要求 IF_CHAT_BACKEND=agenthub，用 Bearer 和 X-Coach-Subject 访问回环服务。AH `apps/api/coach_auth.py:37` 用服务账号核实工作区权限，外部主体只限定会话。

IF `ai/chat/repository_choice.py:43` 的 _choose 独立 PUT 会话，再向 `/api/v1/coach/conversations/{id}/repository-choice` 发 POST，结束时撤销，失败留待对账。第 109 行 recommend 在本地筛选并打乱候选，以匿名码代替仓名，只送语言和大小、近期活动分档等粗粒度信息。明确选择 latest_push 且至少两项、日期齐全时才附排名，不送仓名、时间戳或源码。

AH `apps/api/coach_repository.py:43` 的 Candidate 与 IF 对齐，允许 R01 至 R20、18 种语言及候选专用 other、unknown，分档 0 至 3。read_snapshot 第 97 行限 4096 字节，拒绝重复键、显式空值和过期快照。IF 给 90 秒，AH 最长 120 秒。该快照不另签名。AH 支持提交、合并请求与测试分档，IF 未送这三项，不能推断代码质量。`apps/api/routes/coach.py:140` 的 choose_repository 前后核对绑定，按冻结版本预算在本地排序，不建 Run，也无同键重放。IF 限 1024 字节响应，严格检查 decision、candidate、reason 三字段，推荐原因限 evidence 或已协商的 latest_push，澄清限 insufficient、ambiguous、no_match，重查授权目录后才打开。too_many 仅由 IF 本地返回。

### 项目文字的授权与重放

IF `api/routers/chat.py:454` 的 stream_session在重放前调用 `ai/chat/project_context.py:84` 的 validate，限定固定问句、请求号和单独同意。仓库定位符与文档引用留在站内，`ai/chat/coach_turns.py:269` 派发前复核。AH `apps/api/coach_input.py:135` 限 auto 且不得混入页面或演示。`packages/core/project_material.py:45` 的 parse_material 接受 1 至 8 条、总计最多 3200 字符，S1 至 S99 不重复，归属为本人、团队、非本人或待确认。

IF `ai/chat/coach_learning.py:216` 的 sign_facts 与 AH `apps/api/coach_grant.py:18` 的 verify_learning 均以 coach-learning-v1 加换行和规范 JSON 做 HMAC-SHA256，绑定主体、会话、32 位小写十六进制请求键、时间及 facts.project.material。IF 签 60 秒，AH 限 90 秒，容许签发时间领先 5 秒。

AH `apps/api/routes/coach.py:234` 将完整事实纳入请求摘要，仅向模型投影所选证据。续签不改变摘要，同键异参按 `packages/threads/coach_requests.py:105` 返回 409。IF `ai/chat/coach_client.py:258` 首发 POST turns/stream，已知 Run 用 GET 恢复。AH `apps/api/coach_turns.py:188` 与 `apps/api/coach_version.py:89` 仅允许已关联 Run 按历史版本和规格摘要重放，附加版本清单最多 16 项。`apps/api/coach_runtime.py:23` 的 conversation 在项目轮返回空历史，此后也过滤项目轮。

### 项目语音与错误映射

IF `ai/chat/coach_voice.py:21` 要求 IF_VOICE_ENABLED=1，面板 15 分钟，票据 15 秒。`api/routers/voice.py:94` 消费一次性票，`ai/chat/voice_relay.py:36` 向会话 /voice 转交主体及独立 X-Voice-Request。第 88 行 _interview 只转发 type、consent、role、material、style。IF `ai/chat/coach_voice.py:222` 的 lock_practice 复查来源，以 voice-practice-v1 的本地 HMAC 固定面板与材料，不转发定位符或文字签名。AH `apps/api/routes/voice.py:126` 要求材料先于音频。`apps/api/voice_access.py:62` 核对 32 位小写十六进制键、绑定和版本。`packages/voice/ledger.py:247` 拒绝重复预留，不重放音频。

AH `packages/core/errors/models.py:4` 的 HTTP error 包含 code、message、request_id。IF `api/support.py:43` 返回字符串 error，推荐上游失败可归为站点 400，文字 POST 422 单列拒绝。AH `apps/api/routes/voice.py:509` 仅在支持握手拒绝扩展时返回预算 429，IF `ai/chat/voice_relay.py:258` 转为 voice_budget，已连接的上游错误按第 66 行收敛为 unavailable。

### 潜在漂移与可复用合成测试

- IF `ai/chat/voice_practice.py:124` 对超过 800 字的项目材料才强制编号且限单行。AH `packages/voice/practice.py:79` 对任何长度的编号标记均严格解析。短文重复编号可能在 AH 才被拒绝。复用 IF `tests/test_coach_voice.py:390` 和 AH `tests/unit/test_voice_project_materials.py:44` 对照 800、801 字及重复标签。
- IF `services/repository_access.py:54` 的定位符有效 900 秒，AH `apps/api/voice_interview.py:17` 的状态空闲期仅 180 秒。面板有效不保证追问连续。可复用 IF `tests/test_coach_voice.py:844` 加入空闲后续问与撤权交错。
- 推荐并列与时效可复用 IF `tests/test_github_connections.py:361`、AH `tests/integration/test_coach_repository_choice.py:108`。项目最小签名体和单轮隔离可复用 IF `tests/test_repository_access.py:54`、AH `tests/integration/test_coach_project_materials.py:342`。跨仓同一输入的结果一致性仍待验证。

## 从项目材料到面试追问与复盘

依据 InterviewForge（IF）`4c4352fd` 和 AgentHub（AH）`4fa9e1d8` 的受管源码。下列测试说明已有断言，已执行部分见[合并验收](integration.md)。

**材料进入面试的条件。** IF `interview_forge/services/github_prepare.py:351` 的 `prepare` 在授权仓库中确定目标，固定提交与目录树，按路径和关键词排序、截取片段，返回前再次核对版本。目标不明会要求澄清。只有已选中片段、GitHub MCP 启用且剩余请求预算至少为 14 时，才尝试补充相关变更。`tests/test_github_connections.py:110`、第 149 行检查变更重叠与分支头漂移。IF `assets/coach-materials.js:242` 的 PDF 入口在浏览器解析简历。第 705 行 `renderReview` 允许逐条修订摘要、指定责任人及重点，修改即清除确认。第 750 行 `send` 复核授权后分流。文字路径由 `interview_forge/ai/chat/coach_turns.py:243` 签发项目事实。语音路径须开启 `IF_VOICE_ENABLED` 并满足 Coach 生成条件，`interview_forge/ai/chat/coach_voice.py:222` 的 `lock_practice` 在音频前绑定摘要与来源。签发只能保证所选内容与会话的绑定，不能证明候选人亲自完成代码。

**证据推理与提纲。** AH `apps/api/routes/coach.py:234` 解析本轮材料，调用 `packages/core/project_material.py:249` 的 `select_evidence`。优先匹配仓库记录，最多保留四条，再考虑关联事实。第 270 行的 `selection_task` 对普通材料给出两个候选问题，模型选其一。`packages/core/repository_evidence.py:852` 的 `repository_probe` 按实现、变更、评审和测试预期构造核验问题。主体关联不足时先问是否相关。第 852 行后的规则依赖词语、条件与断言模式，未执行代码，也无法从测试预期推定线上效果。`tests/unit/test_coach_repository_evidence.py:510`、第 755 行覆盖四来源上限及跨版本误连。当前形成的是逐题追问，未见先生成并持久化一份覆盖全仓的面试提纲。

**AgentVersion 的实际作用。** AH 文字链在 `apps/api/coach_version.py:82` 核验版本与规格摘要，`apps/api/coach_turns.py:194` 准备 Run，第 285 行将本轮材料绑定到 `open_stream`。`packages/agent_runtime/runtime_graph_preparation.py:73` 解析冻结规格，`packages/agent_runtime/runtime_graph_inference.py:960` 在公开前用 `cited_probe` 重建带来源标签的问题。`tests/integration/test_coach_project_materials.py:294`、第 342 行检查草稿缓冲与材料限本轮。语音也在 `apps/api/voice_access.py:85` 解析并校验版本，但 `apps/api/routes/voice.py:281` 转入 `run_turn`，`apps/api/voice_service.py:48` 独立校验语音配置摘要并选择供应商。同一路由第 498 行记入版本。版本参与准入和记账，不能据此认定语音继承文字 Agent 的模型、提示词和工具链。

**上一轮能否延续。** 文字练习由 AH `apps/api/coach_practice.py:190` 的 `continues_practice` 回看最多六轮连续成功且未调用工具的问答，只判断练习意图。中间有失败或无关问题即中断，不能据此认为模型获得了六轮仓库材料。见 `tests/unit/test_coach_practice.py:225`。语音侧 `packages/voice/practice.py:364` 的 `plan` 让职责更正优先于旧摘要。第 638 行 `advance` 保留最近三题，第 813 行把上题单列，较早问答限长，换题可清空历史。第 835 行起复盘使用有效问答对，预算不足时 `packages/voice/practice_turn.py:236` 可缩至最后一对。

**评分与薄弱点。** `packages/voice/practice.py:294` 的 `_concrete` 根据本人主语、已采取动作等文字特征每次至多计一，排除明显假设。第 696 行 `report` 输出轮次、焦点、具体作答计数和建议，复盘明确不打分。`tests/unit/test_voice_practice_messages.py:201`、第 226 行检查换题和终轮复盘。IF `assets/coach-retrain.js:4` 预设线程池、消息重投、事务隔离、项目贡献四类训练卡。`interview_forge/ai/chat/coach_retrain.py:211` 的 `_change` 按第一与第七日题目答案判分，见 `tests/test_coach_retrain.py:114`。

**待验证。** 可复用的是授权绑定、材料隔离和逐轮更正。陌生项目的机制识别、跨文件因果推断及个人贡献真实性仍需独立证据。建议用同仓不同版本、团队成果与个人声明相冲突的样本盲评追问质量。在开放回答与人工评分未校准前，不宜由具体作答次数或预置题成绩推断长期薄弱点。

## 面试与学习功能的模型出口、授权和计费

本节静态核对 InterviewForge（IF）`4c4352fd` 与 AgentHub（AH）`4fa9e1d8`。IF 源码路径相对 `interview_forge/`，测试路径相对各仓根目录。以下均为源码接线和测试断言，未核验实际部署。

### 文字面试与旧聊天

IF `api/app.py:339–354` 注册聊天、分析和语音等路由。`api/routers/chat.py:455、511、519、590、608` 的 stream_session 先查原键回执，新生成须通过 `ai/chat/coach_client.py:60` 的 IF_CHAT_BACKEND=agenthub 检查。普通新轮次预留聊天额度，经 coach_turns.stream_reply 和 `ai/chat/coach_client.py:258` 转发，已有 Run 按原编号恢复。旧 `ai/chat/service.py:691、1038` 仍有独立编排器和 `ai/chat/prompts.py:3` 系统词。路由复用 ChatService 的存储能力，未调用其同名生成方法。IF `tests/test_coach_takeover.py:221、264` 检查旧会话接管和禁用后只读回执，`tests/test_coach_turns.py:259` 检查待核对时保留额度且不重发。

项目深挖由 IF `ai/chat/project_context.py:84` 校验单次同意、登录范围与材料来源，并复用 `ai/chat/voice_practice.py:65` 的脱敏事实校验。项目请求禁止夹带页面、代码等字段，`ai/chat/coach_turns.py:241、269` 签名并复查。AH `apps/api/routes/coach.py:234–255` 选取当前证据，用 `packages/core/project_material.py:270` 的 selection_task 组装任务。普通工程练习由 `apps/api/coach_practice.py:121、184` 在自动模式且无学情和视图事件时识别。IF `tests/test_project_materials.py:54` 与 AH `tests/integration/test_coach_project_materials.py:44` 分别检查不隐式复用和证据进入提示。选仓另走 IF `ai/chat/repository_choice.py:109`，AH `packages/core/repository_choice.py:54` 用匿名特征离线排序，未调用生成模型。AH `tests/integration/test_coach_repository_choice.py:81、138` 检查并列澄清和私有字段拒收。

### 语音面试独立于文字 Run

IF `ai/chat/coach_voice.py:34、222` 要求 IF_VOICE_ENABLED=1 并满足聊天接入条件。`ai/chat/voice_practice.py:114` 要求单独同意，面板锁定授权摘要，`ai/chat/voice_relay.py:88、155` 在站点核对文档和仓库定位符，仅转交面试简报及音频等协议数据。AH `apps/api/coach_boundary.py:32` 要求 AGENTHUB_VOICE_ENABLED=1，`apps/api/voice_service.py:48、168` 核验语音配置摘要，默认由 AliyunVoiceProvider 生成。面试追问和复盘提示在 `packages/voice/practice.py:778` 构造，`apps/api/routes/voice.py:493、438` 通过 VoiceLedger 预留和估算结算。IF `tests/test_coach_voice.py:531、844` 覆盖定位符留站及撤权阻断，AH `tests/integration/test_voice_ledger.py:143` 检查结果不明不退款。两端可共享事实核对样例，口语节奏和文字引用约束应分开评测。

### 明确分流与优先风险

**学习诊断直连供应商。** IF `api/routers/analytics.py:99` 的 analyze 接受登录用户空请求，从本人学习库编译上下文，未见复用聊天画像授权检查。`ai/tasks.py:378–391` 解析 learning_analysis，`ai/generation.py:98、333–368` 使用本站诊断词和适配器，首次调用扣分析额度，结构失败可再修复一次。IF `tests/test_ai_coach.py:314、497、1091` 检查修复次数、数据边界和失败扣额。与此相对，聊天画像经 IF `ai/chat/coach_learning.py:190` 复核授权后签发，AH `apps/api/coach_lesson.py:52` 组织解读任务。两者虽都解释学习情况，输入范围和授权凭据不能互换。需单独确认分析外发告知，按任务与模型尝试分别对账。

**其他出口。** IF `ai/chat/agenthub_hint.py:24、36、67` 在 IF_AGENTHUB_HINT_ENABLED=1 且首轮固定提示匹配时，由本站编写公开题号指令，走 AH 独立版本 Run。该分支在聊天额度预留后执行，全站另限滚动一天十二次尝试，失败转静态提示。IF `tests/test_agenthub_hot100_hint.py:47、66` 检查重放和不重试。管理员探测经 `api/routers/admin_ai_config.py:14、52` 与 `services/admin_ai_config.py:177` 直连适配器，IF `tests/test_provider_v1_hardening.py:127` 检查探测计时和正文隔离。场馆子进程 `services/gym.py:836` 另有 `services/gym_automation.py:1178、1567` 的旧版条件外呼，IF `tests/test_gym_captcha_matching.py:33` 只证明默认环境无需旧版凭据，不能据此认定生产启用。

**待验证。** AH `packages/evaluation/online/terminal.py:133` 排除 Coach，`apps/api/routes/voice_evaluation.py:177` 独立聚合语音。普通线程评分无法证明面试质量，也无法覆盖 IF 直连费用。建议优先对照同一脱敏案例的文字和语音追问、撤权后停止情况与各自计量，另核实管理员探测和旧版外呼的实际启用范围。
