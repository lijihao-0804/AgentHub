# G4｜厂商请求转换与流事件

**结论**　复用 Portkey 按厂商映射请求、分帧后再转换事件的设计。保留 AgentHub 的类型化事件和结算逻辑，舍弃固定默认参数及首项必有值的假设。

## 源码与许可

Portkey-AI/gateway [package.json](https://github.com/Portkey-AI/gateway/blob/669825cbe89ee51569918b8f78a9db486fd69dd4/package.json) 为 1.15.2，固定提交 `669825cbe89ee51569918b8f78a9db486fd69dd4`。[MIT](https://github.com/Portkey-AI/gateway/blob/669825cbe89ee51569918b8f78a9db486fd69dd4/LICENSE) 允许修改和分发，复制全部或实质部分须保留版权及许可声明。本次只借鉴设计。

- [deepseek/chatComplete.ts](https://github.com/Portkey-AI/gateway/blob/669825cbe89ee51569918b8f78a9db486fd69dd4/src/providers/deepseek/chatComplete.ts#L15-L44) 将 developer 转为 system，两个输出长度参数映射到 max_tokens。[dashscope/index.ts](https://github.com/Portkey-AI/gateway/blob/669825cbe89ee51569918b8f78a9db486fd69dd4/src/providers/dashscope/index.ts#L8-L39) 在通用映射上增加思考、搜索等选项。按端点和模型版本声明能力，避免静默改变角色权限。
- [streamHandler.ts](https://github.com/Portkey-AI/gateway/blob/669825cbe89ee51569918b8f78a9db486fd69dd4/src/handlers/streamHandler.ts#L131-L195) 增量解码并缓存残帧。[DeepSeek 流转换](https://github.com/Portkey-AI/gateway/blob/669825cbe89ee51569918b8f78a9db486fd69dd4/src/providers/deepseek/chatComplete.ts#L175-L218) 识别 `[DONE]`、归一结束原因，但直接取 `choices[0]`，遇到仅含用量的空数组会出错。

## 本仓落点

以 AgentHub `6f9725ca6` 为基线。在 `packages/model_gateway/adapters/litellm/adapter.py` 的 `_aliyun_deepseek_request_options` 旁分开映射。[DeepSeek 直连](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/)用 `thinking.type`，思考模式携带 tools 时须回传历史 reasoning_content，禁止混入可见正文。[百炼 DeepSeek V4 Pro](https://help.aliyun.com/zh/model-studio/deepseek-api) 用顶层 `enable_thinking`，[兼容流](https://help.aliyun.com/zh/model-studio/stream)需显式开启 `stream_options.include_usage`。

在 `_stream_events` 独立提取用量，按索引聚合工具增量，沿用 `contracts.py` 四类事件。在 `tests/unit/test_model_gateway_service.py` 覆盖空 choices 尾包、工具参数跨帧、首个可见 token 后断流禁止透明切换。
