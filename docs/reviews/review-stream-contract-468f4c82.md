# G7 流式完成证据与回归结果

**结论**　修复前，两个真实 SDK 路径都能把只有半段正文的静默 EOF 变成成功。修复后，网关只有拿到完成证据才发出 `completed`。正文里引用 `[DONE]` 会原样交付。已输出文本或工具片段时，即使发生中断也不会切换模型。

在产品提交 `55e3f4f8` 复核。项目环境为 Python 3.12.10、LiteLLM 1.101.0、OpenAI 2.54.0、HTTPX 0.28.1 和 httpcore 1.0.9。使用合成字节流和本地价格表，禁用对外网络。以下结论限于所测版本、兼容路径和输入，未访问线上模型。

## 完成条件

[受控 HTTP 客户端](../../packages/model_gateway/adapters/litellm/provider_http.py)在 HTTPX 解压后、SDK 解析前将字节送入[适配器](../../packages/model_gateway/adapters/litellm/adapter.py)的 `_StreamEnd`。它按空行组装完整 SSE 事件。正常迭代结束后，以下任一条件能提供完成证据，仍需通过工具参数完整性和内容交付检查。

| 收到的原始事件 | 判定依据 |
|---|---|
| 数据恰为 `[DONE]` 的完整独立事件 | 允许 `finish_reason` 为空。正文、注释中的相同字样和缺少事件边界的片段均无效。 |
| choice 给出非空 `finish_reason` | 允许没有单独的 DONE。若随后又出现无结束原因的内容增量，需重新取得结束证据。 |
| `choices=[]` 且 `usage` 可解析为整个请求的用量 | 采用 [OpenAI Chat Completions 的 include_usage 契约](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)。内容增量所附用量、空的用量对象、SDK 合成用量均不满足。 |

存在 HTTP 观察结果时，只以收到的事件为准。仅注入普通迭代器的测试路径检查显式结束原因或独立用量尾帧。对于暴露 `received_finish_reason` 的包装器，离开 HTTP 观察路径后要求该字段有实际值。缺证时返回 `MODEL_STREAM_INTERRUPTED`。

## 修复前的反例

在 `4efa7f0a` 上以 HTTPX 模拟传输向 SDK 送入文本，再改变尾帧。两条路径均经过 LiteLLM。独立的有效总用量尾帧与普通附带用量在修复后分开验证。

| 输入 | OpenAI 兼容路径 | DeepSeek 路径 |
|---|---|---|
| 文本后静默 EOF | 补出 stop，误判完成 | 同左 |
| 仅追加独立 DONE，标记跨块 | 完成，包装器的已收原因仍为空 | 完成，已收原因为 stop |
| 原始 choice 明示 stop，再 EOF 或 DONE | 完成，已收原因为 stop | 同左 |
| 工具参数为完整的空对象，缺终帧 | 输出工具增量后误判完成 | 同左 |
| 工具参数不完整或可见文本后发生读取异常 | 中断，仅尝试一次 | 同左 |
| 正文引用 `data: [DONE]` | 保留正文，缺少终帧仍误判完成 | SDK 提前停止，可能丢失该行正文 |

OpenAI 客户端可在 SDK 内部消费标记。[LiteLLM 的流式接口](https://docs.litellm.ai/docs/completion/stream)返回转换后的分片，所测包装器会在迭代耗尽时补出 stop。DeepSeek 的逐行解析还会命中正文中的标记。适配器在 SDK 读行时对 JSON 字符串里的方括号做等价转义，并在结束时核对正文和工具参数里标记的交付数量，防止后续真终帧掩盖先前丢失的内容。

## 修复后的验证

- [真实 SDK 与模拟 HTTP](../../tests/unit/test_review_sdk_stream_http.py)覆盖 OpenAI 兼容与 DeepSeek 路径、CRLF、7 字节分片和 gzip。原 10 项中 4 项失败，分别是两条路径的静默 EOF 和正文引用标记。补充两项引用后收到独立 DONE 的对照，修复后 12 项全部通过。
- [适配器边界](../../tests/unit/test_g7_litellm_stream_end.py)覆盖同步和异步迭代、无终帧的工具片段、用量尾帧、合成 stop、传输失败、分段 UTF-8、多行数据和超大事件。单事件观察上限为 256 KiB，超限跳过至下一事件边界。观察器不留存第二份完整正文。
- [网关与 Run](../../tests/integration/test_review_stream_gateway_pg.py)用模拟 SDK 分片驱动真实网关和 PostgreSQL 持久化链路。静默 EOF、传输中断、显式 stop 和工具调用共 8 项通过。运行服务在释放执行权后通知订阅方流已结束，终态可立即复查。

供应商在完成证据之后发生、且被 SDK 内部吸收的网络故障无法由上层还原。新增提供方或更换 SDK 版本时，需用对应协议重复核查完成事件和正文交付。
