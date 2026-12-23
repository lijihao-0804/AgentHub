# G7｜LiteLLM 厂商兼容与传输边界

**结论**　主路径由 AgentHub 控制最终请求体、错误和出站连接。长尾厂商可复用 LiteLLM 的协议转换，逐家验证后开放。拒绝静默丢参、隐式重试和未经验证的默认客户端。

AgentHub `6f9725ca` 的 [uv.lock](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/uv.lock#L1155) 锁定 LiteLLM 1.101.0（`18243cd7`）、OpenAI 2.54.0。[根许可](https://github.com/BerriAI/litellm/blob/18243cd7af4c3325165ba68b21379e2719e051c7/LICENSE) 对非 enterprise 代码采用 MIT，复制实质部分须保留版权和许可声明，排除另行授权的 enterprise/。

## 参数损失与长尾

依赖下限 [1.60.0 的 DeepSeek 转换器](https://github.com/BerriAI/litellm/blob/795a71ce1e3c8b667896da8aeb74037bd37e690d/litellm/llms/deepseek/chat/transformation.py#L16-L34) 继承 OpenAI 映射，无专用档位处理，不能推定透传。[锁定版转换器](https://github.com/BerriAI/litellm/blob/18243cd7af4c3325165ba68b21379e2719e051c7/litellm/llms/deepseek/chat/transformation.py#L41-L54) 移除 reasoning_effort，无有效显式 thinking 时将 none 转为关闭，low、high 均转为开启，思考预算也被舍弃。

保留 [adapter.py](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/packages/model_gateway/adapters/litellm/adapter.py#L272-L293) 的逐次路由检查。仅官方 Flash 合格纯文本流用 extra_body 保留 low，百炼另走 enable_thinking。升级时按 [test_coach_effort_gateway.py](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/tests/unit/test_coach_effort_gateway.py#L54-L87) 截取最终 HTTP 请求体，覆盖代理和换模型反例。[Anthropic](https://github.com/BerriAI/litellm/blob/18243cd7af4c3325165ba68b21379e2719e051c7/litellm/llms/anthropic/chat/transformation.py#L300-L319) 会补 max_tokens，长尾接入须核对实际输出上限、预算和工具事件。

## 错误与传输

参考 [exception_mapping_utils.py](https://github.com/BerriAI/litellm/blob/18243cd7af4c3325165ba68b21379e2719e051c7/litellm/litellm_core_utils/exception_mapping_utils.py#L40-L53) 区分限流、鉴权和超时。errors.py 优先采信状态码和异常类型，避免正文中的 429 触发误判。gateway.py 仅首个可见 token 前允许透明回退。

[异步 HTTP 默认配置](https://github.com/BerriAI/litellm/blob/18243cd7af4c3325165ba68b21379e2719e051c7/litellm/llms/custom_httpx/http_handler.py#L558-L577) 挂载代理并跟随重定向。沿用 [provider_http.py](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/packages/model_gateway/adapters/litellm/provider_http.py#L164-L177) 和 egress.py，逐次复核 DNS、固定获准地址、验证 TLS，禁环境代理和跳转。无法注入受控传输的厂商暂不开放。
