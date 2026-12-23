# G2｜OpenAI Python 异步适配

**结论**　建议在 `packages/model_gateway/adapters/openai/` 直调 SDK，沿用现有受控 HTTP 出口和网关契约。AgentHub 基线 `6f9725ca6` 的 `uv.lock` 已锁定 [openai/openai-python v2.54.0](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_version.py)（`03b3ec474241fe3a73c4818dc6b886da28faaf91`）。直连时应在 `pyproject.toml` 声明直接依赖。

## 官方源码核对

- [`_client.py`](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_client.py#L714-L756) 的 `AsyncOpenAI` 可注入异步 HTTP 客户端。[Chat Completions 异步 create](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/resources/chat/completions/completions.py#L2859-L2963) 支持扩展头、查询和请求体。[`extra_body` 映射](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_base_client.py#L2095-L2108)后[合并到顶层](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_base_client.py#L535-L541)，同名字段可被覆盖。仅放行能力校验后的 `enable_thinking` 等字段，禁止透传任意扩展。
- [默认重试两次](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_constants.py#L10)，覆盖[超时、连接异常](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_base_client.py#L1714-L1765)及[408、409、429、5xx](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_base_client.py#L821-L861)。设 `max_retries=0`。工作负载身份另有 [401 刷新重发](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_client.py#L1067-L1086)，保留传输层单次派发约束。
- [`_streaming.py`](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/src/openai/_streaming.py#L215-L239) 在迭代清理和退出上下文时关闭响应。用 `async with` 包住整段消费，取消、提前退出均释放连接，保留原异常。连接关闭本身不能证明生成完成。

## 本仓取舍

从 `packages/model_gateway/adapters/litellm/provider_http.py` 提取受控客户端构造，保留禁代理、禁重定向及响应观察。其 DeepSeek 分支仍返回 LiteLLM 处理器，需分离。复用同目录 `adapter.py` 的 `openai_compatible_model_input`、工具增量合并、用量归一化及原始 SSE 终止校验，流式请求保留 `include_usage`。舍弃路由前缀、`acompletion`、`num_retries` 和隐藏成本字段，按 SDK 异常重新映射，缺价保持未知。首个可见令牌后禁止切换模型。

按 [Apache-2.0](https://github.com/openai/openai-python/blob/03b3ec474241fe3a73c4818dc6b886da28faaf91/LICENSE#L89-L110) 调用公开接口，本次未复制源码。再分发须附许可，修改文件须标明变更，保留适用声明及上游 NOTICE（如有）。
