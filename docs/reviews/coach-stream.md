# Coach 二期流式消费契约

本地核对 AH `9e48fd703` 的通用运行时、共享工作区在编的 Coach 路由及 IF `e2e32a4c9` 的聊天链路。下列内容均为合成示例。IF 对接规则是实施要求，未做线上或数据库验收。

## AH 到 IF 后端

以 `/api/v1/coach/conversations/{conversation_id}` 为前缀。IF 从登录态查主体与会话，携带服务 Bearer 和 `X-Coach-Subject`。POST `/turns/stream` 的请求体示例为 `{"input_text":"给一个提示","client_token":"0123456789abcdef0123456789abcdef"}`。收到成功响应头就持久化 `X-AgentHub-Run-Id` 和 `X-AgentHub-Turn-Id`，随后读流。

按 UTF-8 解码，以空行分帧，忽略 `: heartbeat`。核对事件名与 `data.type`、绑定的 Run，读取 `data.payload`。下面节选两帧，省略中间事件。

```text
event: message.delta
data: {"event_id":"11111111-1111-4111-8111-111111111111","type":"message.delta","request_id":"demo","run_id":"22222222-2222-4222-8222-222222222222","step_id":null,"timestamp":"2026-01-01T00:00:01+00:00","payload":{"delta":"先看"},"sequence":4,"agent_version_id":"33333333-3333-4333-8333-333333333333"}

event: run.completed
data: {"event_id":"44444444-4444-4444-8444-444444444444","type":"run.completed","request_id":"demo","run_id":"22222222-2222-4222-8222-222222222222","step_id":null,"timestamp":"2026-01-01T00:00:02+00:00","payload":{"status":"SUCCEEDED","model_step_count":1,"tool_call_count":0,"output":"先看边界。"},"sequence":8,"agent_version_id":"33333333-3333-4333-8333-333333333333"}

```

| AH 事件或状态 | IF 消费规则 |
|---|---|
| `message.started`、`message.completed` | 模型轮次边界，可能多次出现。后者只有轮次与状态字段，不能据此结算。 |
| `message.delta`、`usage` | 增量仅作暂显。用量帧可含 `input_tokens/output_tokens/total_tokens/cached_tokens`，不要与最终汇总重复累加。 |
| `run.completed` | 校验 `SUCCEEDED`，完整文本在 `payload.output`。用状态查询的 `final_output` 校正。缺失或冲突先对账，不能把残缺增量当终稿。 |
| `run.failed` | 读取 `status` 和 `failure_code`。区分 `FAILED` 与 `NEEDS_ATTENTION`，未知执行结果转人工核查，禁止重发。 |
| `run.cancel_requested`、`run.cancelled` | POST `/runs/{run_id}/cancel` 后复查，收到请求不代表取消完成。仅 `CANCELLED` 确认已取消。 |
| `approval.required`、`WAITING_APPROVAL` | 暂停，不能当成功、自动批准或映射成站点动作。工具事件也不授予执行权。 |

GET `/runs/{run_id}` 与取消响应的在编投影含 `id/status/agent_version_id/thread_id/model_step_count/tool_call_count/failure_code/final_output` 和可空的 `total_input_tokens/total_output_tokens/total_tokens`。仅成功返回终稿，未提供输入正文、缓存计数或金额。通用 Run 详情对缺少 `agent_run` 权限者将输入和终稿置空。流的字段白名单仍允许回答正文，不能视为已匿名化。

## 断线与幂等

1. **先保存再发送。** IF 按会话与 `client_request_id` 保存完整请求指纹及独立稳定的 32 位小写十六进制 `client_token`。IF 旧台账在 `retryable` 再预留时会改写本地 `turn_id`，不能据此重算平台令牌。禁止截断请求号。同键异参在 IF 拒绝。
2. **未拿到 Run ID。** 在原主体、会话与 Thread 绑定仍有效时，以原输入和原令牌重发 POST。AH 对同 Thread、同令牌复用 Turn，比较去首尾空白后的输入哈希，异参报 409 `THREAD_TURN_IDEMPOTENCY_CONFLICT`。已有 Turn 保留原版本，按 `thread_turn_id` 找回 Run。尚未建 Run 可补建，未认领的 RUNNING 可调度原 Run，已认领或终态只跟随。版本或授权复核可能拒绝，禁止换键绕过。
3. **已知 Run ID。** GET `/runs/{run_id}/stream?after_sequence=0` 或传最后已处理序号，只取更大序号，按 Run 和序号去重。增量不落库，跳号正常。末个订阅离开后有宽限期，超时可能中止，首帧前也有关闭清理。EOF、超时或空回放均须查原状态，不能保证继续生成。已见输出或结果未知时不得切回旧模型。

## IF 到浏览器

沿用 POST `/api/chat/sessions/{session_id}/stream`。IF 的 data 是扁平对象，以下为同一轮的成功示例。

```text
event: message.start
data: {"message_id":"inbox1"}

event: message.delta
data: {"delta":"先看边界。"}

event: message.done
data: {"message_id":"inbox1","created_at":"2026-01-01T00:00:02+00:00","usage":{"status":"available","estimated":false,"input_tokens":12,"output_tokens":4}}

```

仅用 IF 消息号。若已显示的文本是终稿前缀，只补后缀。否则丢弃暂显并重载站点正式消息，禁止追加整份终稿。先原子提交助手消息、回执和配额结算，再发一次 done。无用量时标记 `unavailable`。失败仅发站点安全 `error`（`code/message`），禁止透传异常、内部标识、工具参数、证据或原始 usage，日志不记凭据和正文。

旧 IF 的 `completed` 重放会重建 start、确认事件（如有）、整段回答和 done，客户端须重置暂显。`interrupted` 返回 409。原台账仅凭本地效果判定可重试，不能证明 AH 未受理。验收须模拟丢响应头、首段后断线、终稿已提交但 done 丢失、跨主体续接与取消，核对同一 Turn、同一 Run、单次正式入账和无泄露。

核对入口包括 AH [事件](../../packages/agent_runtime/events.py)、[持久化](../../packages/agent_runtime/streaming/event_store.py)、[Thread 服务](../../packages/threads/service.py)、`apps/api/coach_turns.py`、`apps/api/routes/coach_runs.py`，以及 IF 的 `interview_forge/` 下的 `api/routers/chat.py`、`ai/chat/{service,request_ledger}.py` 和 `runtime/streaming.py`。
