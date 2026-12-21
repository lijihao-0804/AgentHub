# InterviewForge 教练接入与验收

本指南适用于专属的 AgentHub 实例，按评估报告的 0–4 阶段依次验收。InterviewForge 持有登录态、个人学习库、正式聊天记录、额度和操作执行权。AgentHub 使用一名有 `agent_run` 权限的固定服务成员和一个独立工作区。两位学习者即使共用同一服务成员，也必须分配不同的随机主体。授权由站点控制，站点后端和平台运维属于可信边界。

## 发布顺序

1. 核对运行版本和待发布提交，备份当前代码、服务配置、专属 PostgreSQL 和站点 SQLite。用隔离数据库恢复备份并核对迁移版本和业务表计数。保留原版本、配置和服务账号。
2. 在 API 进程以外运行 `alembic upgrade head`，核对 `0103_coach_requests`。两个新表均为增量变更。部署开启工作区行级策略时另见[权限清单](workspace-rls.md)。
3. 在专属服务环境中设置 `AGENTHUB_COACH_LEGACY_VERSION_ID` 指向原公开提示版本，执行 `python -m scripts.coach_publish`。发布器复用既有提供商凭据，创建独立模型配置和教学版本。自 v2 起输出上限为 3072 Token，模型超时为 42 秒。禁止共享记忆、检索、备用模型和模型工具。已有同名版本必须精确匹配。后续提示变更需要显式发布新版本，不能改写历史快照。
4. 平台配置项均带前缀 `AGENTHUB_COACH_`。将发布结果固定到 `AGENT_ID`、`VERSION_ID`、`SPEC_HASH`，设置 `WORKSPACE_ID`、`ACTOR_ID`、`LEGACY_VERSION_ID` 和独立高熵 `TOKEN`。站点后端的 `IF_COACH_TOKEN` 与该令牌一致。密钥仅存放于服务私有环境，不放入前端、命令行、凭据回执或代码库。
5. 仅在回环地址启动单进程专属服务，关闭访问日志、正文追踪和 Worker 分发。配置令牌会启用路由白名单，通用管理 API 无法从该实例访问。确认旧提示可用、未授权访问被拒、同主体幂等、错主体拒绝、撤销后无法重建，再切换站点新会话。保留原有额度和服务熔断。
6. 在站点配置 `IF_CHAT_BACKEND=agenthub` 后验证新会话。回退时先停止新增教练会话并切回 `legacy`，保留既有会话的状态查询、撤销补偿、未决操作对账。回滚服务前先核实无在途请求。保留数据库中已写入的撤销和结算记录，恢复旧备份前必须单独核对备份后产生的数据。

## 验收矩阵

| 阶段 | 必须核对 | 入口 |
| --- | --- | --- |
| 0 身份 | 两主体与会话交叉拒绝，原公开提示不受影响 | [绑定与留存](../reviews/coach-data-boundaries.md) |
| 1 对话 | 三轮同一 Thread，三个 Turn 和 Run，断线按游标恢复，同一站点请求只结算一次 | [流式契约](../reviews/coach-stream.md) 和 `python -m scripts.coach_receipts` |
| 2 代码与页面 | 用户逐轮提交快照，真实模型接收前经过预算检查，持久化和追问不携带原始附件 | `tests/integration/test_coach_code.py` 和 `scripts/coach_teaching.py` |
| 3 学情 | 未授权不读取，过期、错主体、换题、撤销后拒绝，资料不足不编造 | [数据契约](coach-privacy.md) 和 `python -m scripts.coach_probe --execute` |
| 4 受控写入 | 每种命令仅产生提议，拒绝越权、取消后执行和重复执行，未知结果进入对账 | [提议与审批](coach-actions.md) 和 `scripts/coach_action_evaluation.py` |

第三阶段起，站点请求去重还会核对原始正文、模式、页面、附件和已验签学习事实的摘要。只更新签名有效期不改变请求身份。已撤销的会话不能因再次授权而复用。

## 评测边界

`coach_probe --execute` 会以合成数据发起六次付费生成，仅在获准的专属环境使用。其余核验脚本消费已有回执。三轮对账脚本只读指定合成会话的数据库记录，并用 HTTP 查询和续接已结束的流。正式用户内容不能用作评测样本。

使用 `scripts.coach_blind.freeze` 将已通过确定性检查的脱敏教学回执冻结为平台盲审计划。按分配分别调用 `packages.evaluation.blind_review.packet`，只发送各自盲包。分歧由第三人依据 `adjudication_packet` 裁决，最后调用 `scripts.coach_blind.score`。记录提交、规格哈希、模型、使用量、样例分组及盲审计划哈希。小样本只用于功能放行。正式实验仍须冻结数据版本、价格和评测器，并持久记录独立留出曝光。

出现跨用户读取、重复扣费、未确认写入或未知结果被再次执行时，立即停止新增流量。附件只在当轮使用，用户直接写入正文的代码与回答引用的片段会按历史保留。撤销不会撤回已发送给供应商的提示，也不会自动清除审计行和备份。
