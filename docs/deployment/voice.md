# AgentHub 语音面试接入

入口默认关闭。InterviewForge 负责登录、明确授权、采集、播放和本地打断。AgentHub 在专用 Coach 进程执行意图识别、知识检索、专家生成、语音合成、预算和评测。浏览器没有平台令牌、主体 ID、Thread ID 或模型密钥。

## 本机验证

使用两个仓库的语音主题分支。先按项目锁文件准备 Python 3.12 环境。Windows 本机测试脚本使用独立 PostgreSQL 16，创建短期账号和专用工作区，不连接已有数据库。将 npm 的 [@embedded-postgres/windows-x64](https://www.npmjs.com/package/@embedded-postgres/windows-x64) 版本 `16.16.0-beta.19` 解包到 `.review-local/voice-live/pg`，保留 `package/native/bin/initdb.exe` 等原始路径。本次验证所用 tgz 的 SHA-256 为 `77dd8768251d210428309a57c5619be138fbb9c8b59f8ba2358e9e13394fd94a`。使用普通 Windows 用户启动。

```powershell
& .venv/Scripts/python.exe -IBu scripts/voice_local.py --check
& .venv/Scripts/python.exe -IBu scripts/voice_local.py --port 18184
```

第一条命令验证 HTTP、WebSocket、入账、撤销、跨账号、重放和控制面后退出。第二条启动本机联调，站点受限入口为 127.0.0.1 的 18184，控制面为 18185。默认使用固定问答和非静音测试音。仅专用临时服务通过应用实例注入合成适配器，限制出站连接。脚本没有真实计费开关。

- 在 [InterviewForge 语音分支](https://github.com/lijihao-0804/interview-forge/tree/codex/interviewforge-voice-lab) 的专用环境执行 `python -B -m tests.coach_voice_browser --connection <AgentHub根目录>/.review-local/voice-live/connection.json`。连接文件含临时认证信息，只供同机受信脚本使用。不要打印、复制、提交或发送给浏览器。
- 手动联调时，使用临时站点库，启用 `IF_VOICE_ENABLED=1`、`IF_CHAT_BACKEND=agenthub` 和 `IF_COACH_LOOPBACK_PORT=18184`。站点服务端的 `IF_COACH_TOKEN` 应来自同一临时连接文件。登录站点打开 `/pages/ai-assistant.html`，点击输入框旁的声波图标，阅读授权后开始录音。
- 本机启动 AgentHub Web 时让 `AGENTHUB_API_PROXY_TARGET` 指向 `http://127.0.0.1:18185`。用临时管理员登录，在评估页打开「语音在线评测」。终端按 Ctrl+C 或删除当前测试实例的连接文件即可释放临时服务与数据库。
- 本机联调脚本只处理合成输入。若要验证真实模型，使用单独的临时隔离实例及下列运行配置，保留浏览器授权和站点边界。不要把控制面或数据库开放给站点前端。

## 真实运行配置

复用[教练身份与绑定规则](coach.md)，用已发布的 AgentVersion、工作区、固定服务成员和已校验的规格摘要。部署前由迁移任务执行 `alembic upgrade head` 至 `0105_voice_turns`。专用 API 的数据库角色需要读取绑定和版本，并对 `voice_turns`、`voice_daily_totals` 具备查询、新增、更新权限。开启 RLS 时检查[授权与隔离清单](workspace-rls.md)。

| 变量 | 要求 |
| --- | --- |
| `AGENTHUB_VOICE_ENABLED` | 只在受信的 Coach 进程设置为 1 |
| `AGENTHUB_VOICE_HOST` | 仅支持北京百炼工作空间域名，格式为 `ws-<工作空间>.cn-beijing.maas.aliyuncs.com`，无协议和路径 |
| `AGENTHUB_VOICE_KEY` | 由受信服务环境注入，独立管理和轮换，禁止复用站点登录凭据。临时令牌到期后应更新配置并重建进程 |
| `AGENTHUB_VOICE_PROFILE_HASH` | 目标构建执行 `python -m packages.voice.profile` 得到的摘要，核对后显式绑定。变更模型、策略、知识、价格或编排要重新核准 |
| `AGENTHUB_VOICE_DAILY_CNY` | 专库全局 UTC 自然日上限，默认 5 元，最高 50 元 |
| `AGENTHUB_VOICE_SUBJECT_DAILY_CNY` | 工作区内单主体 UTC 日上限，默认 1 元，最低 0.60 元，不能超过全局上限 |
| `AGENTHUB_VOICE_TOTAL_CNY` | 专库跨日累计限额，0.60 至 50 元。缺省不启用，持续运行时应明确设置。重启或切换工作区不会清零 |
| `AGENTHUB_VOICE_EVALUATION_DIR` | 评测控制面可选的本机聚合目录。由离线发布者写入，服务账号只读，按工作区 UUID 隔离，禁止作为静态目录公开 |

每轮在任何外部调用前预留 0.60 元。同一主体同时只有一笔在途。重复请求不会重新调用。正常完成且用量完整时按冻结单价估算。能证明在派发前握手失败才释放预留。已派发的失败、打断、断线和用量不完整保守占用，可能提前触发日限额。五分钟后同主体再次准入会把过期占位转为 `UNKNOWN_OUTCOME`。模型账单、站点聊天次数与此预算分别管理。独立专库无法计入同一密钥在其他项目产生的支出。部署者应留足价格和计量误差余量，并对照提供商账单。

## 一轮语音如何传输

1. 站点根据登录态签发 15 秒一次票，面板有效期最多 15 分钟。首次通过 Coach PUT 绑定独立对话。每轮使用新的 32 位小写十六进制请求号。站点中转端点为 `/api/chat/voice/stream`。
2. 内部连接为 `/api/v1/coach/conversations/{conversation_id}/voice`，由站点服务传入 Bearer、`X-Coach-Subject` 和 `X-Voice-Request`。拒绝浏览器 Origin、Cookie、查询串和同名重复身份头。受限实例不对外暴露控制面。
3. 收到 ready 后发送小端 PCM16 单声道，输入 16 kHz，单帧不超过 3200 字节，整轮 0.1 至 30 秒。客户端 commit 一次或 cancel。输出为转写、累计答案、24 kHz PCM16 和终态。未确认的请求不自动重试。链路过载、越权或协议错误会关闭本轮。
4. 百炼 `qwen3-asr-flash-realtime` 和 `qwen3-tts-flash-realtime` 并行建连。明确的控制和寒暄直接处理，模糊请求才走有限标签分类。技术问答、模拟面试和项目深挖交给 `deepseek-v4.1-flash-1214`。普通模式使用当轮语音、可选的前一道助手追问及最多两条公开资料。提示和证据均受上下文预算管理。合成使用 Ethan，知识回答可分句播报，面试官只交付第一道完整追问，余下流继续读取以核对计量。
5. 普通模式已成功交付的助手追问最多保留一条，限同一进程、成员、主体、工作区、会话、Thread 和版本。下一轮消费一次，空闲 180 秒后删除，最大 1024 个槽。面板关闭后站点先停止访问，再提交撤销，失败进入站点待办。当前进程在撤销提交时清除，其他进程在下一次读取绑定时拒绝。跨进程或重启后可能失去追问衔接。已经发送给模型的音频无法收回。
6. 不在业务库记录原始 PCM、转写、逐字答稿、简历、历史文字或学情。模型服务会处理本轮内容，授权前说明这一点。不要录入密钥、客户信息或生产日志。转写敏感值过滤位于识别之后，不能保证识别出所有口述隐私。发布时禁用音频、WebSocket 和请求头调试日志。

## 连续语音和岗位模拟面试

站点在 HTTPS 下使用同源 WSS，反代只打开站点的两个精确路径。保留 Origin 验证、单次票和站点会话复查，禁止缓存和自动重放。AgentHub 只听回环端口，不给浏览器开放内部身份头。使用单个进程承载面板状态。部署前先还原专库备份试迁移至 `0105_voice_turns`，核对两个语音表的属主、读写权限以及与父表一致的工作区隔离策略。

连续模式由浏览器上的 WebRTC VAD 识别开口和停顿，打断时先停本地声音。ASR 建连期间按 20 毫秒帧最多缓冲 8 秒，同时限制 400 帧和 256000 字节。对超限或取消的轮次停止处理。首声与判停分别记录，缺失的播放证据不得用首包填充。

用户选择「岗位模拟面试」并同意后，每轮在首段 PCM 前发送一次 `interview` 事件。允许岗位 60 字、可选脱敏摘要 800 字、侧重 `fundamentals`、`project` 或 `mixed`，以及显式同意。修改内容需重新授权。不要附上简历文件、学习库或聊天记录。面板只在进程内保留最近三组有界问答，空闲 180 秒失效。手动模式最多 12 道题并预留复盘，连续模式最多 6 轮含复盘。说「结束面试并复盘」后点「结束并撤销」。实践细节仅作追问依据，不能鉴定履历真实性。口令结束时不把待答问题交给评阅器。遇到无法在实际回答分句中核对的引语或指责漏答的表达，交付前改为验证建议。该规则无法核对全部语义改写。

## 在线核验

工作区成员需要 `EVALUATION_READ`。访问 `GET /api/v1/workspaces/{workspace_id}/evaluations/voice`，支持 hours 取 24、168、720 以及版本、状态、意图、对话模式组合筛选。只汇总最新 2000 个终态轮次，显示最近 50 个明细，窗口截断时有提示。返回禁止缓存，面板切换会话或工作区时废弃旧响应。

服务首音频从 commit 到发送首个有效 PCM。客户端首声是浏览器音频处理观察值。只在有可信测量时上传 playback 或 mute，缺值显示为空。合成稿一致只说明交给 TTS 的文本与答稿一致。项目单问规则、公开问题事实核对和独立回听分别展示。未命中规则或缺少独立回听时不承诺技术正确率。连接、握手、识别、生成、合成和关闭阶段有明确超时码时记录有限阶段标识。失败详情不传到站点。真实设备声学延迟、长会话、噪声与口音应在后续专门验证。

## 独立留出与回退

用同一个持久目录作为 `voice_holdout.seal` 的账本根。不同批次可让 `expose(..., packet_root=...)` 从不同的只读题包取题。首次打开就消耗一次曝光。调用 `voice_platform_bind.bind(..., root=账本根)`，必须在平台实验内绑定语音计划、评审、知识、配置和价格摘要。使用外部语音执行器时取消未使用的文本执行，保留平台曝光记录。

在原隔离实验库的只读连接上使用 `scripts.voice_publish_report.verify` 核验账本、已发布数据集、实验、计价和全部评分回执。确认后调用同签名的 `publish` 写入仅含受限枚举与数值的工作区摘要。未验证旧记录不得补填标志。题本、录音、转写、评分原文和原始账本均不能放入展示目录。报告中的门禁只提供人工复核依据，不会自动发布模型。

回退先关闭站点语音入口并撤销活跃面板，再停用专用服务语音开关。保留数据库中的预算、请求幂等和撤销证据。测试环境可验证降级，生产回退不要直接删除已写入的语音表。
